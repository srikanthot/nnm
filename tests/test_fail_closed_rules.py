"""Fail-closed screening + decision-gate regression tests.

Each test pins a fail-open the audit found, so it can't silently come back. Run: pytest -q
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from edd.lookups import name_match
from edd.screening.sanctions import SanctionsScreener, _norm
from edd.screening.pep import PepScreener
from edd.analysis.transactions import load_rules
from edd.models import EddDossier, NameFinding, MatchDecision, MemberAssessment, Recommendation
from edd.agents import decision_gate
from edd.output.package_builder import _status_fill
from edd.intake.excel_cleaner import _amount_col


# #3 — subset token match must not clear a short name against a longer different business
def test_subset_registry_false_positive():
    row = [("Green Leaf Wellness Society", "BC", "active")]
    hit, _ = name_match.best_match("Green Leaf Holdings", row, lambda r: r[0], 85)
    assert hit is None                              # must NOT match
    ok, _ = name_match.best_match("Terra Labs Inc", [("Terra Labs Inc.", "BC", "active")],
                                  lambda r: r[0], 85)
    assert ok is not None                           # genuine match still works


# #1 — sanctions/PEP fail CLOSED when a list is empty/missing (never read as clear)
def test_sanctions_pep_fail_closed(tmp_path):
    assert SanctionsScreener(reference_dir=str(tmp_path)).ready is False
    assert PepScreener(reference_dir=str(tmp_path)).ready is False
    assert _norm("José") == _norm("Jose")           # accent-insensitive


# #2 — the client's real cash code (fd) and official cheques (oc) are flagged
def test_cash_codes_in_rules():
    rules = load_rules()
    by_id = {r["id"]: r for r in rules["flags"]}
    assert "fd" in by_id["large_cash_month"]["types"]
    assert "fd" in by_id["over_magic_number"]["types"]
    assert "oc" in by_id["over_magic_number"]["types"]
    assert "oc" in by_id["cheque_issued"]["types"]


# #4 — the deterministic gate raises an N/A over a hard finding
def test_decision_gate_floor():
    # DEFAULT policy: a sanctions name-match never auto-files STR — even an exact (100) score
    # floors to human review (freeze + sanctions-team confirmation), because name != identity.
    hit = EddDossier(case_number="1", entity_name="E", name_findings=[
        NameFinding(name="A", decision=MatchDecision.no_true_match, summary="x",
                    sanctions_hit=True, sanctions_score=100)])
    a = decision_gate.apply(hit, MemberAssessment(recommendation="N/A"))
    assert a.recommendation == Recommendation.needs_review and a.recommendation != Recommendation.str_
    # opt-in: with the auto-STR flag on, a near-exact match pre-recommends STR
    from edd.appconfig import CFG
    CFG._d["features"]["sanctions_auto_str"] = True
    try:
        optin = decision_gate.apply(
            EddDossier(case_number="1b", entity_name="E", name_findings=[
                NameFinding(name="A2", decision=MatchDecision.no_true_match, summary="x",
                            sanctions_hit=True, sanctions_score=100)]),
            MemberAssessment(recommendation="N/A"))
        assert optin.recommendation == Recommendation.str_
    finally:
        CFG._d["features"]["sanctions_auto_str"] = False
    # an unloaded screen can't clear
    un = EddDossier(case_number="2", entity_name="E", name_findings=[
        NameFinding(name="B", decision=MatchDecision.no_true_match, summary="x", sanctions_screened=False)])
    a2 = decision_gate.apply(un, MemberAssessment(recommendation="N/A"))
    assert a2.recommendation == Recommendation.rfi
    # clean stays N/A
    clean = EddDossier(case_number="3", entity_name="E", name_findings=[
        NameFinding(name="C", decision=MatchDecision.no_true_match, summary="clean")])
    a3 = decision_gate.apply(clean, MemberAssessment(recommendation="N/A"))
    assert a3.recommendation == Recommendation.n_a
    # whole-map screening outage: parties/entity present but NO findings -> cannot clear to N/A
    outage = EddDossier(case_number="4", entity_name="E", name_findings=[])
    a4 = decision_gate.apply(outage, MemberAssessment(recommendation="N/A"))
    assert a4.recommendation == Recommendation.rfi
    # total intake failure: no entity, no parties, no findings -> still cannot clear to N/A
    empty = EddDossier(case_number="5", entity_name="", name_findings=[])
    a5 = decision_gate.apply(empty, MemberAssessment(recommendation="N/A"))
    assert a5.recommendation == Recommendation.rfi


# _amount_col must pick the real money column, never a "Value Date" date column
def test_amount_col_ignores_value_date():
    assert _amount_col(["Value Date", "Amount", "Type"]) == 1        # real amount wins
    assert _amount_col(["Posting Date", "Transaction Value"]) == 1   # 'value' ok when not a date
    assert _amount_col(["Value Date", "Payee"]) is None              # no money col -> None, not the date


# status-fill substring bug — 'inactive' must not read as active/green
def test_status_fill_not_substring():
    from edd.output.package_builder import GREEN, RED
    assert _status_fill("active") == GREEN
    assert _status_fill("inactive") == RED
    assert _status_fill("not_found") == RED


if __name__ == "__main__":
    import tempfile, pathlib
    test_subset_registry_false_positive()
    test_sanctions_pep_fail_closed(pathlib.Path(tempfile.mkdtemp()))
    test_cash_codes_in_rules()
    test_decision_gate_floor()
    test_status_fill_not_substring()
    print("ALL AUDIT-FIX TESTS PASS")
