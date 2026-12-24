"""Per-name screening — the MAP step (one cheap pass per name, in parallel).

For each party this assembles a NameFinding from three independent checks:
  * adverse media   -> the reusable `screening.adverse_media` module (search + relevance judge)
  * sanctions / PEP -> deterministic watchlist lookups
  * criminal        -> a human step, left pending

The adverse-media logic is application-agnostic and lives in `screening.adverse_media`; this file is
the EDD adapter that maps a Party to that module's Entity, runs the deterministic watchlist checks,
and composes the EDD NameFinding (including the fail-closed rules a watchlist/search failure forces).
"""
from __future__ import annotations
import asyncio

from ..config import foundry_chat_client, sampling_options
from ..models import NameFinding, Party, Role, MatchDecision
from ..screening import adverse_media
from ..screening.sanctions import SanctionsScreener
from ..screening.pep import PepScreener
from ..output import worm

_PER_NAME_TIMEOUT = 180   # seconds — a hung call on one name must not stall the whole map

# map the module's application-agnostic decision vocabulary onto the EDD enum
_DECISION = {
    adverse_media.MatchDecision.match: MatchDecision.true_match,
    adverse_media.MatchDecision.no_match: MatchDecision.no_true_match,
    adverse_media.MatchDecision.possible: MatchDecision.possible,
}


async def screen_one(party: Party, identifiers: dict, search, chat_client,
                     sanctions: SanctionsScreener, pep: PepScreener,
                     out_dir: str | None = None, case: str = "") -> tuple[NameFinding, list[dict]]:
    # 1) adverse media via the reusable module (search + relevance judge). WORM-log the judge call
    #    through an injected observer callback so the module stays application-agnostic.
    entity = adverse_media.Entity(
        name=party.name,
        entity_type=("company" if party.role == Role.entity else "person"),
        identifiers=identifiers or {})
    logger = (lambda **kw: worm.log_call(out_dir, case, **kw)) if out_dir else None
    am = await adverse_media.screen(entity, chat_client=chat_client, search=search, logger=logger,
                                    sampling=sampling_options())

    finding = NameFinding(
        name=party.name, decision=_DECISION[am.decision], summary=am.summary,
        sources=am.sources, secondary_identifiers_used=am.identifiers_used,
        searched_urls=[r["url"] for r in am.results if r.get("url")][:10],
        hits_checked=am.hits_checked, search_ran=am.search_ran, query=am.query)

    # 2) deterministic watchlist checks (NOT adverse media — kept in the EDD layer)
    sanc = sanctions.check(party.name)
    pep_hits = pep.check(party.name)
    finding.sanctions_hit = bool(sanc)
    finding.sanctions_score = int(sanc[0]["score"]) if sanc else 0   # top score (sorted desc)
    finding.pep_hit = bool(pep_hits)
    finding.pep_matches = [h["matched_name"] for h in pep_hits][:5]
    finding.criminal_check = "Pending — manual criminal/court-record check"   # human step

    # 3) fail closed: an unloaded watchlist is NOT a clean result
    finding.sanctions_screened = sanctions.ready
    finding.pep_screened = pep.ready
    if not sanctions.ready or not pep.ready:
        miss = [n for n, ok in (("sanctions", sanctions.ready), ("PEP", pep.ready)) if not ok]
        finding.decision = MatchDecision.possible
        finding.summary = (f"{'/'.join(miss).upper()} LIST DID NOT LOAD — screening could not "
                           f"complete for this name; re-run after loading the lists before clearing. "
                           + (finding.summary or "")).strip()
    return finding, am.results


async def screen_all(parties: list[Party], identifiers: dict | None = None,
                     out_dir: str | None = None, case: str = ""):
    """Fan out: screen every party concurrently (the map). Caps concurrency to be polite.
    Returns (findings, name_results) where name_results[name] = the search hits shown in the
    report's 'what the search returned' table. When out_dir is given, each judge call is WORM-logged."""
    identifiers = identifiers or {}
    chat_client = foundry_chat_client()
    search = adverse_media.get_search()
    sanctions = SanctionsScreener()
    pep = PepScreener()
    sem = asyncio.Semaphore(5)

    async def _run(p: Party):
        async with sem:
            return await asyncio.wait_for(
                screen_one(p, identifiers, search, chat_client, sanctions, pep, out_dir, case),
                timeout=_PER_NAME_TIMEOUT)

    # return_exceptions=True: one name erroring or timing out must NOT sink the whole map.
    # The failed name fails CLOSED to a human-review finding; the rest still screen.
    raw = await asyncio.gather(*[_run(p) for p in parties], return_exceptions=True)
    findings: list[NameFinding] = []
    name_results: dict[str, list] = {}
    for p, res in zip(parties, raw):
        if isinstance(res, BaseException):
            why = "timed out" if isinstance(res, asyncio.TimeoutError) else f"errored ({type(res).__name__})"
            findings.append(NameFinding(
                name=p.name, decision=MatchDecision.possible, query=adverse_media.build_query(p.name),
                summary=f"SCREENING {why.upper()} for this name — re-run required before clearing.",
                sanctions_screened=False, pep_screened=False, search_ran=False,
                criminal_check="Pending — manual criminal/court-record check"))
            name_results[p.name] = []
        else:
            f, r = res
            findings.append(f)
            name_results[f.name] = r
    return findings, name_results
