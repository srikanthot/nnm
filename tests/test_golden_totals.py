"""Golden transaction-total regression — on the PRODUCTION read_workbook path, SYNTHETIC data only.

Pins that the deterministic spine's per-type totals and reconcile status do not drift: build a small
workbook with known totals and a reconciling running balance, read it through the production path, and
assert the per-type sums and the 'reconciled' verdict. No real member data is used.
"""
from __future__ import annotations
import asyncio
import os
import sys
from collections import defaultdict
from decimal import Decimal

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from edd.intake.adaptive_reader import read_workbook


def _fixture(path: str) -> str:
    from openpyxl import Workbook
    wb = Workbook(); ws = wb.active; ws.title = "Transactions"
    ws.append(["Date", "Type", "Amount", "Counterparty", "Balance"])
    rows = [
        ("2026-06-01", "bf",   0,     "",            10000),
        ("2026-06-02", "paci", 5000,  "Processor A", 15000),
        ("2026-06-03", "paci", 5000,  "Processor A", 20000),
        ("2026-06-04", "paci", 5000,  "Processor A", 25000),
        ("2026-06-05", "fd",   4000,  "",            29000),
        ("2026-06-06", "fd",   4000,  "",            33000),
        ("2026-06-07", "padi", -3000, "Province",    30000),
        ("2026-06-08", "padi", -3000, "Province",    27000),
        ("2026-06-09", "emtd", -1000, "Supplier Co", 26000),
    ]
    for r in rows:
        ws.append(list(r))
    wb.save(path)
    return path

# type code -> (expected absolute total, tolerance %)
GOLDEN = {"paci": (15000, 0), "fd": (8000, 0), "padi": (6000, 0), "emtd": (1000, 0)}


def test_golden_type_totals_and_reconcile(tmp_path):
    txns, meta = asyncio.run(read_workbook(_fixture(str(tmp_path / "member.xlsx")), enable_llm=False))
    # amounts must be exact Decimal, never float
    assert all(t.amount is None or isinstance(t.amount, Decimal) for t in txns)
    by: dict[str, Decimal] = defaultdict(Decimal)
    for t in txns:
        if t.amount and t.type != "bf":
            by[t.type] += abs(t.amount)
    for code, (val, tol) in GOLDEN.items():
        got = by[code]
        assert abs(got - Decimal(val)) <= Decimal(val) * Decimal(tol) / 100 + Decimal("0.01"), \
            f"{code}: {got} != {val}"
    assert meta.recon.status == "reconciled", meta.recon.status
