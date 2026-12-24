"""Deterministic tests for the output / privacy features (no model/network needed).

Covers: client-type classification, province routing, criminal all-province coverage,
PII pseudonymization round-trip, and the audit manifest. Run with:  pytest -q
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from edd.appconfig import CFG
from edd.lookups.registry_router import RegistryRouter
from edd.screening.criminal_manual import criminal_check
from edd.privacy import pseudonymize as pii
from edd.models import EddDossier, Party, Role, Counterparty, MemberAssessment
from edd.output import audit


def test_client_type_classification():
    assert CFG.classify_client_type("Licensed Cannabis Retailer") == "cannabis"
    assert CFG.classify_client_type("Cannabis Micro-Processor") == "cannabis"
    assert CFG.classify_client_type("Money Services Business") == "other"
    assert CFG.classify_client_type("") == "other"


def test_province_registry_routing():
    # ON must not be swallowed by the YAML boolean footgun
    on = CFG.province_registry("ON")
    assert on and on["key"] == "on_agco"
    assert CFG.province_registry("BC")["key"] == "bc_lcrb"
    rb, ro = RegistryRouter("BC"), RegistryRouter("ON")
    assert rb.provincial.registry_key == "bc_lcrb"
    assert ro.provincial.registry_key == "on_agco"
    assert "health_canada" in rb.sizes and "bc_lcrb" in rb.sizes


def test_criminal_all_provinces():
    c = criminal_check("Jane Doe", "BC")
    assert c["status"] in ("pending_manual", "feed_configured")
    # all 13 provinces/territories, not just BC
    assert len(c["provinces"]) == 13
    assert "ON" in c["provinces"] and "BC" in c["provinces"]


def test_pseudonymize_round_trip():
    d = EddDossier(
        case_number="999", entity_name="Cedar Grove Cannabis Ltd.",
        parties=[Party(name="Alex Carter", role=Role.owner),
                 Party(name="Cedar Grove Cannabis Ltd.", role=Role.entity)],
        counterparties=[Counterparty(name="Terra Labs Inc.")])
    m = pii.build_mapping(d)
    pd = pii.pseudonymize(d, m)
    # no real name remains in the serialized payload sent to the model
    payload = pii.scrub_json(pd.model_dump_json(), m)
    for real in ("Alex Carter", "Cedar Grove Cannabis Ltd.", "Terra Labs Inc."):
        assert real not in payload
    # tokens restore back to the real names in the assessment
    a = MemberAssessment(recommendation="N/A",
                         narrative="the Entity is run by Party A; pays Counterparty 1.",
                         rationale=["Party A owns 75%"])
    ar = pii.restore(a, m)
    assert "Alex Carter" in ar.narrative
    assert "Cedar Grove Cannabis Ltd." in ar.narrative
    assert "Terra Labs Inc." in ar.narrative
    assert "Alex Carter" in ar.rationale[0]


def test_audit_manifest_written(tmp_path):
    asmt = MemberAssessment(recommendation="N/A", rationale=["ok"], rfi=["confirm licence"])
    rec = audit.build_record(
        case="123", entity="Acme Cannabis Ltd.", client_type="cannabis", province="BC",
        parties=[Party(name="A B", role=Role.owner)], findings=[], licence_results=[],
        flags=[], assessment=asmt,
        stats={"search_string": "<q>", "screen_s": 1, "reduce_s": 1, "elapsed_s": 2,
               "transactions": 10, "accounts": 1},
        registry_sizes={"health_canada": 5, "bc_lcrb": 3}, pseudonymized=True,
        criminal=criminal_check("A B", "BC"), rules_applied=["large_etransfer"],
        ingest_meta=None, warnings=[])
    p = audit.write_audit(str(tmp_path), rec)
    assert p and os.path.exists(p)
    body = open(p, encoding="utf-8").read()
    assert "audit trail" in body.lower()
    assert "Where the LLM was used" in body
    assert os.path.exists(p.replace(".md", ".json"))


if __name__ == "__main__":
    import tempfile
    for fn in [test_client_type_classification, test_province_registry_routing,
               test_criminal_all_provinces, test_pseudonymize_round_trip]:
        fn(); print("PASS", fn.__name__)
    test_audit_manifest_written(__import__("pathlib").Path(tempfile.mkdtemp()))
    print("PASS test_audit_manifest_written")
    print("ALL NEW-FEATURE TESTS PASSED")
