"""Pseudonymize member PII before the LLM assessment, restore it in the final report.

Why: the deterministic stages never send the raw ledger to the model, but the member-level
assessment reasons over the consolidated dossier, which carries real party and counterparty
names. To keep member PII out of the model, we replace every known
name with a stable token (the entity -> "the Entity", parties -> "Party A/B/…", counterparties
-> "Counterparty 1/2/…") before the chain runs, and map the tokens back in the assessment text
afterwards. The deterministic layer holds the name<->token map; the model only ever sees tokens.

Scope: this covers the identified parties, entity and rolled-up counterparties. Free-text memos
are dropped from the pseudonymized copy (the counterparty token already conveys who), so arbitrary
third-party names in memos never reach the model. Full NER redaction of arbitrary text is the
production add-on (Azure AI Language) when needed. Controlled by features.pseudonymize_before_llm.
"""
from __future__ import annotations
import re

from ..models import EddDossier, MemberAssessment


def build_mapping(dossier: EddDossier) -> dict[str, str]:
    """real name -> token. Entity first, then parties (A, B, …), then counterparties (1, 2, …)."""
    mapping: dict[str, str] = {}
    if dossier.entity_name:
        mapping[dossier.entity_name] = "the Entity"
    letters = _letters()
    for p in dossier.parties:
        if p.role.value == "entity" or not p.name or p.name in mapping:
            continue
        mapping[p.name] = f"Party {next(letters)}"
    i = 0
    for cp in dossier.counterparties:
        if cp.name and cp.name not in mapping:
            i += 1
            mapping[cp.name] = f"Counterparty {i}"
    # typology indicators can name counterparties that didn't make the top-N rollup; map those too
    # so no real name reaches the LLM (or the WORM log) via a typology detail/counterparty. (Audit #4.)
    for ti in getattr(dossier, "typologies", []) or []:
        for name in getattr(ti, "counterparties", []) or []:
            if name and name not in mapping:
                i += 1
                mapping[name] = f"Counterparty {i}"
    return mapping


def _letters():
    """A, B, …, Z, AA, AB, … — enough tokens for any party count."""
    i = 0
    while True:
        s, n = "", i
        while True:
            s = chr(ord("A") + n % 26) + s
            n = n // 26 - 1
            if n < 0:
                break
        yield s
        i += 1


def _scrub(text: str, pairs: list[tuple[str, str]]) -> str:
    """Replace each real name with its token, longest real name first (avoids partial hits)."""
    for real, token in pairs:
        if real:
            text = re.sub(re.escape(real), token, text, flags=re.IGNORECASE)
    return text


def pseudonymize(dossier: EddDossier, mapping: dict[str, str]) -> EddDossier:
    """Return a deep copy of the dossier with every known name replaced by its token and the
    free-text memos dropped — safe to serialize and send to the model."""
    d = dossier.model_copy(deep=True)
    pairs = sorted(mapping.items(), key=lambda kv: -len(kv[0]))   # longest real name first

    d.entity_name = mapping.get(d.entity_name, d.entity_name)
    for p in d.parties:
        p.name = mapping.get(p.name, _scrub(p.name, pairs))
    for cp in d.counterparties:
        cp.name = mapping.get(cp.name, _scrub(cp.name, pairs))
    for f in d.name_findings:
        f.name = mapping.get(f.name, _scrub(f.name, pairs))
        f.summary = _scrub(f.summary, pairs)
        f.secondary_identifiers_used = [_scrub(s, pairs) for s in f.secondary_identifiers_used]
        f.sources = []                      # evidence URLs can carry the real name — drop for the model
        f.searched_urls = []
    for lr in d.licence_results:
        lr.counterparty = mapping.get(lr.counterparty, _scrub(lr.counterparty, pairs))
        lr.matched_name = _scrub(lr.matched_name, pairs)
    for fl in d.txn_flags:
        fl.counterparty = mapping.get(fl.counterparty, _scrub(fl.counterparty, pairs))
        fl.memo = ""                        # drop raw memo text (may hold third-party names)
    # typology indicators carry real counterparty names in their detail/counterparties — scrub them
    # too, so no member/counterparty PII reaches the LLM via a typology. (Audit #4.)
    for ti in d.typologies:
        ti.counterparties = [mapping.get(c, _scrub(c, pairs)) for c in ti.counterparties]
        ti.detail = _scrub(ti.detail, pairs)
        ti.explain_reason = _scrub(ti.explain_reason, pairs)
    # SoF / BO / SoW review context carries party & counterparty names — scrub before the chain.
    for bo in d.beneficial_ownership:
        bo.name = mapping.get(bo.name, _scrub(bo.name, pairs))
        bo.flags = [_scrub(x, pairs) for x in bo.flags]
    if d.source_of_funds is not None:
        d.source_of_funds.top_inbound = [_scrub(x, pairs) for x in d.source_of_funds.top_inbound]
        d.source_of_funds.reasons = [_scrub(x, pairs) for x in d.source_of_funds.reasons]
        d.source_of_funds.channels = [_scrub(x, pairs) for x in d.source_of_funds.channels]
    d.source_of_wealth_note = _scrub(d.source_of_wealth_note, pairs)
    return d


def scrub_json(payload: str, mapping: dict[str, str]) -> str:
    """Final safety pass over the serialized dossier: replace any remaining real name."""
    return _scrub(payload, sorted(mapping.items(), key=lambda kv: -len(kv[0])))


def restore(assessment: MemberAssessment, mapping: dict[str, str]) -> MemberAssessment:
    """Map tokens back to the real names in the assessment the model returned."""
    rev = sorted(((token, real) for real, token in mapping.items()), key=lambda kv: -len(kv[0]))

    def un(text: str) -> str:
        # case-insensitive so a token the model capitalised ("The Entity" at a sentence start)
        # is still restored; lambda replacement so a real name with a backslash/\1 isn't mangled;
        # rev is sorted longest-token-first so "Counterparty 10" restores before "Counterparty 1".
        # \b word boundaries so the token "Party E" does NOT match the "party E" INSIDE the word
        # "counterparty E" (which previously corrupted it to "counterMartin James McCarthy"). All
        # tokens begin and end in word chars ("Party A", "Counterparty 10", "the Entity"), so the
        # boundaries are safe.
        for token, real in rev:
            text = re.sub(r"\b" + re.escape(token) + r"\b", lambda _m, r=real: r,
                          text, flags=re.IGNORECASE)
        return text

    assessment.narrative = un(assessment.narrative or "")
    assessment.rationale = [un(x) for x in assessment.rationale]
    assessment.rfi = [un(x) for x in assessment.rfi]
    return assessment
