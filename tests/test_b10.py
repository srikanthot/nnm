"""B10 — round-trip / circular flow (out then near-equal back, same counterparty). Deterministic.

Mirrors the existing typology test style (no live model). Confirms:
- a near-equal out-and-back loop with the same party fires B10 (status review);
- different amounts, or beyond the window, do NOT fire;
- the member's own-account shuffling (resolves to 'self') does NOT fire — that's not a round-trip;
- B10 is review context only — it does NOT raise the decision floor (the hard constraint).
"""
import os
import sys
from decimal import Decimal

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import yaml
from edd.analysis import typologies
from edd.intake.excel_cleaner import CleanTxn
from edd.agents import decision_gate
from edd.models import (NameFinding, MatchDecision, EddDossier, TypologyIndicator, Recommendation)

_RULES = yaml.safe_load(
    open(os.path.join(os.path.dirname(__file__), "..", "rules", "transaction_rules.yaml"), encoding="utf-8"))


def _txn(ty, direction, amt, cp="", desc="", date="2025-06-01", sheet="CHQ", seq=0):
    return CleanTxn(sheet=sheet, seq=seq, date=date, type=ty, direction=direction,
                    amount=Decimal(str(amt)), balance=None, counterparty=cp, cp_role="", desc=desc)


def _b10(res):
    return next((i for i in res["indicators"] if i.code == "B10"), None)


def test_b10_fires_on_near_equal_out_and_back():
    # $30,000 out to Green Valley, $29,000 back from Green Valley 7 days later — a near-closed loop
    txns = [_txn("emtd", "D", 30000, cp="Green Valley Holdings", date="2025-06-01", seq=1),
            _txn("emtc", "C", 29000, cp="Green Valley Holdings", date="2025-06-08", seq=2)]
    ind = _b10(typologies.screen(txns, parties=[], findings=[], rules=_RULES, entity_name="Acme Cannabis"))
    assert ind is not None
    assert ind.status == "review"
    assert ind.count == 1
    assert any("green valley" in c.lower() for c in ind.counterparties)


def test_b10_ignores_different_amounts():
    # out $30,000, back only $5,000 — not a loop (return not within 15%)
    txns = [_txn("emtd", "D", 30000, cp="Some Vendor", date="2025-06-01", seq=1),
            _txn("emtc", "C", 5000, cp="Some Vendor", date="2025-06-05", seq=2)]
    assert _b10(typologies.screen(txns, parties=[], findings=[], rules=_RULES, entity_name="Acme Cannabis")) is None


def test_b10_ignores_outside_window():
    # near-equal but ~65 days apart (> 30-day window)
    txns = [_txn("emtd", "D", 20000, cp="Far Co", date="2025-06-01", seq=1),
            _txn("emtc", "C", 20000, cp="Far Co", date="2025-08-05", seq=2)]
    assert _b10(typologies.screen(txns, parties=[], findings=[], rules=_RULES, entity_name="Acme Cannabis")) is None


def test_b10_excludes_own_account_shuffle():
    # moving money between the member's OWN accounts (counterparty resolves to 'self') is not a loop
    txns = [_txn("to", "D", 40000, cp="Acme Cannabis Ltd", date="2025-06-01", seq=1),
            _txn("ti", "C", 40000, cp="Acme Cannabis Ltd", date="2025-06-03", seq=2)]
    res = typologies.screen(txns, parties=[], findings=[], rules=_RULES, entity_name="Acme Cannabis Ltd")
    assert _b10(res) is None


def test_b10_does_not_raise_decision_floor():
    # a B10 round-trip is review context; with clean screening + good data quality the floor stays N/A
    clean = NameFinding(name="E", decision=MatchDecision.no_true_match, summary="clean",
                        sanctions_screened=True, pep_screened=True, search_ran=True)
    ind = TypologyIndicator(code="B10", title="Round-trip (out and back with the same party)",
                            fintrac_category="Circular fund flow / round-tripping",
                            count=1, volume=Decimal("59000"), counterparties=["Green Valley Holdings"],
                            detail="1 out-and-back loop")
    ind.status = "review"
    d = EddDossier(case_number="1", entity_name="E", name_findings=[clean],
                   recon_status="reconciled", cp_coverage=1.0, missing_amount_frac=0.0,
                   typologies=[ind])
    rec, _reasons = decision_gate.floor(d)
    assert rec == Recommendation.n_a   # a round-trip typology must NOT raise the floor
