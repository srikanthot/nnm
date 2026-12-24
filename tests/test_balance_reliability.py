"""AXIS-A: the printed-balance RELIABILITY signal is STRUCTURAL, not a type code.

Reconcile-inclusion ("did this row's printed running balance anchor the reconciliation?") must be
decided by whether a balance token actually sits in the header's running-balance position — NOT by
`rec.code != "sys"`. Keying on the code was a proxy that (a) wrongly trusted a buried fee amount on a
NON-sys row as if it were a balance, and (b) would wrongly distrust a genuine header balance that
happened to carry a system code. This pins the structural rule so the reconcile verdict is accurate
(the whole point: the fail-closed floor should fire rarely and for the RIGHT reason).
"""
from __future__ import annotations
import os
import sys
from decimal import Decimal

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from edd.intake.exploded_reader import _rec_balance, _rec_amount, _Rec


def _rec(code: str, col_e: str, conts=None) -> _Rec:
    return _Rec(code=code, col_a=["01oct2026"], col_c="(100.00)", col_e=col_e, col_f=None,
                conts=conts or [])


# --- AXIS-A (amount side): a sys row's 'CAD <balance>' col C is the BALANCE, not the amount --------
# Maple Leaf Cannabis / Beacon-Cannabis: 'sys' rows print 'CAD  931,470.72' in col C, where the number is the
# running balance. Parsing it as the transaction amount produced ~$1M phantom 'system postings'
# (LIFT: 7 rows = a $6.46M phantom that polluted the counterparty table and §6). The amount must come
# from the posted 'Post Amount (x.xx)' figure, or be None — NEVER the balance.
def _sysrec(col_c, conts):
    return _Rec(code="sys", col_a=["30nov2026"], col_c=col_c, col_e="em Generated Entry - Origin system",
                col_f=None, conts=conts)


def test_sys_cad_balance_in_colc_is_not_the_amount():
    # a bare 'Reversed' sys row whose col C is 'CAD <balance>' carries NO transaction amount
    amt, _ = _rec_amount(_sysrec("CAD            931,470.72", ["Reversed"]))
    assert amt is None, f"the running balance was parsed as a transaction amount (got {amt})"


def test_sys_posted_charge_is_extracted_not_the_balance():
    # a sys row with a parenthesised Post Amount -> the real posted charge (negative), not the balance
    amt, from_post = _rec_amount(_sysrec("CAD            931,470.72",
                                         ["Post Amount (250.00) Fees (250.00)", "Maintenance Fee (250.00)"]))
    assert amt == Decimal("-250.00") and from_post is True, (amt, from_post)


def test_normal_numeric_colc_amount_is_untouched():
    # a genuine numeric col C amount (Acme-Cannabis-style sys rows, and all normal rows) is unaffected
    amt, _ = _rec_amount(_Rec(code="sys", col_a=["01oct2026"], col_c=46616.98, col_e=None,
                              col_f=None, conts=[]))
    assert amt == Decimal("46616.98")


def test_header_balance_is_reliable_regardless_of_code():
    # a genuine running balance in the header position (tracer then balance) is trusted even on a
    # system-coded row — structure decides, not the code string.
    val, reliable = _rec_balance(_rec("sys", "700857            2,031.20\nSystem Generated Entry"))
    assert val == Decimal("2031.20") and reliable is True


def test_buried_fee_on_non_sys_row_is_not_a_balance():
    # first line is free text; the only money tokens are POST-AMOUNT / FEE values on later lines —
    # these are NOT a running balance and must NOT be trusted, even though the code isn't 'sys'.
    rec = _rec(" wd", "em Generated Entry  - Origin system\nPost Amount   (200.00) Fees   (200.00)\nMaintenance Fee (200.00)")
    val, reliable = _rec_balance(rec)
    assert reliable is False, f"a buried fee was mistaken for a reliable balance (val={val})"


def test_normal_row_balance_still_reliable():
    val, reliable = _rec_balance(_rec("02sep2026", "800            17,065.17\nClearing Cheque"))
    assert val == Decimal("17065.17") and reliable is True


def test_overdraft_suffix_on_header_flips_sign_and_stays_reliable():
    val, reliable = _rec_balance(_rec("02oct2026", "806            (3,039.56)OD\nClearing Cheque Service Charge"))
    assert reliable is True and val < 0


# --- 'd' DEPOSIT-CODE NORMALIZATION (deterministic path) -------------------------------------------
# Some bank exports book a deposit under the shorthand 'd' instead of the canonical 'da'/'fd'. On the
# LLM/adaptive path _infer_type resolves it by description; the deterministic exploded path MUST do the
# same, else (a) a cash deposit >= $10k slips past the LCTR magic-number rule [da, fd] — a regulatory
# false negative — and (b) the type depends on whether the LLM ran (determinism break). Resolution is
# by DESCRIPTION, never a blanket map: a cheque deposit stays a cheque deposit (not cash).
from edd.intake.exploded_reader import _canonical_deposit_code, read_sheet
from edd.analysis.transactions import flag, load_rules
from openpyxl import Workbook

_RULES = load_rules()


def test_canonical_deposit_code_resolves_by_description():
    assert _canonical_deposit_code("d", "Deposit") == "fd"            # plain deposit -> cash
    assert _canonical_deposit_code("d", "ATM Cash Deposit") == "fd"   # cash/ATM -> cash
    assert _canonical_deposit_code("d", "Cheque Deposit") == "da"     # cheque -> stays a cheque deposit
    assert _canonical_deposit_code("d", "chq dep 5512") == "da"
    assert _canonical_deposit_code("paci", "Deposit") == "paci"       # a non-'d' code is NEVER touched
    assert _canonical_deposit_code("emtd", "") == "emtd"


def _exploded_ws(rows):
    """rows: (date, code, amount, balance, desc) -> a minimal exploded-format worksheet
    (header row + a description continuation row), the shape read_sheet consumes."""
    wb = Workbook(); ws = wb.active; ws.title = "CHQ 0"
    seq = 1
    for date, code, amount, balance, desc in rows:
        ws.append([date, code, amount, "CAD", balance, seq]); seq += 1
        if desc:
            ws.append([None, None, None, None, desc, None])
    return ws


def test_d_cash_deposit_normalized_to_fd_and_trips_lctr():
    ws = _exploded_ws([("01jul2026", "bf", None, 100000, ""),
                       ("02jul2026", "d", 10500.00, 110500, "Deposit")])   # a $10,500 CASH deposit
    txns, _rep = read_sheet(ws)
    dep = [t for t in txns if t.type != "bf"]
    assert len(dep) == 1 and dep[0].type == "fd", dep and dep[0].type   # resolved to cash deterministically
    omn = [f for f in flag(txns, _RULES) if f.rule_id == "over_magic_number"]
    assert any(abs(f.amount - Decimal("10500.00")) < Decimal("0.01") for f in omn), \
        "a cash deposit >= $10k was missed by the LCTR magic-number rule"


def test_d_cheque_deposit_stays_da_and_is_not_cash():
    ws = _exploded_ws([("01jul2026", "bf", None, 100000, ""),
                       ("02jul2026", "d", 12000.00, 112000, "Cheque Deposit 5512")])  # a $12k CHEQUE deposit
    txns, _rep = read_sheet(ws)
    dep = [t for t in txns if t.type != "bf"]
    assert len(dep) == 1 and dep[0].type == "da", dep and dep[0].type   # cheque stays a (non-cash) deposit
    flags = flag(txns, _RULES)
    # NOT swept into the cash monthly LCTR rule; IS surfaced as a cheque-deposited review item
    assert not any(f.rule_id == "large_cash_month" for f in flags), "cheque deposit wrongly treated as cash"
    assert any(f.rule_id == "cheque_deposited" for f in flags)


def test_d_cheque_deposit_not_in_cash_structuring():
    from edd.analysis import typologies as T
    # a near-threshold CHEQUE deposit must NOT trip B1 cash structuring (cheque != cash),
    # while a near-threshold CASH deposit must.
    ws = _exploded_ws([("01jul2026", "bf", None, 100000, ""),
                       ("02jul2026", "d", 9500.00, 109500, "Cheque Deposit"),
                       ("03jul2026", "d", 9500.00, 119000, "Deposit")])
    txns, _rep = read_sheet(ws)
    codes = {i.code: i for i in T.screen(txns, rules=_RULES)["indicators"]}
    b1 = codes.get("B1")
    assert b1 is not None and b1.count == 1, (b1.count if b1 else None)   # only the cash one


def test_d_monthly_cash_over_50k_trips_large_cash_month():
    rows = [("01jul2026", "bf", None, 0, "")]
    bal = 0
    for i in range(6):
        bal += 9000
        rows.append(("%02djul2026" % (i + 2), "d", 9000.00, bal, "Deposit"))   # 6 x $9,000 = $54,000 cash
    txns, _rep = read_sheet(_exploded_ws(rows))
    assert all(t.type == "fd" for t in txns if t.type != "bf")
    assert any(f.rule_id == "large_cash_month" for f in flag(txns, _RULES)), \
        "monthly cash over $50k was missed"
