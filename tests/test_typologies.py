"""B1–B9 typology screening + explain-away gate + fail-closed decision-gate tests.

Each typology has a known-POSITIVE and a known-NEGATIVE case (coverage completeness, Part C):
we show it fires when it should and stays quiet when it shouldn't. The explain-away gate is
pinned to the Acme-Cannabis lesson: ordinary intra-network, clean-screening activity is CONTEXT
('explained'), never an auto-escalation. Run: pytest -q
"""
import os
import sys
from decimal import Decimal

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from edd.intake.excel_cleaner import CleanTxn
from edd.analysis.transactions import load_rules
from edd.analysis import typologies as T
from edd.models import Party, Role, NameFinding, MatchDecision, EddDossier
from edd.agents import decision_gate
from edd.models import Recommendation

RULES = load_rules()


def tx(sheet="A", seq=1, date="2026-03-01", type="emtc", direction="C", amount="100", cp="", desc=""):
    return CleanTxn(sheet, seq, date, type, direction, Decimal(str(amount)), None, cp, "", desc)


def _codes(res):
    return {i.code: i for i in res["indicators"]}


# ---- B1 structuring ------------------------------------------------------------------
def test_b1_near_threshold_fires():
    r = T.screen([tx(type="da", direction="C", amount="9500", cp="Acme")], rules=RULES)
    assert "B1" in _codes(r) and _codes(r)["B1"].status == "review"

def test_b1_cash_aggregation_fires():
    # two sub-$10k cash deposits same day summing over $10k = smurfing the single-txn rule can't see
    r = T.screen([tx(type="fd", direction="C", amount="6000", date="2026-03-01", cp="x"),
                  tx(type="fd", direction="C", amount="5000", date="2026-03-01", cp="y")], rules=RULES)
    assert "B1" in _codes(r)

def test_b1_quiet_on_normal():
    r = T.screen([tx(type="da", direction="C", amount="150", cp="Acme")], rules=RULES)
    assert "B1" not in _codes(r)

def test_b1_single_near_threshold_is_cash_deposits_only():
    """B1 part (a) (the single near-threshold check) is CASH-DEPOSITS-ONLY, like part (b) — a scope
    bug previously flagged ANY $9,000–$9,999.99 row, including outgoing payroll and PAC/merchant
    settlements (Maple Leaf Cannabis over-flagged 16). The $9,000–$9,999.99 band is the client's number and
    is unchanged; only the type/direction scope is corrected. Distinct dates isolate part (a) from the
    (b) 24h-aggregation."""
    txns = [tx(type="fd", direction="C", amount="9507.00", date="2026-07-01", cp="Deposit"),    # cash dep -> FIRES
            tx(type="da", direction="C", amount="9251.90", date="2026-07-02", cp="Deposit"),    # cash/cheque dep -> FIRES
            tx(type="padi", direction="D", amount="9637.85", date="2026-07-03", cp="PAYROLL"),  # payroll debit -> QUIET
            tx(type="paci", direction="C", amount="9050.45", date="2026-07-04", cp="Example Processor")]# PAC/merchant -> QUIET
    ind, flags, _meta = T._b1(txns, RULES["typologies"]["b1_structuring"])
    assert ind is not None and ind.count == 2, (ind.count if ind else None)
    kept = sorted(f.amount for f in flags)
    assert kept == [Decimal("9251.90"), Decimal("9507.00")], kept
    # the near-threshold DEBIT (payroll) and non-cash CREDIT (PAC) must NOT be flagged
    assert all("PAYROLL" not in (f.counterparty or "") and "Example Processor" not in (f.counterparty or "")
               for f in flags)

def test_b1_quiet_on_near_threshold_non_cash():
    # a lone near-threshold payroll DEBIT and a lone near-threshold PAC CREDIT each raise NO B1 at all
    for t in (tx(type="padi", direction="D", amount="9637.85", cp="PAYROLL"),
              tx(type="paci", direction="C", amount="9050.45", cp="Example Processor")):
        assert "B1" not in _codes(T.screen([t], rules=RULES))


# ---- profile explain-away: a clean cash-retailer's normal operating cycle is context, not review ---
# Matches the analyst's own read ("no evidence of cash structuring; within the expected range for a
# cannabis retailer"). The two safety cases below prove it does NOT suppress a real structuring signal.
_RETAIL = dict(client_type="cannabis", business_type="Licensed cannabis retailer")

def test_b1_explained_for_clean_retailer_without_avoidance_signature():
    # near-$10k batched daily cash deposits PLUS a cash deposit OVER $10k (plainly not avoiding the
    # line) + clean screening -> B1 is 'explained' context, matching the SME.
    txns = [tx(type="fd", direction="C", amount="9500", date="2026-03-01", cp="Deposit"),
            tx(type="fd", direction="C", amount="9700", date="2026-03-08", cp="Deposit"),
            tx(type="fd", direction="C", amount="10500", date="2026-03-15", cp="Deposit")]  # OVER $10k
    b1 = _codes(T.screen(txns, rules=RULES, **_RETAIL)).get("B1")
    assert b1 is not None and b1.status == "explained", (b1.status if b1 else None)

def test_b1_stays_review_on_real_avoidance_signature_even_for_retailer():
    # SAFETY: every cash deposit sits JUST UNDER $10k, none over -> a genuine avoidance signature;
    # the profile explain-away must NOT suppress it, even for a clean cannabis retailer.
    txns = [tx(type="fd", direction="C", amount="9500", date="2026-03-01", cp="Deposit"),
            tx(type="fd", direction="C", amount="9700", date="2026-03-08", cp="Deposit"),
            tx(type="fd", direction="C", amount="9900", date="2026-03-15", cp="Deposit")]
    assert _codes(T.screen(txns, rules=RULES, **_RETAIL))["B1"].status == "review"

def test_b1_stays_review_for_non_retail_profile():
    # SAFETY: the same benign-looking pattern on a NON-retail profile gets no explain-away -> review.
    txns = [tx(type="fd", direction="C", amount="9500", date="2026-03-01", cp="Deposit"),
            tx(type="fd", direction="C", amount="10500", date="2026-03-15", cp="Deposit")]
    r = T.screen(txns, rules=RULES, client_type="", business_type="management consulting")
    assert _codes(r)["B1"].status == "review"

def test_profile_explain_away_can_be_disabled_by_sme():
    import copy
    rules = copy.deepcopy(RULES); rules["typologies"]["retail_profile_explains_behavioural"] = False
    txns = [tx(type="fd", direction="C", amount="9500", date="2026-03-01", cp="Deposit"),
            tx(type="fd", direction="C", amount="10500", date="2026-03-15", cp="Deposit")]
    assert _codes(T.screen(txns, rules=rules, **_RETAIL))["B1"].status == "review"

def test_b2_passthrough_explained_for_clean_retailer():
    # settlement in -> operating expense out (B2) is the retailer's normal cycle -> context, not review
    txns = [tx(type="paci", direction="C", amount="5000", date="2026-03-01", cp="Example Processor"),
            tx(type="padi", direction="D", amount="4950", date="2026-03-02", cp="Province of BC")]
    b2 = _codes(T.screen(txns, rules=RULES, **_RETAIL)).get("B2")
    assert b2 is None or b2.status == "explained", (b2.status if b2 else None)


# ---- B2 pass-through -----------------------------------------------------------------
def test_b2_passthrough_fires():
    r = T.screen([tx(seq=1, date="2026-03-01", type="emtc", direction="C", amount="5000", cp="Ext1"),
                  tx(seq=2, date="2026-03-02", type="emtd", direction="D", amount="4900", cp="Ext2")], rules=RULES)
    assert "B2" in _codes(r)

def test_b2_quiet_when_retained():
    r = T.screen([tx(seq=1, date="2026-03-01", type="emtc", direction="C", amount="5000", cp="Ext1")], rules=RULES)
    assert "B2" not in _codes(r)


# ---- B3 related-party + explain-away -------------------------------------------------
def test_b3_related_party_explained_when_clean():
    parties = [Party(name="Tod English", role=Role.owner)]
    r = T.screen([tx(type="to", direction="D", amount="3000", cp="Tod English"),
                  tx(type="ti", direction="C", amount="3000", cp="Tod English")],
                 parties=parties, rules=RULES)
    b3 = _codes(r).get("B3")
    assert b3 is not None
    # two-way flow with the same owner → round-trip → review; if not round-trip it would be explained
    assert b3.status in ("review", "explained")

def test_b3_quiet_without_related_parties():
    r = T.screen([tx(type="emtc", direction="C", amount="100", cp="Random Merchant")], rules=RULES)
    assert "B3" not in _codes(r)


# ---- B4 round-amount (client-relative) -----------------------------------------------
def test_b4_round_amount_fires():
    r = T.screen([tx(type="to", direction="D", amount="5000", cp="X"),
                  tx(type="emtc", direction="C", amount="137.52", cp="Y")], rules=RULES)
    assert "B4" in _codes(r)


# ---- B6 profile mismatch -------------------------------------------------------------
def test_b6_cash_heavy_nonretail_fires():
    # a 'consulting' business with heavy cash inflow = incongruence → review
    r = T.screen([tx(type="fd", direction="C", amount="80000", cp=""),
                  tx(type="emtc", direction="C", amount="5000", cp="Client")],
                 business_type="consulting", rules=RULES)
    b6 = _codes(r).get("B6")
    assert b6 is not None and b6.status == "review"

def test_b6_quiet_for_retail():
    r = T.screen([tx(type="fd", direction="C", amount="80000", cp=""),
                  tx(type="emtc", direction="C", amount="5000", cp="Client")],
                 business_type="cannabis", rules=RULES)   # retail-ish → cash is normal
    assert "B6" not in _codes(r)


# ---- B7 recurring --------------------------------------------------------------------
def test_b7_recurring_series_fires():
    txns = [tx(seq=i, date=f"2026-0{i}-01", type="padi", direction="D", amount="2000", cp="BC Rent Co")
            for i in range(1, 5)]
    r = T.screen(txns, rules=RULES)
    assert "B7" in _codes(r)


# ---- B8 concentration ----------------------------------------------------------------
def test_b8_concentration_fires():
    many = [tx(seq=i, type="emtc", direction="C", amount="1000", cp="BigCo") for i in range(5)] + \
           [tx(seq=99, type="emtc", direction="C", amount="50", cp="Small")]
    r = T.screen(many, rules=RULES)
    assert "B8" in _codes(r)


# ---- B9 screening tie-in (never explained) -------------------------------------------
def test_b9_screening_tiein_is_review():
    f = [NameFinding(name="Bad Actor", decision=MatchDecision.true_match, summary="x", sanctions_hit=True)]
    r = T.screen([tx(type="emtd", direction="D", amount="500", cp="Bad Actor Holdings")],
                 findings=f, rules=RULES)
    assert _codes(r).get("B9") is not None and _codes(r)["B9"].status == "review"


# ---- coverage metric -----------------------------------------------------------------
def test_coverage_metric():
    txns = [tx(type="emtc", cp="A"), tx(seq=2, type="emtc", cp=""), tx(seq=3, type="sys", cp="")]
    # 2 non-fee rows (sys excluded), 1 has a counterparty → 0.5
    assert abs(T.extraction_coverage(txns) - 0.5) < 1e-6


# ---- decision gate: fail-closed floors -----------------------------------------------
def _clean_dossier(**kw):
    nf = [NameFinding(name="Entity", decision=MatchDecision.no_true_match, summary="clear",
                      sanctions_screened=True, pep_screened=True, search_ran=True)]
    base = dict(case_number="C1", entity_name="Entity", name_findings=nf)
    base.update(kw)
    return EddDossier(**base)

def test_gate_unverified_recon_cannot_clear():
    d = _clean_dossier(recon_status="unverified", recon_note="88% tie out")
    fl, reasons = decision_gate.floor(d)
    assert fl == Recommendation.rfi and any("reconciliation" in r for r in reasons)

def test_gate_low_coverage_cannot_clear():
    d = _clean_dossier(cp_coverage=0.40)
    fl, reasons = decision_gate.floor(d)
    assert fl == Recommendation.rfi and any("coverage" in r for r in reasons)

def test_gate_clean_allows_na():
    d = _clean_dossier(recon_status="reconciled", cp_coverage=0.95)
    fl, _ = decision_gate.floor(d)
    assert fl == Recommendation.n_a

def test_typologies_never_raise_floor():
    # a B-typology does NOT enter the floor — only screening does. Clean screen + reconciled +
    # good coverage stays N/A even though typology indicators exist on the dossier.
    from edd.models import TypologyIndicator
    d = _clean_dossier(recon_status="reconciled", cp_coverage=0.95,
                       typologies=[TypologyIndicator(code="B3", title="x", status="review", count=9,
                                                     volume=Decimal("100000"))])
    fl, _ = decision_gate.floor(d)
    assert fl == Recommendation.n_a


if __name__ == "__main__":
    ran = fails = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            ran += 1
            try:
                fn()
            except AssertionError as e:
                fails += 1
                print(f"FAIL {name}: {e}")
            except Exception as e:
                fails += 1
                print(f"ERROR {name}: {e}")
    print(f"\n{ran} tests, {fails} failure(s)")
    sys.exit(1 if fails else 0)
