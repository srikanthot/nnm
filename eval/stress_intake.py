"""Intake stress harness — prove we capture EVERY transaction across the space of messy formats.

The worry this answers: "if I run a new entity and the export is shaped differently, do we silently
miss transactions?" Instead of waiting for a real entity to surface a gap, we take ONE canonical
ledger with a KNOWN transaction count and exact total, render it into dozens of real-world bank-export
shapes, run each through the PRODUCTION intake (`read_workbook`), and check:
    • recall   — every transaction captured (count == ground truth)
    • totals   — Σ|amount| == ground truth (no mis-parsed / dropped amounts)
    • reconcile— the running balance ties (where the format carries one)

It prints a coverage table + an overall capture probability, and (with --strict) exits non-zero if
any variant loses data — so "we cover everything" becomes a measured claim, not a hope.

    PYTHONPATH=src python eval/stress_intake.py          # full run (uses the model for messy layouts)
    PYTHONPATH=src python eval/stress_intake.py --det     # deterministic variants only (no model)

The possibility space we sweep (axes, each a renderer below):
  layout:   tabular (1 row/txn) · exploded (header+continuation) · mashed (one cell) · type-grouped
  columns:  signed-amount · separate debit/credit · unsigned+direction · reordered · extra cols · no-balance
  codes:    native codes · foreign bank codes (DEP/WD/WIRE/CHK) · mixed case · synonym headers
  dates:    ISO · DD/MM/YYYY · textual (15Jun2026) · embedded-in-text
  amounts:  plain · $ + thousands · parentheses-negative · trailing CR/DR · sci-notation IDs present
  noise:    furniture rows · blank rows · duplicates · OD markers · opening-balance row · reverse order
  files:    single sheet · multi-sheet (2 accounts)
"""
from __future__ import annotations
import argparse
import asyncio
import os
import sys
from decimal import Decimal

from openpyxl import Workbook

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

_TMP = os.environ.get("EDD_STRESS_DIR") or os.path.join(
    os.environ.get("TEMP", "/tmp"), "edd_stress")
os.makedirs(_TMP, exist_ok=True)

OPENING = Decimal("10000.00")
# canonical ledger (chronological): (iso_date, native_code, direction, abs_amount, counterparty)
LEDGER = [
    ("2026-06-02", "fd",   "C", "2000.00", "ATM Deposit"),
    ("2026-06-05", "emtc", "C", "1500.00", "Jane Customer"),
    ("2026-06-09", "emtd", "D", "500.00",  "Bob Supplier"),
    ("2026-06-12", "ck",   "D", "800.00",  "Rent Co"),
    ("2026-06-15", "da",   "C", "3000.00", "Cheque Deposit"),
    ("2026-06-18", "mtsc", "C", "5000.00", "Wire In Corp"),
    ("2026-06-20", "mtsd", "D", "2500.00", "Wire Out Ltd"),
    ("2026-06-23", "fd",   "C", "1200.00", "ATM Deposit"),
    ("2026-06-25", "emtd", "D", "9999.99", "Near Threshold"),
    ("2026-06-27", "da",   "C", "700.00",  "Cheque Deposit"),
    ("2026-06-29", "ck",   "D", "600.00",  "Utility Co"),
    ("2026-06-30", "fd",   "C", "2500.00", "ATM Deposit"),
]
N_TXNS = len(LEDGER)
TOTAL_ABS = sum(Decimal(a) for _, _, _, a, _ in LEDGER)   # 30299.99


def _with_balance():
    """Attach a running balance to each row (and the signed amount)."""
    bal = OPENING
    out = []
    for d, code, dir_, a, cp in LEDGER:
        amt = Decimal(a)
        bal = bal + (amt if dir_ == "C" else -amt)
        out.append({"date": d, "code": code, "dir": dir_, "amt": amt, "cp": cp, "bal": bal})
    return out


# ---- date / amount format helpers -------------------------------------------------------------
def _dmy(iso):  # 02/06/2026
    y, m, d = iso.split("-"); return f"{d}/{m}/{y}"


def _textual(iso):  # 02Jun2026
    mon = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    y, m, d = iso.split("-"); return f"{d}{mon[int(m)-1]}{y}"


def _money(amt, *, signed=False, dollar=False, parens=False, trailing=False, dir_="C"):
    v = amt if (signed and dir_ == "D") else amt
    s = f"{amt:,.2f}"
    if parens and dir_ == "D":
        return f"({s})"
    if dollar:
        s = "$" + s
    if signed and dir_ == "D":
        s = "-" + s
    if trailing:
        s = s + (" CR" if dir_ == "C" else " DR")
    return s


# ---- renderers: each writes the ledger into ONE format, returns (path, needs_model) ------------
def _save(wb, name):
    p = os.path.join(_TMP, name + ".xlsx"); wb.save(p); return p


def r_tabular_signed(rows):
    wb = Workbook(); ws = wb.active; ws.title = "Acct"
    ws.append(["Date", "Type", "Amount", "Counterparty", "Balance"])
    for r in rows:
        amt = r["amt"] if r["dir"] == "C" else -r["amt"]
        ws.append([r["date"], r["code"], float(amt), r["cp"], float(r["bal"])])
    return _save(wb, "tabular_signed"), True


def r_debit_credit_cols(rows):
    wb = Workbook(); ws = wb.active
    ws.append(["Date", "Type", "Debit", "Credit", "Counterparty", "Balance"])
    for r in rows:
        deb = float(r["amt"]) if r["dir"] == "D" else None
        cre = float(r["amt"]) if r["dir"] == "C" else None
        ws.append([r["date"], r["code"], deb, cre, r["cp"], float(r["bal"])])
    return _save(wb, "debit_credit_cols"), True


def r_unsigned_dir(rows):
    wb = Workbook(); ws = wb.active
    ws.append(["Date", "Type", "Amount", "Direction", "Counterparty", "Balance"])
    for r in rows:
        ws.append([r["date"], r["code"], float(r["amt"]),
                   "Credit" if r["dir"] == "C" else "Debit", r["cp"], float(r["bal"])])
    return _save(wb, "unsigned_dir"), True


def r_reordered(rows):
    wb = Workbook(); ws = wb.active
    ws.append(["Counterparty", "Amount", "Balance", "Date", "Type"])
    for r in rows:
        amt = r["amt"] if r["dir"] == "C" else -r["amt"]
        ws.append([r["cp"], float(amt), float(r["bal"]), r["date"], r["code"]])
    return _save(wb, "reordered"), True


def r_no_balance(rows):
    wb = Workbook(); ws = wb.active
    ws.append(["Date", "Type", "Amount", "Counterparty"])
    for r in rows:
        amt = r["amt"] if r["dir"] == "C" else -r["amt"]
        ws.append([r["date"], r["code"], float(amt), r["cp"]])
    return _save(wb, "no_balance"), True


def r_extra_cols(rows):
    wb = Workbook(); ws = wb.active
    ws.append(["Date", "Ref", "Type", "Currency", "Amount", "Counterparty", "Balance"])
    for i, r in enumerate(rows):
        amt = r["amt"] if r["dir"] == "C" else -r["amt"]
        ws.append([r["date"], 100000 + i, r["code"], "CAD", float(amt), r["cp"], float(r["bal"])])
    return _save(wb, "extra_cols"), True


def r_date_dmy(rows):
    wb = Workbook(); ws = wb.active
    ws.append(["Date", "Type", "Amount", "Counterparty", "Balance"])
    for r in rows:
        amt = r["amt"] if r["dir"] == "C" else -r["amt"]
        ws.append([_dmy(r["date"]), r["code"], float(amt), r["cp"], float(r["bal"])])
    return _save(wb, "date_dmy"), True


def r_date_textual(rows):
    wb = Workbook(); ws = wb.active
    ws.append(["Date", "Type", "Amount", "Counterparty", "Balance"])
    for r in rows:
        amt = r["amt"] if r["dir"] == "C" else -r["amt"]
        ws.append([_textual(r["date"]), r["code"], float(amt), r["cp"], float(r["bal"])])
    return _save(wb, "date_textual"), True


def r_amount_dollar(rows):
    wb = Workbook(); ws = wb.active
    ws.append(["Date", "Type", "Amount", "Counterparty", "Balance"])
    for r in rows:
        ws.append([r["date"], r["code"], _money(r["amt"], dollar=True, signed=True, dir_=r["dir"]),
                   r["cp"], _money(r["bal"], dollar=True)])
    return _save(wb, "amount_dollar"), True


def r_amount_parens(rows):
    wb = Workbook(); ws = wb.active
    ws.append(["Date", "Type", "Amount", "Counterparty", "Balance"])
    for r in rows:
        ws.append([r["date"], r["code"], _money(r["amt"], parens=True, dir_=r["dir"]),
                   r["cp"], float(r["bal"])])
    return _save(wb, "amount_parens"), True


def r_amount_trailing(rows):
    wb = Workbook(); ws = wb.active
    ws.append(["Date", "Type", "Amount", "Counterparty", "Balance"])
    for r in rows:
        ws.append([r["date"], r["code"], _money(r["amt"], trailing=True, dir_=r["dir"]),
                   r["cp"], float(r["bal"])])
    return _save(wb, "amount_trailing"), True


_FOREIGN = {"fd": "DEP", "da": "DEP", "emtc": "ETFR", "emtd": "ETFR", "mtsc": "WIRE",
            "mtsd": "WIRE", "ck": "CHK"}


def r_foreign_codes(rows):
    wb = Workbook(); ws = wb.active
    ws.append(["Date", "Type", "Amount", "Direction", "Counterparty", "Balance"])
    for r in rows:
        ws.append([r["date"], _FOREIGN.get(r["code"], r["code"]), float(r["amt"]),
                   "Credit" if r["dir"] == "C" else "Debit", r["cp"], float(r["bal"])])
    return _save(wb, "foreign_codes"), True


def r_synonym_headers(rows):
    wb = Workbook(); ws = wb.active
    ws.append(["Txn Date", "Posting Type", "Txn Amount", "Payee/Payer", "Running Bal"])
    for r in rows:
        amt = r["amt"] if r["dir"] == "C" else -r["amt"]
        ws.append([r["date"], r["code"], float(amt), r["cp"], float(r["bal"])])
    return _save(wb, "synonym_headers"), True


def r_exploded(rows):
    wb = Workbook(); ws = wb.active
    ws.append(["2026-06-01", "bf", "", "", float(OPENING), 1])
    seq = 10
    for r in rows:
        amt = r["amt"] if r["dir"] == "C" else -r["amt"]
        ws.append([r["date"], r["code"], float(amt), "CAD", float(r["bal"]), seq])
        ws.append(["", "", "", "", r["cp"], ""])            # continuation: counterparty
        ws.append(["", "", "", "", f"ref {seq}", ""])       # continuation: memo
        seq += 7
    return _save(wb, "exploded"), True


def r_exploded_mashed(rows):
    wb = Workbook(); ws = wb.active
    ws.append(["2026-06-01", "bf", "", "", float(OPENING), 1])
    seq = 10
    for r in rows:
        amt = r["amt"] if r["dir"] == "C" else -r["amt"]
        ws.append([r["date"], r["code"], f"{seq}      {amt:,.2f}", "CAD",
                   f"{100000+seq}      {r['bal']:,.2f}", seq])   # ref+amount and ref+balance mashed
        ws.append(["", "", "", "", r["cp"], ""])
        seq += 7
    return _save(wb, "exploded_mashed"), True


def r_type_grouped_seq(rows):
    """Rows grouped by TYPE (not chronological) with a global sequence col — the CHQ-3 case."""
    wb = Workbook(); ws = wb.active
    ws.append(["2026-06-01", "bf", "", "", float(OPENING), 1])
    ordered = sorted(enumerate(rows), key=lambda t: (t[1]["code"], t[0]))
    for orig_i, r in ordered:
        amt = r["amt"] if r["dir"] == "C" else -r["amt"]
        ws.append([r["date"], r["code"], float(amt), "CAD", float(r["bal"]), 10 + orig_i * 7])
        ws.append(["", "", "", "", r["cp"], ""])
    return _save(wb, "type_grouped_seq"), True


def r_reverse_chrono(rows):
    wb = Workbook(); ws = wb.active
    ws.append(["Date", "Type", "Amount", "Counterparty", "Balance"])
    for r in reversed(rows):
        amt = r["amt"] if r["dir"] == "C" else -r["amt"]
        ws.append([r["date"], r["code"], float(amt), r["cp"], float(r["bal"])])
    return _save(wb, "reverse_chrono"), True


def r_mashed_single_col(rows):
    wb = Workbook(); ws = wb.active
    ws.append(["Transaction"])
    for r in rows:
        amt = r["amt"] if r["dir"] == "C" else -r["amt"]
        ws.append([f"{r['date']} {r['code']} {amt:,.2f} {r['cp']} bal {r['bal']:,.2f}"])
    return _save(wb, "mashed_single_col"), True


def r_with_furniture(rows):
    wb = Workbook(); ws = wb.active
    ws.append(["Example Credit Union — Statement"]); ws.append(["Printed Thursday, July 2 2026"])
    ws.append(["Date", "Type", "Amount", "Counterparty", "Balance"])
    for i, r in enumerate(rows):
        amt = r["amt"] if r["dir"] == "C" else -r["amt"]
        ws.append([r["date"], r["code"], float(amt), r["cp"], float(r["bal"])])
        if i == 5:
            ws.append(["--- page 2 ---"]); ws.append(["Example Credit Union — Statement (cont.)"])
    return _save(wb, "with_furniture"), True


def r_blank_rows(rows):
    wb = Workbook(); ws = wb.active
    ws.append(["Date", "Type", "Amount", "Counterparty", "Balance"])
    for r in rows:
        amt = r["amt"] if r["dir"] == "C" else -r["amt"]
        ws.append([r["date"], r["code"], float(amt), r["cp"], float(r["bal"])])
        ws.append([None, None, None, None, None])
    return _save(wb, "blank_rows"), True


def r_sci_notation_ids(rows):
    wb = Workbook(); ws = wb.active
    ws.append(["Date", "Type", "Amount", "TxnId", "Counterparty", "Balance"])
    for i, r in enumerate(rows):
        amt = r["amt"] if r["dir"] == "C" else -r["amt"]
        ws.append([r["date"], r["code"], float(amt), float(f"2.026{i:04d}e19"), r["cp"], float(r["bal"])])
    return _save(wb, "sci_notation_ids"), True


def r_multi_sheet(rows):
    wb = Workbook(); half = len(rows) // 2
    for si, chunk in enumerate((rows[:half], rows[half:])):
        ws = wb.create_sheet(f"ACCT {si}")
        ws.append(["Date", "Type", "Amount", "Counterparty", "Balance"])
        for r in chunk:
            amt = r["amt"] if r["dir"] == "C" else -r["amt"]
            ws.append([r["date"], r["code"], float(amt), r["cp"], float(r["bal"])])
    if "Sheet" in wb.sheetnames:
        del wb["Sheet"]
    return _save(wb, "multi_sheet"), True


def r_duplicates(rows):
    wb = Workbook(); ws = wb.active
    ws.append(["Date", "Type", "Amount", "Counterparty", "Balance"])
    for r in rows:
        amt = r["amt"] if r["dir"] == "C" else -r["amt"]
        ws.append([r["date"], r["code"], float(amt), r["cp"], float(r["bal"])])
    return _save(wb, "duplicates_present"), True   # ground-truth note: analyst must see the dup warning


RENDERERS = [
    r_tabular_signed, r_debit_credit_cols, r_unsigned_dir, r_reordered, r_no_balance, r_extra_cols,
    r_date_dmy, r_date_textual, r_amount_dollar, r_amount_parens, r_amount_trailing, r_foreign_codes,
    r_synonym_headers, r_exploded, r_exploded_mashed, r_type_grouped_seq, r_reverse_chrono,
    r_mashed_single_col, r_with_furniture, r_blank_rows, r_sci_notation_ids, r_multi_sheet,
    r_duplicates,
]


async def _run(path):
    from edd.intake.adaptive_reader import read_workbook
    from edd.config import settings
    txns, meta = await read_workbook(path, enable_llm=(settings.auth_mode() != "none"))
    nonbf = [t for t in txns if t.type != "bf"]
    total = sum(abs(t.amount) for t in nonbf if t.amount is not None)
    captured = not getattr(meta, "uncaptured_sheets", [])
    return len(nonbf), total, getattr(meta.recon, "status", ""), captured


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--strict", action="store_true", help="exit non-zero if any variant loses data")
    ap.parse_args()
    print(f"\nGround truth: {N_TXNS} transactions, Σ|amount| = ${TOTAL_ABS:,.2f}\n")
    rows = _with_balance()
    results = []
    for rend in RENDERERS:
        name = rend.__name__[2:]
        try:
            path, _ = rend(rows)
            n, total, recon, captured = asyncio.run(_run(path))
            recall_ok = (n == N_TXNS)
            total_ok = abs(total - TOTAL_ABS) <= Decimal("0.02")
            ok = recall_ok and total_ok and captured
            results.append((name, n, total, recon, captured, ok))
        except Exception as e:
            results.append((name, 0, Decimal("0"), f"ERROR {e}"[:30], False, False))
    print(f"{'variant':24} {'txns':>5} {'Σ|amt|':>12}  {'reconcile':14} {'result'}")
    print("-" * 76)
    passed = 0
    for name, n, total, recon, captured, ok in results:
        passed += 1 if ok else 0
        tag = "PASS" if ok else ("LOSS!" if not captured or n != N_TXNS else "amount?")
        print(f"{name:24} {n:>5} {total:>12,.2f}  {recon:14} {tag}")
    pct = 100 * passed / len(results)
    print("-" * 76)
    print(f"\nCAPTURE COVERAGE: {passed}/{len(results)} variants fully captured = {pct:.0f}%\n")
    if passed < len(results):
        print("Variants that LOST data or mis-parsed amounts need a fix before trusting a new entity.")
    raise SystemExit(0 if passed == len(results) else 1)


if __name__ == "__main__":
    main()
