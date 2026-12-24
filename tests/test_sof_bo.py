"""Source of Funds / Source of Wealth / Beneficial Ownership — deterministic review context.

Mirrors the existing deterministic test style (no live model). The load-bearing test is
`test_sof_bo_do_not_raise_the_decision_floor`: SoF/BO are context, NOT verdict drivers — the floor
stays screening + data-quality only (the §6 hard constraint).
"""
import os
import sys
from decimal import Decimal

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from edd.analysis import sof_bo
from edd.intake.excel_cleaner import CleanTxn
from edd.agents import decision_gate
from edd.models import (Party, Role, NameFinding, MatchDecision, EddDossier, SourceOfFunds,
                        BeneficialOwner, Recommendation)


def _txn(ty, direction, amt, cp="", desc="", date="2025-06-01", sheet="A"):
    return CleanTxn(sheet=sheet, seq=0, date=date, type=ty, direction=direction,
                    amount=Decimal(str(amt)), balance=None, counterparty=cp, cp_role="", desc=desc)


# --- SoF: inflow composition + channels --------------------------------------------------------
def test_sof_channels_and_total():
    txns = [_txn("fd", "C", 10000, desc="cash deposit"),
            _txn("emtc", "C", 500, cp="Customer One"),
            _txn("emtc", "C", 500, cp="Customer Two"),
            _txn("paci", "C", 4000, cp="MerchantPay"),
            _txn("mtsd", "D", 9999, cp="Supplier")]      # a debit — must NOT count as inflow
    roll = {"MerchantPay": {"n": 1, "credit": Decimal("4000"), "debit": Decimal("0"), "kind_hint": "institution"}}
    sof = sof_bo.source_of_funds(txns, roll, [], "E", "Retail Cannabis Store", "cannabis")
    assert sof.inflow_total == Decimal("15000")          # 10000 + 500 + 500 + 4000 (debit excluded)
    joined = " ".join(sof.channels)
    assert "Cash deposits" in joined and "Incoming e-transfers" in joined and "Merchant / POS" in joined
    assert sof.status == "consistent"                    # nothing atypical for a retailer


def test_sof_inbound_wire_for_retailer_is_review():
    txns = [_txn("emtc", "C", 1000, cp="Cust"),
            _txn("mtsc", "C", 50000, cp="Offshore Co")]   # a big inbound wire — atypical for a retailer
    roll = {"Offshore Co": {"n": 1, "credit": Decimal("50000"), "debit": Decimal("0"), "kind_hint": "vendor"}}
    sof = sof_bo.source_of_funds(txns, roll, [], "E", "Retail Cannabis Store", "cannabis")
    assert sof.status == "review"
    assert any("wire" in r.lower() for r in sof.reasons)


def test_sof_round_sum_injection_is_review():
    txns = [_txn("emtc", "C", 1000, cp="Cust"),
            _txn("misc", "C", 60000, cp="Owner Co", desc="transfer")]  # non-sales whole-$10k injection
    roll = {"Owner Co": {"n": 1, "credit": Decimal("60000"), "debit": Decimal("0"), "kind_hint": "vendor"}}
    sof = sof_bo.source_of_funds(txns, roll, [], "E", "Retail Cannabis Store", "cannabis")
    assert sof.status == "review"
    assert any("round-sum" in r for r in sof.reasons)


def test_sof_merchant_processor_concentration_is_NOT_flagged():
    # the over-flagging guard: a POS processor providing most of a retailer's inflow is normal,
    # and concentration is B8's job (gated) — SoF must not double-flag it.
    txns = [_txn("paci", "C", 90000, cp="MerchantPay"), _txn("emtc", "C", 1000, cp="Cust")]
    roll = {"MerchantPay": {"n": 1, "credit": Decimal("90000"), "debit": Decimal("0"), "kind_hint": "institution"}}
    sof = sof_bo.source_of_funds(txns, roll, [], "E", "Retail Cannabis Store", "cannabis")
    assert sof.status == "consistent"


# --- BO: structure + opacity flags -------------------------------------------------------------
def _owner(name, ownership="", role="owner"):
    return Party(name=name, title="", ownership=ownership, role=Role(role))


def test_bo_structures_owners_and_screening():
    parties = [_owner("Jane Owner", "50%"), _owner("Bob Owner", "50%"),
               Party(name="Entity Ltd", role=Role.entity)]
    findings = [NameFinding(name="Jane Owner", decision=MatchDecision.no_true_match, summary="clean",
                            sanctions_screened=True, pep_screened=True, search_ran=True)]
    owners, rfi = sof_bo.beneficial_ownership(parties, findings, {}, [], "Entity Ltd")
    assert {o.name for o in owners} == {"Jane Owner", "Bob Owner"}   # entity excluded
    assert next(o for o in owners if o.name == "Jane Owner").screening == "clear"
    assert next(o for o in owners if o.name == "Bob Owner").screening == "not-screened"
    assert rfi == []                                     # 50 + 50 = 100% -> no opacity flag


def test_bo_no_owners_declared_is_rfi():
    owners, rfi = sof_bo.beneficial_ownership([Party(name="E", role=Role.entity)], [], {}, [], "E")
    assert owners == []
    assert rfi and "No beneficial owners" in rfi[0]


def test_bo_ownership_not_100_percent_is_rfi():
    parties = [_owner("A", "40%"), _owner("B", "30%")]   # sums to 70%
    _owners, rfi = sof_bo.beneficial_ownership(parties, [], {}, [], "E")
    assert rfi and "70%" in rfi[0]


def test_bo_owner_who_transacts_is_flagged():
    parties = [_owner("Jane Owner", "100%")]
    roll = {"Jane Owner": {"n": 5, "credit": Decimal("0"), "debit": Decimal("90000"), "kind_hint": "related_party"}}
    owners, _rfi = sof_bo.beneficial_ownership(parties, [], roll, [], "E")
    assert owners[0].is_counterparty is True
    assert any("transacts" in f for f in owners[0].flags)


# --- SoW: surface or RFI, never computed -------------------------------------------------------
def test_sow_surfaced_from_kyc():
    note, rfi = sof_bo.source_of_wealth_note({"Source of Wealth": "Business income + founder equity"})
    assert "Business income" in note and rfi == []


def test_sow_absent_is_rfi():
    note, rfi = sof_bo.source_of_wealth_note({"Customer Name": "Acme Cannabis"})
    assert note == "" and rfi and "Source of Wealth is not documented" in rfi[0]


# --- THE HARD CONSTRAINT: SoF/BO never raise the decision floor ---------------------------------
def test_sof_bo_do_not_raise_the_decision_floor():
    clean = NameFinding(name="E", decision=MatchDecision.no_true_match, summary="clean",
                        sanctions_screened=True, pep_screened=True, search_ran=True)
    d = EddDossier(
        case_number="1", entity_name="E", name_findings=[clean],
        recon_status="reconciled", cp_coverage=1.0, missing_amount_frac=0.0,
        # a SoF flagged 'review' AND a beneficial owner carrying flags:
        source_of_funds=SourceOfFunds(status="review", reasons=["big unknown inflow"],
                                      inflow_total=Decimal("100000")),
        beneficial_ownership=[BeneficialOwner(name="X", screening="clear", flags=["also transacts"])],
    )
    rec, _reasons = decision_gate.floor(d)
    assert rec == Recommendation.n_a   # SoF 'review' + BO flags must NOT raise the floor
