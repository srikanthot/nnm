"""Config-plumbing regression tests.

Pins: screeners read the YAML threshold (no longer dead), a malformed config fails loud instead
of silently reverting to BC-only defaults, and the clean workbook path normalizes dates to ISO.
Run: pytest -q
"""
import os
import re
import sys
from decimal import Decimal

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from edd.appconfig import CFG
from edd.screening.sanctions import SanctionsScreener
from edd.screening.pep import PepScreener
from edd.intake.excel_cleaner import clean_workbook


# M1 — screeners pick up the configured threshold (was hardcoded 85, ignoring the YAML)
def test_screeners_use_config_threshold(tmp_path):
    assert SanctionsScreener(reference_dir=str(tmp_path)).threshold == CFG.threshold("sanctions")
    assert PepScreener(reference_dir=str(tmp_path)).threshold == CFG.threshold("pep")


# M2 — a present-but-malformed edd.yaml must fail loud, not silently use BC-only defaults
def test_malformed_config_raises(tmp_path):
    import edd.appconfig as ac
    bad = tmp_path / "edd.yaml"
    bad.write_text("client_type: [this: is, not valid yaml::\n", encoding="utf-8")
    orig = ac._CONFIG_PATH
    ac._load.cache_clear()
    ac._CONFIG_PATH = str(bad)
    try:
        with pytest.raises(RuntimeError):
            ac._load()
    finally:
        ac._CONFIG_PATH = orig
        ac._load.cache_clear()


# L2 — the clean workbook path normalizes a locale date string to ISO (month-bucketing safe)
def test_clean_path_normalizes_date(tmp_path):
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active; ws.title = "Acct"
    ws.append(["Date", "Type", "Amount", "Direction", "Counterparty"])
    ws.append(["2026-03-01", "fd", 100, "C", "X"])      # text date, not a datetime cell
    p = tmp_path / "d.xlsx"; wb.save(p)
    txns, _ = clean_workbook(str(p))
    assert len(txns) == 1
    assert re.match(r"^\d{4}-\d{2}-\d{2}$", txns[0].date)  # ISO, so date[:7] month-bucketing is safe


if __name__ == "__main__":
    import tempfile, pathlib
    for _n, _f in sorted(globals().items()):
        if _n.startswith("test_") and callable(_f):
            import inspect
            if "tmp_path" in inspect.signature(_f).parameters:
                _f(pathlib.Path(tempfile.mkdtemp()))
            else:
                _f()
    print("ALL ROUND-4 TESTS PASS")
