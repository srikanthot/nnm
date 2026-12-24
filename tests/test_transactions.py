"""Deterministic transaction-analysis tests: categorize() + flag().

These pin the configured thresholds and the fail-closed
invariants: cash is watched under BOTH da and fd, the cash-month
rule is PER STORE (not summed across stores), and normal types never flag. Run: pytest -q
"""
import os
import sys
from decimal import Decimal

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from edd.intake.excel_cleaner import CleanTxn
from edd.analysis.transactions import categorize, flag, load_rules

RULES = load_rules()


def tx(sheet="Operating", seq=1, date="2026-03-10", type="fd", direction="C",
       amount="1000", counterparty="", desc=""):
    return CleanTxn(sheet=sheet, seq=seq, date=date, type=type, direction=direction,
                    amount=Decimal(str(amount)), balance=None,
                    counterparty=counterparty, cp_role="", desc=desc)


def _ids(flags):
    return [f.rule_id for f in flags]


# ---- categorize() --------------------------------------------------------------------
def test_categorize_sums_by_account_and_direction():
    act = categorize([
        tx(type="fd", direction="C", amount="5000"),          # cash in
        tx(type="fd", direction="C", amount="2500"),          # cash in (same label)
        tx(type="emtd", direction="D", amount="900"),         # e-transfer out
    ], RULES)
    assert len(act) == 1                                      # one account
    a = act[0]
    assert a.credit_categories["Deposits (cash / ATM)"] == 7500.0
    assert a.debit_categories["Outgoing e-transfers"] == 900.0


def test_categorize_unknown_type_is_labelled_not_dropped():
    act = categorize([tx(type="zzz", direction="C", amount="10")], RULES)
    assert any("zzz" in lbl for lbl in act[0].credit_categories)   # surfaced, never silently lost


# ---- flag(): thresholds ---------------------------------------------------------------
def test_etransfer_threshold_1500():
    assert "large_etransfer" in _ids(flag([tx(type="emtc", amount="1500")], RULES))
    assert "large_etransfer" not in _ids(flag([tx(type="emtc", amount="1499")], RULES))


def test_all_wires_flagged_regardless_of_amount():
    f = flag([tx(type="mtsd", direction="D", amount="50"),
              tx(type="mtsc", direction="C", amount="9")], RULES)
    assert _ids(f).count("wire_transfer") == 2


def test_magic_number_catches_cash_code_fd():
    # a $12k cash deposit booked under fd must trip the LCTR line
    assert "over_magic_number" in _ids(flag([tx(type="fd", amount="12000")], RULES))


def test_official_cheque_oc_is_flagged():
    assert "cheque_issued" in _ids(flag([tx(type="oc", direction="D", amount="400")], RULES))


# ---- flag(): the invariants the audit cared about -------------------------------------
def test_cash_month_is_per_store_not_global():
    # two stores, each $30k in the same month -> NEITHER crosses $50k -> NO flag.
    # (if the rule summed across stores it would wrongly flag — the bug the audit flagged)
    split = flag([tx(sheet="Store A", type="fd", amount="30000", date="2026-03-01"),
                  tx(sheet="Store B", type="fd", amount="30000", date="2026-03-02")], RULES)
    assert "large_cash_month" not in _ids(split)
    # one store at $60k in a month -> flags, and the flag names that store
    one = flag([tx(sheet="Store A", type="fd", amount="60000", date="2026-03-01")], RULES)
    hits = [f for f in one if f.rule_id == "large_cash_month"]
    assert len(hits) == 1 and "Store A" in hits[0].description


def test_cash_month_excludes_cheque_deposits():
    # da with a cheque description is a cheque deposit, not cash -> must NOT count toward cash-month
    f = flag([tx(type="da", amount="80000", date="2026-03-01", desc="Cheque deposit")], RULES)
    assert "large_cash_month" not in _ids(f)


def test_normal_types_never_flag():
    # merchant POS credit (paci) and a bill payment (bpy), both large, are NOT risk types
    f = flag([tx(type="paci", direction="C", amount="90000"),
              tx(type="bpy", direction="D", amount="40000")], RULES)
    assert f == []


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("ALL TRANSACTION TESTS PASS")
