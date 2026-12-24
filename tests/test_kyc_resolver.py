"""Adaptive KYC resolver — deterministic tests (no live model).

Covers the two non-vision paths (Word doc, typed KYC sheet) + the normalisation/validation that
every path funnels through. The vision path is exercised live only (EDD_LIVE_TESTS=1) since it needs
the model + an image.
"""
import glob
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from edd.intake import kyc_resolver as K
from edd.models import Role


def test_typed_kyc_sheet_grid_extracts_parties():
    grid = [
        ["Customer Name", "Acme Cannabis Ltd."],
        ["Occupation or Nature of Business", "Licensed cannabis retailer"],
        ["Case Number", "99887766"],
        ["Province", "BC"],
        ["Name", "Title", "Ownership"],
        ["Jane Owner", "President", "60%"],
        ["Bob Owner", "Director", "40%"],
    ]
    found, f = K._typed_kyc_from_grid(grid)
    assert found
    assert f["entity"] == "Acme Cannabis Ltd." and f["case"] == "99887766"
    assert "cannabis" in f["nature"].lower()
    assert {p["name"] for p in f["parties"]} == {"Jane Owner", "Bob Owner"}


def test_normalise_maps_type_role_and_flags_ownership():
    r = K._normalise("123", "Acme Ltd.", [{"name": "A", "title": "President", "ownership": "50%"},
                                          {"name": "B", "title": "Director", "ownership": "30%"}],
                     "Licensed cannabis retailer", "BC", ["Retail Operator License"], source="excel_typed")
    assert r.client_type == "cannabis" and r.province == "BC" and r.licence_asserted is True
    assert any(p.name == "Acme Ltd." and p.role == Role.entity for p in r.parties)
    # 50 + 30 = 80% (outside the ±10% tolerance) -> ownership warning
    assert any("not ~100%" in w for w in r.warnings)


def test_normalise_no_entity_and_no_parties_warns():
    r = K._normalise("", "", [], "", "", [], source="none")
    assert any("entity" in w.lower() for w in r.warnings)
    assert any("no related parties" in w.lower() for w in r.warnings)


try:
    import pytest
    import asyncio

    @pytest.mark.skipif(os.getenv("EDD_LIVE_TESTS") != "1",
                        reason="live vision test; set EDD_LIVE_TESTS=1 to run")
    def test_resolve_screenshot_via_vision():
        from edd.config import foundry_chat_client
        foundry_chat_client.cache_clear()
        src = glob.glob(os.path.join(os.path.dirname(__file__), "..", "data", "source", "*.xlsx"))
        if not src:
            pytest.skip("no source workbook present")
        r = asyncio.run(K.resolve("", src[0], enable_vision=True))
        assert r.source == "excel_vision"
        assert r.entity_name and len([p for p in r.parties if p.role != Role.entity]) >= 1
except ImportError:   # pragma: no cover
    pass
