"""Economic-role segregation — member external flows vs own-account transfers / system / returns.

Member credit/debit totals, Source-of-Funds, and B8 concentration must be computed on EXTERNAL flows
only: the member's own inter-account transfers, system/bookkeeping postings and returns/reversals are
retained on their own lines (row-conservation, round-trip context) but never summed into inflow or
counted as a counterparty concentration. All synthetic data.
"""
from __future__ import annotations
import sys
import os
from decimal import Decimal as D

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from edd.intake.excel_cleaner import CleanTxn as CT


def _mk(cp, amt, d="C", ty="da"):
    return CT(sheet="A", seq=0, date="2026-01-01", type=ty, direction=d,
              amount=D(str(amt)), balance=None, counterparty=cp, cp_role="", desc="")


def test_b8_concentration_excludes_internal_transfers():
    """B8 counterparty concentration is measured on EXTERNAL flow only — the member's own
    inter-account transfers (self) are not a concentration risk and must not inflate the denominator
    or appear as a hit."""
    from edd.analysis.typologies import _b8
    txns = [_mk(f"Customer {i}", 1000) for i in range(10)]           # diversified external (10% each)
    txns += [_mk("Inter-account transfer", 2000) for _ in range(5)]  # own-account: 50% of naive credit
    ind, _ = _b8(txns, {"pct_of_flow": 0.30, "min_txns": 3}, [], "Acme Ltd.")
    assert ind is None or all("inter-account" not in c.lower() for c in ind.counterparties), \
        "B8 flagged the member's own inter-account transfers as concentration"


def test_section6_credit_matches_sof_for_name_resolved_self():
    """§6 (categorize) must classify a name-resolved own-account row IDENTICALLY to §6b
    (source_of_funds): both receive party_names/entity_name. A bare own-name counterparty at another
    institution is 'self' -> routed OUT of §6 credit and into other_categories, so §6 total credits ==
    §6b external inflow. Without the context threaded through, that row leaks into §6 credit while §6b
    excludes it (a §6-vs-§6b contradiction)."""
    from edd.analysis.transactions import categorize
    from edd.analysis.economic_roles import classify, member_totals
    ent = "Summit Ridge Cannabis Company Ltd."

    def mk(cp, amt, ty="emtd", d="C"):
        return CT(sheet="A", seq=0, date="2026-01-01", type=ty, direction=d,
                  amount=D(str(amt)), balance=None, counterparty=cp, cp_role="", desc="")

    txns = [mk("Customer One", 1000), mk("Summit Ridge", 5000)]  # 2nd = own account elsewhere
    acts = categorize(txns, {}, [], ent)
    credit = sum((sum(a.credit_categories.values(), D("0")) for a in acts), D("0"))
    other = sum((sum(a.other_categories.values(), D("0")) for a in acts), D("0"))
    ext_in = member_totals(txns, classify(txns, [], ent))["external_in"]
    assert credit == ext_in == D("1000")          # §6 credit agrees with §6b inflow
    assert other == D("5000")                      # the own-account transfer is RETAINED, not dropped
    # without the context (the old bug) the own-name row leaks into §6 credit as external
    credit_bug = sum((sum(a.credit_categories.values(), D("0")) for a in categorize(txns, {})), D("0"))
    assert credit_bug == D("6000")


def test_leg_matching_proves_blank_counterparty_internal_transfer():
    """Blank-counterparty inter-account sweeps are PROVEN own-account when an opposite-direction leg
    of equal amount / near date exists on a SIBLING sheet (a structural upgrade over the ti/to type
    code). An orphan blank transfer with no sibling leg stays flagged as uncaptured."""
    from edd.analysis.economic_roles import classify, transfer_breakdown, leg_proven_indices

    def _leg(sheet, cp, amt, d, ty, date):
        return CT(sheet=sheet, seq=0, date=date, type=ty, direction=d,
                  amount=D(str(amt)), balance=None, counterparty=cp, cp_role="", desc="")

    txns = [
        _leg("CHQ", "", 5000, "D", "to", "2026-03-01"),   # leg A (blank) -> matched by B
        _leg("SAV", "", 5000, "C", "ti", "2026-03-02"),   # leg B (blank) -> matched by A
        _leg("CHQ", "", 9999, "D", "to", "2026-03-05"),   # orphan blank transfer: no sibling leg
        _leg("CHQ", "Customer X", 1000, "C", "da", "2026-03-06"),  # external, untouched
    ]
    roles = classify(txns, [], "Acme Ltd.")
    assert leg_proven_indices(txns, roles) == {0, 1}
    bd = transfer_breakdown(txns, roles)
    assert bd["leg_proven_n"] == 2 and bd["leg_proven_amt"] == D("10000")
    assert bd["uncaptured_n"] == 1 and bd["uncaptured_amt"] == D("9999")
    # a same-sheet 'to'/'ti' pair must NOT match (same account isn't an inter-account sweep)
    same = [_leg("CHQ", "", 7000, "D", "to", "2026-04-01"),
            _leg("CHQ", "", 7000, "C", "ti", "2026-04-01")]
    assert leg_proven_indices(same, classify(same, [], "Acme Ltd.")) == set()
