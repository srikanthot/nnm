"""General-invariant regression tests (the 'don't overfit to one entity' guard).

These pin the cross-entity behaviours fixed in the generalization/zero-loss pass so a fix for one
entity can't silently regress another:
  * type-code normalization — a FOREIGN bank's codes still map to the watched channels
  * own-account / inter-account transfers resolve to 'self' (not external) -> no B2/B10 over-fire
  * ATM/cash + internal-transfer memos collapse + redact PII
  * the intake census marks a 0-capture transaction sheet as NOT captured (data-loss guard)
"""
import os
import sys
from decimal import Decimal

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import asyncio

from edd.intake.excel_cleaner import (normalize_types, normalize_counterparties,
                                      canonical_counterparty, CleanTxn)
from edd.agents.counterparty_resolver import resolve as resolve_cps, is_expected


def _tx(ty="", d="C", desc="", cp="x"):
    return CleanTxn(sheet="A", seq=1, date="2026-01-01", type=ty, direction=d,
                    amount=Decimal("100"), balance=None, counterparty=cp, cp_role="", desc=desc)


# --- type-code normalization: canonical codes untouched; foreign codes mapped by direction --------
def test_normalize_types_keeps_canonical():
    t = _tx("emtc", "C")
    normalize_types([t])
    assert t.type == "emtc"


def test_normalize_types_maps_foreign_bank_codes():
    dep, wd = _tx("DEP", "C"), _tx("WD", "D")
    wire_in, wire_out = _tx("WIRE", "C"), _tx("WIRE", "D")
    chk, etfr = _tx("CHK", "D"), _tx("ETFR", "C")
    normalize_types([dep, wd, wire_in, wire_out, chk, etfr])
    assert dep.type == "fd"           # deposit -> cash/ATM
    assert wd.type == "to"            # withdrawal -> transfer/withdrawal out
    assert wire_in.type == "mtsc" and wire_out.type == "mtsd"   # wire by direction
    assert chk.type == "ck"           # cheque out
    assert etfr.type == "emtc"        # e-transfer in


def test_normalize_types_infers_from_description_when_code_unknown():
    t = _tx("XYZ", "C", desc="ATM deposit cash")
    normalize_types([t])
    assert t.type == "fd"


# --- own-account / inter-account transfers -> 'self' (so B2/B10 don't fire on sweeps) -------------
def test_internal_transfer_resolves_to_self():
    _, hint = canonical_counterparty("Transfer out - Origin ibnk cheq 3", [], "Acme Ltd.")
    assert hint == "self"
    _, hint2 = canonical_counterparty("member 9990001 test cheq", [], "Acme Ltd.")   # fake member no.
    assert hint2 == "self"


# --- ATM/cash fragments collapse to one bucket; PII is stripped -----------------------------------
def test_atm_cash_collapses_and_pii_redacted():
    name, hint = canonical_counterparty(
        "ATM Deposit - Cdn Exch - Originatm#AN3195 Description : Kootenay Savings Cu Trai", [], "Acme")
    assert name == "ATM / cash deposit" and hint == "cash"
    # normalize pass must drop embedded authorizer name / member numbers from the description
    # (fake PII — the redaction logic is identical; no real member data in the repo)
    t = _tx("to", "D", desc="Transfer out - Origin ibnk cheq 3Jane Q Testperson Auth by: 8888888-vict",
            cp="Transfer out - Origin ibnk cheq 3Jane Q Testperson Auth by: 8888888-vict")
    normalize_counterparties([t], [], "Acme")
    assert "Testperson" not in (t.desc or "") and "8888888" not in (t.desc or "")
    assert t.counterparty == "Inter-account transfer"


# --- counterparty resolver: deterministic hints resolve without a model; fail-closed on unknown -----
def test_resolver_deterministic_and_fail_closed():
    from decimal import Decimal
    roll = {
        "ATM / cash deposit": {"credit": Decimal("500"), "debit": Decimal("0"), "n": 5},
        "Institution: Province of BC": {"credit": Decimal("0"), "debit": Decimal("900"), "n": 8},
        "Inter-account transfer": {"credit": Decimal("100"), "debit": Decimal("100"), "n": 3},
        "Some Unknown Payee Inc": {"credit": Decimal("0"), "debit": Decimal("50"), "n": 2},
    }
    # enable_llm=False -> only deterministic hints resolve; the unknown stays unresolved (fail-closed)
    res = asyncio.run(
        resolve_cps(roll, nature_of_business="Licensed cannabis retailer", party_names=[],
                    entity_name="Acme Ltd.", enable_llm=False))
    assert is_expected("ATM / cash deposit", res) is True          # cash = ordinary takings
    assert is_expected("Institution: Province of BC", res) is True # institution
    assert is_expected("Inter-account transfer", res) is True      # self
    assert is_expected("Some Unknown Payee Inc", res) is False     # unresolved -> NOT expected (review)


# --- deterministic tabular reader captures common bank-export shapes (no model) --------------------
def _tab_ws(header, rows):
    from openpyxl import Workbook
    wb = Workbook(); ws = wb.active; ws.append(header)
    for r in rows:
        ws.append(r)
    return ws


def test_tabular_reader_debit_credit_columns():
    from edd.intake.adaptive_reader import read_tabular
    ws = _tab_ws(["Date", "Type", "Debit", "Credit", "Counterparty", "Balance"],
                 [["2026-06-02", "dep", None, 2000, "Cust", 12000],
                  ["2026-06-03", "chk", 800, None, "Rent", 11200],
                  ["2026-06-04", "dep", None, 500, "Cust2", 11700]])
    txns, status, rows_in, emitted = read_tabular(ws)
    assert emitted == 3
    from decimal import Decimal
    assert sum(abs(t.amount) for t in txns) == Decimal("3300")


def test_tabular_reader_reordered_and_parens_negative():
    from edd.intake.adaptive_reader import read_tabular
    # columns reordered; debits shown as (parentheses)
    ws = _tab_ws(["Counterparty", "Amount", "Balance", "Date", "Type"],
                 [["Cust", "2,000.00", "12,000.00", "2026-06-02", "dep"],
                  ["Rent", "(800.00)", "11,200.00", "2026-06-03", "chk"]])
    txns, status, rows_in, emitted = read_tabular(ws)
    assert emitted == 2
    dirs = {t.counterparty: t.direction for t in txns}
    assert dirs["Cust"] == "C" and dirs["Rent"] == "D"   # parentheses -> debit


def test_tabular_reader_synonym_headers():
    from edd.intake.adaptive_reader import read_tabular
    ws = _tab_ws(["Txn Date", "Posting Type", "Txn Amount", "Payee/Payer", "Running Bal"],
                 [["2026-06-02", "dep", 2000, "Cust", 12000],
                  ["2026-06-03", "chk", -800, "Rent", 11200]])
    txns, status, rows_in, emitted = read_tabular(ws)
    assert emitted == 2


# --- own-name account at another FI resolves to 'self' by NAME-match (Summit-Ridge's BMO case) -----
def test_own_name_counterparty_resolves_to_self():
    ent = "Summit Ridge Cannabis Company Ltd."
    # the member's own-name account at another institution -> self (structural name-match, not a code)
    assert canonical_counterparty("Summit Ridge", [], ent)[1] == "self"
    assert canonical_counterparty("Summit Ridge Cannabis Company", [], ent)[1] == "self"
    # a DIFFERENT company sharing common words must NOT false-match (high threshold)
    assert canonical_counterparty("Sky High Cannabis", [], ent)[1] != "self"
    assert canonical_counterparty("Earth Wind Logistics Inc", [], ent)[1] != "self"


# --- pure bank-memo boilerplate is NOT a counterparty (LIFT §5/§6b table pollution) ----------------
def test_bank_memo_boilerplate_is_not_a_counterparty():
    ent = "Maple Leaf Cannabis Corp."
    # transaction-type descriptions with no entity -> NO counterparty (empty), matching the
    # deterministic reader; they must not masquerade as named parties in §5/§6b or draw a licence check
    for memo in ("Deposit", "Clearing Cheque - Origin clearings", "Pre-Authorized Debit - Incoming Description",
                 "Pre-Authorized Credit - incoming - Originach Efdate Tran Amo",
                 "Post Amount (250.00) Fees (250.00) Maintenance Fee (250.00)"):
        assert canonical_counterparty(memo, [], ent)[0] == "", memo
    # real parties (even behind a boilerplate word) must be KEPT, never suppressed
    for real in ("Example Processor Inc", "Example Merchant Services Inc", "Payroll Co",
                 "1234567 B.C. LT", "Example Courier Co", "Terminal Fees", "Jordan Lee"):
        assert canonical_counterparty(real, [], ent)[0] != "", real


def test_boilerplate_suppression_does_not_touch_coverage_denominator():
    # coverage is RAW-based (a row still has a counterparty string), so suppressing the canonical name
    # cannot silently drop coverage below the gate floor — the suppression is a display/rollup concern.
    from edd.analysis.typologies import extraction_coverage
    from edd.intake.excel_cleaner import CleanTxn
    from decimal import Decimal as _D
    rows = [CleanTxn("A", 1, "2026-01-01", "fd", "C", _D("100"), None, "Deposit", "", "Deposit"),
            CleanTxn("A", 2, "2026-01-02", "paci", "C", _D("200"), None, "Example Processor Inc", "", "")]
    assert extraction_coverage(rows) == 1.0   # both rows carry a raw counterparty string
