"""Determinism regression — the deterministic spine produces a byte-identical numeric fingerprint for
the same input, on the PRODUCTION read_workbook path. SYNTHETIC data only.

The spine (intake -> counterparty rollup -> typology screen -> quarantine) must be reproducible: the
same workbook read twice yields the same fingerprint. This guards the reproducibility guarantee the
decision gate relies on.
"""
from __future__ import annotations
import asyncio
import os
import sys
from decimal import Decimal

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from edd.intake.adaptive_reader import read_workbook
from edd.intake.excel_cleaner import counterparty_rollup
from edd.analysis.typologies import screen as screen_typologies, extraction_coverage
from edd.validation import txn_quarantine


def _fixture(path: str) -> str:
    from openpyxl import Workbook
    wb = Workbook(); ws = wb.active; ws.title = "Transactions"
    ws.append(["Date", "Type", "Amount", "Counterparty", "Balance"])
    rows = [
        ("2026-06-01", "bf",   0,     "",            10000),
        ("2026-06-02", "paci", 5000,  "Processor A", 15000),
        ("2026-06-03", "fd",   4000,  "",            19000),
        ("2026-06-04", "padi", -3000, "Province",    16000),
        ("2026-06-05", "emtd", -1000, "Supplier Co", 15000),
        ("2026-06-06", "paci", 2500,  "Processor A", 17500),
    ]
    for r in rows:
        ws.append(list(r))
    wb.save(path)
    return path


def _signature(txns) -> tuple:
    """A fully-deterministic fingerprint of the spine's numeric output."""
    roll = counterparty_rollup(txns, [], "")
    typ = screen_typologies(txns, [], [], {})
    quar = txn_quarantine(txns)
    return (
        len(txns),
        str(sum((abs(t.amount) for t in txns if t.amount is not None), Decimal("0"))),
        sorted((k, str(v["credit"]), str(v["debit"])) for k, v in roll.items()),
        sorted((i.code, i.count, str(i.volume)) for i in typ["indicators"]),
        round(extraction_coverage(txns), 4),
        tuple(sorted(quar.items())),
    )


def test_spine_fingerprint_is_stable(tmp_path):
    p = _fixture(str(tmp_path / "member.xlsx"))
    a = _signature(asyncio.run(read_workbook(p, enable_llm=False))[0])
    b = _signature(asyncio.run(read_workbook(p, enable_llm=False))[0])
    assert a == b, "the deterministic spine produced different output for identical input"
