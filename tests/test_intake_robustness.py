"""Intake-robustness regression tests.

Pins: the multi-sheet ingest regression, the unknown-direction money bucket, case-insensitive
pseudonym restore (incl. the Counterparty 1/10 prefix trap), and the registry blank-status
backstop. Run: pytest -q
"""
import os
import sys
from decimal import Decimal

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from edd.intake.excel_cleaner import clean_workbook, counterparty_rollup, CleanTxn
from edd.privacy import pseudonymize
from edd.models import MemberAssessment


# H2a — a notes/empty sheet must be SKIPPED, not nuke the workbook; a real txn sheet
#       missing its amount column must still fail closed (raise).
def test_multisheet_notes_sheet_skipped(tmp_path):
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active; ws.title = "Operating"
    ws.append(["Date", "Type", "Amount", "Direction", "Counterparty", "Description"])
    ws.append(["2026-03-01", "fd", 5000, "C", "Brinks", "cash deposit"])
    notes = wb.create_sheet("Notes")
    notes.append(["Reviewer notes — nothing structured here"])
    p = tmp_path / "wb.xlsx"; wb.save(p)
    txns, warn = clean_workbook(str(p))
    assert len(txns) == 1 and txns[0].amount == Decimal("5000")   # notes skipped, good tab kept


def test_txn_sheet_missing_amount_is_surfaced_not_silent(tmp_path):
    # a data-looking sheet with no money column must be SKIPPED WITH A WARNING, never silently
    # dropped and never raising (which would nuke the whole workbook via the orchestrator catch)
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active; ws.title = "Txns"
    ws.append(["Date", "Type", "Direction", "Counterparty"])     # looks like txns, NO amount
    ws.append(["2026-03-01", "fd", "C", "X"])
    p = tmp_path / "bad.xlsx"; wb.save(p)
    txns, warn = clean_workbook(str(p))
    assert txns == [] and any("skipped" in w.lower() and "Txns" in w for w in warn)


def test_nonstandard_amount_header_detected(tmp_path):
    # the money column labelled "Amount (CAD)" must still be found (not skipped)
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active; ws.title = "Acct"
    ws.append(["Date", "Type", "Amount (CAD)", "Direction", "Counterparty"])
    ws.append(["2026-03-01", "fd", 1234.56, "C", "Brinks"])
    p = tmp_path / "cad.xlsx"; wb.save(p)
    txns, warn = clean_workbook(str(p))
    assert len(txns) == 1 and txns[0].amount == Decimal("1234.56")


def test_bad_tab_does_not_nuke_good_tab(tmp_path):
    from openpyxl import Workbook
    wb = Workbook()
    good = wb.active; good.title = "Operating"
    good.append(["Date", "Type", "Amount", "Direction", "Counterparty"])
    good.append(["2026-03-01", "fd", 5000, "C", "Brinks"])
    summ = wb.create_sheet("Summary")                            # txn-like headers, no amount
    summ.append(["Date", "Type", "Direction", "Counterparty"])
    summ.append(["2026-03-31", "x", "C", "totals"])
    p = tmp_path / "mix.xlsx"; wb.save(p)
    txns, warn = clean_workbook(str(p))
    assert len(txns) == 1                                        # good tab survived the bad one
    assert any("Summary" in w for w in warn)                    # bad tab surfaced, not silent


# M5d — an unknown/neutral-direction amount must not vanish from the rollup
def test_counterparty_rollup_keeps_unknown_direction():
    t = CleanTxn(sheet="s", seq=1, date="2026-03-01", type="bf", direction="N",
                 amount=Decimal("500"), balance=None, counterparty="Acme", cp_role="", desc="")
    roll = counterparty_rollup([t])
    assert roll["Acme"]["other"] == Decimal("500")               # money kept, not dropped


# M5b — restore is case-insensitive (model may capitalise a token) and handles the 1/10 prefix
def test_pseudonym_restore_case_insensitive():
    mapping = {"Cedar Grove Cannabis Co": "the Entity", "Jordan Lee": "Party A"}
    a = MemberAssessment(recommendation="N/A",
                         narrative="The Entity paid party a in March.",
                         rationale=["the entity is compliant"], rfi=[])
    out = pseudonymize.restore(a, mapping)
    assert "Cedar Grove Cannabis Co" in out.narrative and "Entity" not in out.narrative
    assert "Jordan Lee" in out.narrative and "Party A" not in out.narrative
    assert "Cedar Grove Cannabis Co" in out.rationale[0]


def test_pseudonym_restore_prefix_safe():
    mapping = {"Alpha Co": "Counterparty 1", "Beta Co": "Counterparty 10"}
    a = MemberAssessment(recommendation="N/A",
                         narrative="Counterparty 10 and Counterparty 1 both received funds.", rfi=[])
    out = pseudonymize.restore(a, mapping)
    assert "Alpha Co" in out.narrative and "Beta Co" in out.narrative
    assert "Counterparty" not in out.narrative                   # neither mangled


# M5a — a blank registry status must NOT read as "active"
def test_provincial_blank_status_is_unverified(tmp_path):
    (tmp_path / "bc_lcrb.csv").write_text(
        "store_name,licence,status,expiry\nMaple Leaf Cannabis Store,CRS-1,,\n", encoding="utf-8")
    from edd.lookups.provincial_retail import ProvincialRetailRegistry
    reg = ProvincialRetailRegistry(province="BC", reference_dir=str(tmp_path))
    res = reg.check("Maple Leaf Cannabis Store")
    assert res.status == "unverified"                            # not "active"


# L3 — fetchers record a snapshot manifest (date + rows + sha256) for auditability
def test_snapshot_manifest_records_hash(tmp_path):
    import json
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
    import fetch_reference
    f = tmp_path / "ofac.csv"
    f.write_text("Some Person,OFAC\nAnother Person,OFAC\n", encoding="utf-8")
    fetch_reference._record_snapshot(str(f), rows=2, ref_dir=str(tmp_path))
    man = json.loads((tmp_path / "_snapshots.json").read_text())
    assert man["ofac.csv"]["rows"] == 2
    assert len(man["ofac.csv"]["sha256"]) == 64 and man["ofac.csv"]["fetched_utc"].endswith("Z")


if __name__ == "__main__":
    import tempfile, pathlib
    for _name, _fn in sorted(globals().items()):
        if _name.startswith("test_") and callable(_fn):
            import inspect
            if "tmp_path" in inspect.signature(_fn).parameters:
                _fn(pathlib.Path(tempfile.mkdtemp()))
            else:
                _fn()
    print("ALL ROUND-2 TESTS PASS")
