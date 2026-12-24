"""Intake-followup regression tests.

#1 licence_asserted must NOT be spoofed by a bare case/account number (was failing OPEN).
#2 a sanctions name-match must outrank a generic EDD-RFI in the headline recommendation.
#4 pseudonymize() must scrub typology detail/counterparties before the LLM.
"""
import os
import sys
from decimal import Decimal

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from edd.intake import word_parser
from edd.agents import decision_gate
from edd.privacy import pseudonymize as pii
from edd.models import (EddDossier, NameFinding, MatchDecision, Recommendation,
                        TypologyIndicator, Counterparty, MemberAssessment)


# --- #1 licence_asserted: bare numbers must not spoof an assertion -----------------------------
def _doc(tmp_path, lines):
    from docx import Document
    d = Document()
    for ln in lines:
        d.add_paragraph(ln)
    p = str(tmp_path / "kyc.docx")
    d.save(p)
    return p


def test_licence_asserted_true_on_checked_box(tmp_path):
    p = _doc(tmp_path, ["Please Check Applicable License(s)",
                        "[x] Retail Operator License (ON) or Provincial Cannabis Retail License (BC)"])
    assert word_parser.licence_asserted(p) is True


def test_licence_asserted_false_on_bare_number_near_keyword(tmp_path):
    # the audit's failure case: a licence keyword + a bare case/account number, NO checked box
    p = _doc(tmp_path, ["Cannabis Processing, Account 1000001", "Review Period 6/4/2025 - 8/6/2026"])
    assert word_parser.licence_asserted(p) is False


def test_licence_asserted_false_on_unchecked_boxes(tmp_path):
    p = _doc(tmp_path, ["Please Check Applicable License(s)",
                        "[ ] Micro-processing / Standard processing (Health Canada)"])
    assert word_parser.licence_asserted(p) is False


def test_licence_asserted_false_on_parse_failure():
    assert word_parser.licence_asserted("does-not-exist.docx") is False   # fail-closed default


# --- #2 sanctions outranks a generic RFI -------------------------------------------------------
def test_sanctions_hit_outranks_incomplete_ledger_rfi():
    hit = NameFinding(name="Listed Person", decision=MatchDecision.no_true_match, summary="x",
                      sanctions_hit=True, sanctions_score=95,
                      sanctions_screened=True, pep_screened=True, search_ran=True)
    # an incomplete ledger (RFI-tier) AND a sanctions match (needs_review-tier) both fire
    d = EddDossier(case_number="1", entity_name="E", name_findings=[hit],
                   recon_status="reconciled", cp_coverage=1.0, missing_amount_frac=0.40)
    rec, reasons = decision_gate.floor(d)
    assert rec == Recommendation.needs_review, f"sanctions must set the headline, got {rec}"
    # and the incomplete-ledger reason is still recorded (not lost)
    assert any("no recoverable amount" in r for r in reasons)


def test_severity_order_needs_review_above_rfi():
    S = decision_gate._SEVERITY
    assert S[Recommendation.rfi] < S[Recommendation.needs_review] < S[Recommendation.str_] < S[Recommendation.de_market]


# --- #4 pseudonymize scrubs typologies ---------------------------------------------------------
def test_restore_does_not_corrupt_the_word_counterparty():
    # the live-run bug: token 'Party E' matched the 'party E' INSIDE 'counterparty E' and corrupted
    # it to 'counterMartin James McCarthy'. Word boundaries must keep the word intact.
    mapping = {"Martin James McCarthy": "Party E"}
    a = MemberAssessment(recommendation=Recommendation.rfi,
                         rfi=["Reconcile the counterparty E ledger"],
                         rationale=["Party E is a signing officer"])
    out = pii.restore(a, mapping)
    assert "counterparty E" in out.rfi[0] and "counterMartin" not in out.rfi[0]
    assert out.rationale[0] == "Martin James McCarthy is a signing officer"   # standalone token restores


def test_pseudonymize_scrubs_typology_names():
    d = EddDossier(
        case_number="1", entity_name="Acme Cannabis Ltd.",
        counterparties=[Counterparty(name="Valens Agritech")],
        typologies=[TypologyIndicator(code="B3", title="Related-party", status="review",
                                      counterparties=["Rosa Chow", "Valens Agritech"],
                                      detail="Rosa Chow received $13,873.90; Valens Agritech 3x",
                                      volume=Decimal("41000"))])
    mapping = pii.build_mapping(d)
    scrubbed = pii.pseudonymize(d, mapping)
    ti = scrubbed.typologies[0]
    # no real name survives in the typology sent to the model
    assert "Rosa Chow" not in ti.detail and "Valens Agritech" not in ti.detail
    assert all("Rosa Chow" != c and "Valens Agritech" != c for c in ti.counterparties)
    # the full serialized payload (what the LLM sees) carries no real counterparty name
    payload = pii.scrub_json(scrubbed.model_dump_json(), mapping)
    assert "Rosa Chow" not in payload and "Valens Agritech" not in payload
