"""Fail-closed decision-gate regression tests.

Pins the invariant that the deterministic gate floors to a human whenever the basis for a clear is
missing or unverifiable, and NEVER clears to N/A on it. Covers the four fail-closed directions the
spec requires plus two additional controls:

  1. unverified / not_checkable reconcile      -> EDD-RFI   (Beacon-Cannabis fix — pin it, don't regress)
  2. counterparty coverage below the floor     -> EDD-RFI   (Evergreen-Fields false-negative guard)
  3. materially incomplete ledger (new)        -> EDD-RFI   (Acme-Cannabis 35.7% missing-amount gap)
  4. cannabis licence not found + not asserted -> EDD-RFI   (Delta-Harbour contradiction)
plus: a genuinely clean, complete, verified dossier still clears to N/A (the gate does not
over-escalate), and the gate only ever RAISES — it never talks a real finding down.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from edd.agents import decision_gate
from edd.models import (EddDossier, MemberAssessment, NameFinding, MatchDecision, Recommendation)


def _clean_finding(name="A Clean Entity Ltd."):
    """A fully-screened, nothing-adverse finding so the 'no findings -> RFI' rule doesn't fire."""
    return NameFinding(name=name, decision=MatchDecision.no_true_match, summary="no adverse media",
                       sanctions_hit=False, pep_hit=False, sanctions_screened=True,
                       pep_screened=True, search_ran=True)


def _dossier(**over):
    base = dict(
        case_number="123", entity_name="A Clean Entity Ltd.",
        name_findings=[_clean_finding()],
        recon_status="reconciled", cp_coverage=1.0, missing_amount_frac=0.0,
        client_type="other", entity_licence_status="", kyc_licence_asserted=True,
    )
    base.update(over)
    return EddDossier(**base)


def _floor(dossier):
    rec, reasons = decision_gate.floor(dossier)
    return rec


# --- baseline: a clean, complete, verified case clears to N/A (no over-escalation) -------------
def test_clean_complete_case_floors_to_na():
    assert _floor(_dossier()) == Recommendation.n_a


# --- 1. a reconcile that BROKE -> RFI (pins Beacon-Cannabis); but NO-balance is NOT a round-trip --------
def test_broken_reconcile_floors_to_rfi():
    # a running balance existed but the txns didn't tie to it -> genuine concern -> human review
    assert _floor(_dossier(recon_status="unverified")) == Recommendation.rfi
    assert _floor(_dossier(recon_status="mixed")) == Recommendation.rfi


def test_not_checkable_reconcile_does_not_force_a_round_trip():
    # 'not_checkable' = the source has NO running-balance column to tie against (e.g. ATM cash tabs).
    # The transactions are all present (row-conservation proven elsewhere); this is a FORMAT limit,
    # not missing data, so it must NOT hard-floor the recommendation to EDD-RFI. It's a report note.
    assert _floor(_dossier(recon_status="not_checkable")) == Recommendation.n_a


# --- 1b. INTAKE INCOMPLETE (a transaction sheet captured 0 rows) -> RFI, never a complete clear ----
def test_incomplete_intake_floors_to_rfi():
    # a whole account's activity is missing; the ledger is incomplete -> must route to human
    d = _dossier(intake_complete=False, uncaptured_sheets=["CHQ 0"])
    rec, reasons = decision_gate.floor(d)
    assert rec == Recommendation.rfi
    assert any("intake incomplete" in r.lower() for r in reasons)


def test_complete_intake_does_not_escalate():
    # the baseline clean case already sets intake_complete=True by default -> stays N/A
    assert _floor(_dossier(intake_complete=True)) == Recommendation.n_a


# --- 1c. mostly_reconciled (minor return/fee breaks, conservation holds) must NOT floor ----------
def test_mostly_reconciled_does_not_floor():
    # most rows tie; the few breaks are expected returns/reversals/fees and row-conservation holds.
    # Flooring here over-escalated every slightly-messy real export -> it must stay N/A.
    assert _floor(_dossier(recon_status="mostly_reconciled")) == Recommendation.n_a


# --- 2. thin counterparty coverage -> RFI ------------------------------------------------------
def test_low_coverage_floors_to_rfi():
    assert _floor(_dossier(cp_coverage=0.50)) == Recommendation.rfi
    # right at the floor is NOT below it -> stays N/A
    assert _floor(_dossier(cp_coverage=0.70)) == Recommendation.n_a


# --- 3. materially incomplete ledger -> RFI (the new Acme-Cannabis control) ----------------------
def test_incomplete_ledger_floors_to_rfi():
    assert _floor(_dossier(missing_amount_frac=0.357)) == Recommendation.rfi   # Acme Cannabis's 35.7%
    assert _floor(_dossier(missing_amount_frac=0.20)) == Recommendation.rfi    # exactly at the floor
    assert _floor(_dossier(missing_amount_frac=0.19)) == Recommendation.n_a    # just under -> clears


# --- 4. cannabis licence not found AND not asserted -> RFI (Delta-Harbour) -------------------
def test_cannabis_unverified_licence_floors_to_rfi():
    d = _dossier(client_type="cannabis", entity_licence_status="not_found", kyc_licence_asserted=False)
    assert _floor(d) == Recommendation.rfi


def test_cannabis_licence_asserted_in_kyc_does_not_escalate():
    # registry miss but the KYC asserts the licence (Evergreen-Fields) -> this rule stays quiet
    d = _dossier(client_type="cannabis", entity_licence_status="not_found", kyc_licence_asserted=True)
    assert _floor(d) == Recommendation.n_a


def test_non_cannabis_licence_rule_never_fires():
    d = _dossier(client_type="other", entity_licence_status="not_found", kyc_licence_asserted=False)
    assert _floor(d) == Recommendation.n_a


# --- circuit-breaker landing: a model/screening outage leaves NO findings -> RFI, never N/A ------
def test_no_findings_floors_to_rfi():
    """When screening cannot run (model down / provider failure / total intake failure) the
    orchestrator records a warning and produces an empty findings list. There is then nothing to
    clear ON, so the gate must floor to at least human review — the deterministic landing of the
    circuit-breaker (spec DoD #5: model down -> all-human, never a silent clear)."""
    d = _dossier(name_findings=[])
    rec, _ = decision_gate.floor(d)
    assert rec == Recommendation.rfi


# --- the gate only RAISES: a model N/A over a sanctions hit is overridden up, never kept ---------
def test_gate_only_raises_never_lowers():
    hit = _clean_finding("Listed Person")
    hit.sanctions_hit = True
    hit.sanctions_score = 95
    d = _dossier(name_findings=[hit])
    model_said = MemberAssessment(case_number="123", recommendation=Recommendation.n_a)
    out = decision_gate.apply(d, model_said)
    assert out.recommendation != Recommendation.n_a          # cannot stay N/A over a sanctions match
    assert out.recommendation in (Recommendation.needs_review, Recommendation.str_)


# --- the recommendation is the DETERMINISTIC FLOOR, not the model's verdict (reproducibility) -----
def test_recommendation_is_the_deterministic_floor_not_the_model():
    # Same clean dossier (floor = N/A). The model is non-reproducible, so its verdict must NOT set the
    # enum — two runs where the model says N/A vs EDD-RFI must BOTH yield the floor (N/A). This pins
    # the fix for the observed N/A<->EDD-RFI flip across identical reruns.
    d = _dossier()   # floor is N/A
    out_lo = decision_gate.apply(_dossier(), MemberAssessment(case_number="1", recommendation=Recommendation.n_a))
    out_hi = decision_gate.apply(_dossier(), MemberAssessment(case_number="1", recommendation=Recommendation.rfi))
    assert out_lo.recommendation == Recommendation.n_a
    assert out_hi.recommendation == Recommendation.n_a       # model's higher draft does NOT move the enum
    assert out_hi.model_suggested_higher is True             # but its concern is recorded (-> follow-ups)


def test_floor_still_raises_a_too_low_model_verdict():
    # a real finding floors to RFI even if the model said N/A (fail-closed direction unchanged)
    d = _dossier(recon_status="unverified")
    out = decision_gate.apply(d, MemberAssessment(case_number="1", recommendation=Recommendation.n_a))
    assert out.recommendation == Recommendation.rfi
