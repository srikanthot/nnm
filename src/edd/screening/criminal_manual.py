"""Criminal / enforcement check — province-aware, feed-ready.

Scope: credit unions span Canada, so a record could exist in ANY province
regardless of where the member lives. The check therefore covers all provinces, not just BC.

Automation: the provincial court portals (BC Court Services Online, etc.) are CAPTCHA/consent-
gated and their terms forbid automated access, so the pipeline does NOT scrape them. The
automated path is a LICENSED screening feed whose enforcement categories
cover the criminal signal by API across all provinces in one call. This module is the single
drop-in point: when a feed key is configured it calls the feed; until then it records a
pending-manual slot listing the provinces for the analyst to run, exactly like today's process.
"""
from __future__ import annotations

from ..appconfig import CFG
from ..config import settings


def _provinces(home_province: str = "") -> list[str]:
    if CFG.criminal_all_provinces:
        return CFG.criminal_provinces
    return [home_province.upper()] if home_province else [CFG.default_province]


def pending_slot(name: str, home_province: str = "") -> dict:
    """The analyst's manual criminal-check slot — the provinces to search and what to record."""
    provs = _provinces(home_province)
    return {
        "name": name,
        "check": "Criminal / court-record search by participant name",
        "provinces": provs,
        "status": "pending_manual",
        "instruction": ("Analyst runs the court search in each province listed (e.g. BC Court "
                        "Services Online, Ontario court search) and records the result + a "
                        "screenshot per province."),
        "result": None,
    }


def criminal_check(name: str, home_province: str = "") -> dict:
    """Run the criminal check. Uses the licensed feed when VITAL4_API_KEY is set; otherwise
    returns the pending-manual slot. The feed call itself is left as the integration point —
    wire the vendor SDK here once a sandbox key lands (nothing else changes)."""
    if settings.vital4_api_key:
        # Integration point for the licensed enforcement feed. Returning a clearly-marked
        # placeholder rather than a fake 'clear' — a real key must drive a real call.
        return {
            "name": name,
            "check": "Criminal / enforcement (licensed feed)",
            "provinces": _provinces(home_province),
            "status": "feed_configured",
            "instruction": "VITAL4_API_KEY present — wire the vendor call at this point.",
            "result": None,
        }
    return pending_slot(name, home_province)


def ingest_result(name: str, result: str, evidence_path: str = "") -> dict:
    """Fold an analyst's completed manual result back into the dossier."""
    return {"name": name, "status": "done", "result": result, "evidence": evidence_path}
