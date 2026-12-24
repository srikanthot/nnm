"""Adaptive intake (Option C) — deterministic tests (no live model).

The agent is tested where it matters: the DETERMINISTIC applier + reconcile gate that turn its
structural recipe into numbers and VALIDATE it. These never call the model — they prove that a
correct recipe extracts correctly and reconciles, that a recipe with no balance column fails closed
(not_checkable), that IDs are rejected as money, and that an embedded amount is extracted by regex.
"""
import os
import sys
from decimal import Decimal

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from edd.intake import adaptive_reader as A


def _recipe(**kw):
    return A.LayoutRecipe(**kw)


def test_clean_tabular_extracts_and_reconciles():
    grid = [
        ["Date", "Type", "Amount", "Balance"],
        ["2026-01-01", "bf", None, "1000.00"],
        ["2026-01-02", "emtc", "500.00", "1500.00"],
        ["2026-01-03", "emtd", "-200.00", "1300.00"],
        ["Page 1 of 2", None, None, None],              # furniture
        ["2026-01-05", "da", "1000.00", "2300.00"],
    ]
    r = _recipe(layout="tabular", header_rule="date_in_col", header_col=0, date_col=0, type_col=1,
                amount_col=2, balance_col=3, sign="amount_signed", desc_cols=[1],
                furniture_regexes=[r"Page \d+ of \d+"])
    txns = A.apply_recipe(grid, r, sheet="T")
    status, _ = A.reconcile(txns)
    credits = sum((t.amount for t in txns if t.direction == "C" and t.amount), Decimal(0))
    debits = sum((t.amount for t in txns if t.direction == "D" and t.amount), Decimal(0))
    assert len(txns) == 4                       # bf + 3 txns; header row + furniture dropped
    assert status == "reconciled"
    assert credits == Decimal("1500.00") and debits == Decimal("200.00")
    assert all(t.amount is None or isinstance(t.amount, Decimal) for t in txns)   # Decimal, never float


def test_no_balance_column_fails_closed_not_checkable():
    grid = [["2026-01-02", "emtc", "500.00"], ["2026-01-03", "emtd", "-200.00"]]
    r = _recipe(layout="tabular", header_rule="date_in_col", header_col=0, date_col=0, type_col=1,
                amount_col=2, balance_col=-1, sign="amount_signed")
    txns = A.apply_recipe(grid, r, sheet="T")
    status, _ = A.reconcile(txns)
    assert status == "not_checkable"            # cannot verify without a balance -> fail closed


def test_money_rejects_ids_and_scientific():
    assert A._money("1,234.56") == Decimal("1234.56")
    assert A._money("2.02606100846126e+19") is None       # scientific-notation ID
    assert A._money("86883139885400") is None             # 14-digit reference, not money (>1e12)
    assert A._money("-200.00") == Decimal("-200.00")


def test_amount_regex_extracts_embedded_amount():
    # a cell packs a reference AND the amount: '515817045            1,234.56'
    assert A._money("515817045            1,234.56", r"[\d,]+\.\d{2}\s*$") == Decimal("1234.56")
    # without the regex, the packed cell is not clean money
    assert A._money("515817045            1,234.56") is None


def test_header_detection_rules():
    r_date = _recipe(header_rule="date_in_col", header_col=0)
    assert A._is_header(["2026-01-02", "x"], r_date) is True
    assert A._is_header(["Description:", "x"], r_date) is False
    r_code = _recipe(header_rule="code_in_col", header_col=1)
    assert A._is_header(["x", "emtd"], r_code) is True
    assert A._is_header(["x", "some long free text"], r_code) is False


def test_render_sample_masks_long_numbers():
    grid = [["2026-06-10", "emtd", "-10000", "686061213"]]
    masked = A.render_sample(grid, mask=True)
    assert "10000" not in masked and "686061213" not in masked   # amounts/accounts hidden
    assert "2026" in masked and "emtd" in masked                 # date/type structure preserved


def test_row_conservation_every_row_accounted():
    """Gate 1: every non-empty source row is categorised (header/continuation/furniture/pre-header);
    unaccounted must be 0, and dropped records are COUNTED, never silent. This is the safeguard both
    the code review and the extraction research flagged as the #1 missing control on the LLM path."""
    grid = [
        ["4870", "221"],                                  # furniture (bare numbers)
        ["515817045   6,725.00", "465"],                  # header 1
        ["ATM Deposit", None],                            # continuation
        ["Description : X", None],                        # continuation
        ["890695   2,900.00", "817"],                     # header 2
        ["Transfer out", None],                           # continuation
    ]
    r = _recipe(layout="exploded", header_rule="regex", header_regex=r"^\s*\d{5,}\s+[\d,]+\.\d{2}",
                header_col=0, amount_col=0, amount_regex=r"[\d,]+\.\d{2}\s*$", sign="from_description",
                credit_keywords=["deposit"], debit_keywords=["transfer out"], desc_cols=[0],
                furniture_regexes=[r"^\s*\d+\s+\d+\s*$"])
    txns, cons = A.apply_recipe_report(grid, r, sheet="T")
    assert cons["rows_in"] == 6
    assert cons["unaccounted"] == 0                       # nothing fell through
    assert cons["furniture"] == 1 and cons["headers"] == 2 and cons["continuations"] == 3
    assert cons["emitted"] == 2 and cons["dropped_empty"] == 0
    # the counts must tie: furniture + headers + continuations + pre_header == rows_in
    assert (cons["furniture"] + cons["headers"] + cons["continuations"] + cons["pre_header"]) == cons["rows_in"]


def test_amount_verbatim_check():
    # the amount's digits must literally appear in the record's source text
    rows = [["515817045   6,725.00", "465"], ["ATM Deposit", None]]
    assert A._amount_verbatim(rows, Decimal("6725.00")) is True     # '6,725.00' is in the source
    assert A._amount_verbatim(rows, Decimal("9999.00")) is False    # not in the source -> reject
    assert A._amount_verbatim(rows, None) is True                   # no amount -> nothing to verify


def test_duplicate_detection():
    grid = [
        ["111   100.00", "1"], ["ATM Deposit", None],
        ["111   100.00", "2"], ["ATM Deposit", None],   # identical txn (same date/amt/dir/cp/desc)
    ]
    r = _recipe(layout="exploded", header_rule="regex", header_regex=r"^\s*\d+\s+[\d,]+\.\d{2}",
                header_col=0, amount_col=0, amount_regex=r"[\d,]+\.\d{2}\s*$", sign="from_description",
                credit_keywords=["deposit"], desc_cols=[0])
    _txns, cons = A.apply_recipe_report(grid, r, sheet="T")
    assert cons["duplicates"] == 1 and cons["verbatim_fail"] == 0


def test_messy_one_column_ref_plus_amount_cleaned():
    """The hard case: a reference and the amount are MASHED into one cell, direction is in the
    description words, and there's a summary block to skip. Everything is separated by the recipe +
    deterministic code (header_regex boundaries, amount_regex splits the amount, keywords set direction)."""
    grid = [
        ["4870", "221"],                                  # summary/furniture (bare numbers)
        ["l 22Jun2026", "1398"],                          # summary/furniture (date-ish)
        ["515817045             6,725.00", "465"],        # header: ref + amount, ATM deposit (credit)
        ["ATM Deposit - Cdn Exch", None],
        ["Description : Coast Capital", None],
        ["890695             2,900.00", "817"],           # header: transfer out (debit)
        ["Transfer out - Origin ibnk", None],
        ["cheq 3 Jane Payee", None],
    ]
    r = _recipe(layout="exploded", header_rule="regex",
                header_regex=r"^\s*\d{5,}\s+[\d,]+\.\d{2}\s*$", header_col=0,
                amount_col=0, amount_regex=r"[\d,]+\.\d{2}\s*$", date_col=-1, balance_col=-1,
                sign="from_description", credit_keywords=["deposit"],
                debit_keywords=["transfer out", "cheq", "cheque", "withdrawal"], desc_cols=[0],
                furniture_regexes=[r"^\s*\d+\s+\d+\s*$", r"^l\s"])
    txns = A.apply_recipe(grid, r, sheet="CASH")
    assert len(txns) == 2                                 # 2 real records; summary rows skipped
    deposit = txns[0]
    assert deposit.direction == "C" and deposit.amount == Decimal("6725.00")
    out = txns[1]
    assert out.direction == "D" and out.amount == Decimal("2900.00")   # amount split from the ref, sign from words


def test_date_found_inside_description_text():
    """Dates often live in the description, not a tidy column (e.g. a cash tab's 'Hold 3 days until
    15Jun2026'). The applier must find a date ANYWHERE in the record so the time-based analysis runs."""
    grid = [
        ["515817045             6,725.00", "465"],
        ["ATM Deposit - Cdn Exch", None],
        ["Card Deposit Hold 3 days for 1,855.00 until 15Jun2026", None],
    ]
    r = _recipe(layout="exploded", header_rule="regex", header_regex=r"^\s*\d{5,}\s+[\d,]+\.\d{2}",
                header_col=0, amount_col=0, amount_regex=r"[\d,]+\.\d{2}\s*$", date_col=-1,
                sign="from_description", credit_keywords=["deposit"], desc_cols=[0])
    txns = A.apply_recipe(grid, r, sheet="CASH")
    assert len(txns) == 1
    assert txns[0].date == "2026-06-15"        # pulled from 'until 15Jun2026' in the description
    assert txns[0].amount == Decimal("6725.00") and txns[0].direction == "C"


def test_exploded_balance_on_continuation_row():
    # header has an ID in the balance column; the real balance is on a continuation row -> picked up,
    # and the ID (scientific/huge) is rejected.
    grid = [
        ["2026-01-02", "emtd", "-100.00", "2.0e+19"],   # header: col3 is an ID
        [None, None, None, "900.00"],                   # continuation: the real balance
        ["2026-01-03", "emtc", "50.00", "950.00"],
    ]
    r = _recipe(layout="exploded", header_rule="date_in_col", header_col=0, date_col=0, type_col=1,
                amount_col=2, balance_col=3, sign="amount_signed", desc_cols=[])
    txns = A.apply_recipe(grid, r, sheet="T")
    assert txns[0].balance == Decimal("900.00")         # continuation balance, not the ID
    status, _ = A.reconcile(txns)
    assert status == "reconciled"
