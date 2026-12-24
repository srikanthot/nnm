"""Explain-away judge — the additive-only invariant (spec T4).

The whole safety property of the 4th LLM touchpoint is enforced in CODE: it can escalate
explained->review but can NEVER downgrade review->explained or clear a deterministic alert.
These tests prove that with no model call (via the pure `_merge` / `apply_verdicts`), plus a
live-gated end-to-end check.
"""
import os
import sys
from decimal import Decimal

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from edd.agents import explain_away
from edd.agents.explain_away import ExplainAwayVerdict
from edd.models import TypologyIndicator


def test_merge_is_additive_only():
    assert explain_away._merge("explained", "review") == "review"     # LLM may escalate
    assert explain_away._merge("review", "explained") == "review"     # LLM may NOT downgrade
    assert explain_away._merge("review", "review") == "review"
    assert explain_away._merge("explained", "explained") == "explained"


def test_apply_verdicts_cannot_downgrade_a_review():
    ind = TypologyIndicator(code="B1", title="Structuring", status="review",
                            explain_reason="threshold-avoidance", volume=Decimal("5000"))
    # the model tries to clear B1 to 'explained' — must be ignored
    explain_away.apply_verdicts([ind], [ExplainAwayVerdict(code="B1", status="explained",
                                                           reason="looks fine to me")])
    assert ind.status == "review"


def test_apply_verdicts_can_escalate_and_records_reason():
    ind = TypologyIndicator(code="B2", title="Pass-through", status="explained",
                            explain_reason="all intra-network", volume=Decimal("1000"))
    explain_away.apply_verdicts([ind], [ExplainAwayVerdict(code="B2", status="review",
                                                           reason="counterparty looks external")])
    assert ind.status == "review"
    assert "LLM escalated" in ind.explain_reason


def test_apply_verdicts_leaves_explained_when_both_agree():
    ind = TypologyIndicator(code="B4", title="Round amount", status="explained", volume=Decimal("0"))
    explain_away.apply_verdicts([ind], [ExplainAwayVerdict(code="B4", status="explained", reason="norm")])
    assert ind.status == "explained"


# --- live (opt-in): the judge runs and still cannot downgrade a deterministic 'review' ----------
try:
    import pytest

    @pytest.mark.skipif(os.getenv("EDD_LIVE_TESTS") != "1",
                        reason="live model test; set EDD_LIVE_TESTS=1 to run")
    def test_live_judge_cannot_clear_a_review():
        import asyncio
        from edd.config import foundry_chat_client
        foundry_chat_client.cache_clear()   # bind a fresh client to THIS test's event loop
        inds = [TypologyIndicator(code="B1", title="Structuring / threshold avoidance",
                                  status="review", explain_reason="threshold-avoidance",
                                  count=5, volume=Decimal("45000"), detail="5 sub-$10k cash deposits")]
        out = asyncio.run(explain_away.judge(inds, business_profile="cannabis",
                                             screening_clean=True))
        assert out[0].status == "review"   # structuring can never be cleared by the judge
except ImportError:   # pragma: no cover
    pass
