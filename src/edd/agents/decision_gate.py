"""Deterministic decision gate — the safety layer between the findings and the recommendation.

The LLM writes the narrative and rationale; it does NOT own the verdict. Hard facts set a FLOOR
the model cannot talk below, and any LLM recommendation that falls under that floor is overridden
to it (never lowered). This is what makes the recommendation reproducible and closes the
"N/A over a real sanctions hit" / "cleared against an empty list" risks. (Audit finding #4.)

Floor rules (deterministic):
  - a sanctions name-match (any score)               -> at least human review (freeze + sanctions-
    team confirmation); auto-STR only if the `sanctions_auto_str` feature is on AND score>=near-exact
  - a confirmed adverse-media (true) match           -> at least EDD-RFI
  - a PEP match                                       -> at least EDD-RFI
  - sanctions/PEP or adverse-media screening did NOT  -> at least EDD-RFI (cannot clear on a
    complete for a name                                  screen that didn't run)
No hard finding -> floor is N/A (the model may recommend N/A).

POLICY NOTE (requires AML-policy sign-off): whether the tool should ever pre-recommend an STR from a
name match at all, and the near-exact bar if so, are AML-policy calls — a name score is not
identity, and a sanctions hit's legal path (freeze + OSFI/GAC) differs from a FINTRAC STR. Default
here is the safe direction: no auto-STR; freeze + mandatory human/sanctions-team confirmation.
"""
from __future__ import annotations

from ..appconfig import CFG
from ..models import EddDossier, MemberAssessment, MatchDecision, Recommendation

# A name score is NOT identity. By DEFAULT a sanctions name-match never auto-files a regulatory
# STR — it floors to human review (freeze + sanctions-team confirmation), because (a) an exact
# namesake scores 100, (b) a true listed-person match is an asset-freeze + OSFI/GAC report, a
# different artifact than a FINTRAC STR, and (c) a single global bar misjudges short/common names.
# If the AML policy owner requires the tool to pre-recommend STR, set feature `sanctions_auto_str`
# true: then a near-exact match (>= _SANCTIONS_AUTO_STR) floors to STR, framed as pending identity
# confirmation. The score always sets PRIORITY in the reason text regardless.
_SANCTIONS_AUTO_STR = 97

# Below this counterparty-extraction coverage, the related-party / concentration / screening-tie-in
# typologies (B3/B8/B9) cannot be trusted — too many transactions have no counterparty — so the
# review "can't assess" those and must not clear on them. (Validation finding: Evergreen-Fields
# extracted 0 counterparties; a clean pass there would be a false negative.)
_COVERAGE_FLOOR = 0.70

# Above this fraction of transactions missing a recoverable amount, the ledger is materially
# incomplete and the dollar picture is unreliable — it can license NEITHER a clear NOR a filing.
# (Acme-Cannabis: 35.7% of rows had no amount from the CHQ0 export gap — the chain must not clear to
# N/A on it; floor to EDD-RFI and obtain the intact export first.)
# CALIBRATION CANDIDATE — surfaced for sign-off, not silently tuned.
_INCOMPLETE_LEDGER_FLOOR = 0.20

# severity order; the gate only ever RAISES the recommendation to the floor.
# needs_review (a sanctions name-match → freeze + sanctions-team confirmation, OR a failed
# assessment) ranks ABOVE a generic EDD-RFI: a sanctions hit must not be order-dependently masked
# by an info-request-tier rule (incomplete ledger / coverage / PEP) that happened to fire first.
# (Audit finding #2.) de-market stays the top.
_SEVERITY = {
    Recommendation.n_a: 0,
    Recommendation.rfi: 1,
    Recommendation.needs_review: 2,
    Recommendation.str_: 3,
    Recommendation.de_market: 4,
}


def floor(dossier: EddDossier) -> tuple[Recommendation, list[str]]:
    """The minimum recommendation the findings justify, with the reasons that set it."""
    fl = Recommendation.n_a
    reasons: list[str] = []

    def raise_to(level: Recommendation, why: str) -> None:
        nonlocal fl
        if _SEVERITY[level] >= _SEVERITY[fl]:
            if _SEVERITY[level] > _SEVERITY[fl]:
                fl = level
            reasons.append(why)

    # No findings at all -> there is nothing to clear ON. This fires on a whole-map screening
    # outage (model/auth/screener-init error) AND on a total intake failure (Word extraction
    # produced no entity and no parties, so there was never anything to screen). An EDD always
    # has at least the entity/parties to screen, so an empty findings list is never a clean N/A;
    # floor to human review. (Without this, an empty dossier fails OPEN to N/A.)
    if not dossier.name_findings:
        raise_to(Recommendation.rfi,
                 "no screening findings present — screening did not run or intake failed; cannot clear")

    # Fail-closed on a reconcile that was ATTEMPTED and BROKE. 'unverified'/'mixed' mean a running
    # balance EXISTED but the transactions did not tie to it — a genuine data-quality concern
    # (Beacon-Cannabis) → route to human. BUT 'not_checkable' means the source carries NO running-balance
    # column to tie against (e.g. ATM-deposit cash tabs): that is a FORMAT limitation, not missing
    # data — the transactions are all present and their integrity is proven by the OTHER gates
    # (row-conservation = 0 lost, verbatim = 0 fabricated, coverage, completeness; the adaptive path
    # marks a conservation/verbatim failure as 'unverified', not 'not_checkable'). So 'not_checkable'
    # must NOT force a human round-trip; it is reported as a note and the recommendation follows the
    # actual AML findings. (The tool does the analysis; it does not hand the analyst make-work.)
    # Fail-closed on an INCOMPLETE intake. A mandatory transaction sheet captured 0 rows → a whole
    # account's activity is missing from the analysis. We cannot clear (or file) on a ledger we know
    # is incomplete — obtain the intact export of the named tab(s) and re-run. This is the zero-loss
    # guarantee made to bite the recommendation, not just a warning.
    if not getattr(dossier, "intake_complete", True):
        missing = ", ".join(getattr(dossier, "uncaptured_sheets", []) or []) or "one or more tabs"
        raise_to(Recommendation.rfi,
                 f"intake incomplete — transaction sheet(s) not captured ({missing}); a whole account's "
                 f"activity is missing, obtain the intact export and re-run before clearing")

    if getattr(dossier, "recon_status", "") in ("unverified", "mixed"):
        raise_to(Recommendation.rfi,
                 "transaction reconciliation incomplete — the totals could not be fully tied to the "
                 "account's running balance; routed for human verification before sign-off")

    # Fail-closed on a CUMULATIVE-COLUMN withhold. The amount column looked like a running/cumulative
    # total, not per-row amounts, and no printed total confirmed the reconstruction — so the account
    # total was withheld rather than published as an N-fold overcount. Cannot clear on a withheld
    # total; obtain a per-row statement. (A 'no_anchor' verification — no balance or printed total to
    # tie against — is a SOURCE limitation, NOT a floor: it is reported precisely and the analysis is
    # still delivered, same posture as 'not_checkable'.)
    _ver = getattr(dossier, "verification", None)
    if _ver is not None and getattr(_ver, "fail_class", "") == "cumulative":
        raise_to(Recommendation.rfi,
                 "a transaction amount column appears to be a running/cumulative total, not per-row "
                 "amounts, and no printed total confirmed it — the account total is withheld; obtain a "
                 "per-row statement and re-run before clearing")

    # Fail-closed on a BROKEN figure tie. The extracted totals were checked against the statement's
    # own evidence and did NOT agree: either a running balance was present but the rows did not tie,
    # or a printed statement total/subtotal contradicted the extracted sum (a possible extraction or
    # sign error). This is the figure-verification analogue of the recon 'unverified' floor and
    # catches the no-running-balance source whose printed total disagrees — recon_status is
    # 'not_checkable' there, so only this check floors it. ('no_anchor' — no balance and no printed
    # total to tie against — stays a non-blocking SOURCE gap, reported precisely, analysis delivered.)
    if _ver is not None and getattr(_ver, "fail_class", "") == "balance_broke":
        raise_to(Recommendation.rfi,
                 "the extracted account totals do not tie to the statement's own evidence (running "
                 "balance or printed total) — a possible extraction or sign error; confirm the figures "
                 "before sign-off")

    # Fail-closed on thin counterparty extraction. B3/B8/B9 ride on counterparties; below the floor
    # they are "can't assess", so the review cannot clear on them.
    cov = getattr(dossier, "cp_coverage", 1.0)
    if cov < _COVERAGE_FLOOR:
        raise_to(Recommendation.rfi,
                 f"counterparty extraction coverage {cov:.0%} below {_COVERAGE_FLOOR:.0%} — "
                 f"related-party / concentration / screening tie-in cannot be assessed; human review")

    # Fail-closed on a materially incomplete ledger. If too many rows have no recoverable amount the
    # dollar totals (and therefore every typology volume and the activity narrative) are unreliable —
    # route to human for the intact export; do NOT clear to N/A and do NOT file an STR on it.
    missing = getattr(dossier, "missing_amount_frac", 0.0)
    if missing >= _INCOMPLETE_LEDGER_FLOOR:
        raise_to(Recommendation.rfi,
                 f"{missing:.0%} of transactions have no recoverable amount (incomplete export) — the "
                 f"dollar picture is unreliable; cannot clear or file on it, obtain the intact ledger")

    # Fail-closed on an unverified cannabis licence. A cannabis entity whose OWN registry check found
    # nothing AND whose KYC asserts no licence cannot sit at N/A ("relationship continues as normal")
    # while the report simultaneously requests the licence (Delta-Harbour internal contradiction).
    # A registry miss is a verification gap, so this is EDD-RFI ("confirm the licence"), never STR/
    # de-market on its own — only a CONFIRMED unlicensed operation is a de-market driver.
    if (getattr(dossier, "client_type", "") == "cannabis"
            and getattr(dossier, "entity_licence_status", "") == "not_found"
            and not getattr(dossier, "kyc_licence_asserted", True)):
        raise_to(Recommendation.rfi,
                 "cannabis entity licence not found in any registry and not asserted in the KYC — "
                 "confirm the BC LCRB / Health Canada licence before clearing")

    for nf in dossier.name_findings:
        if not nf.sanctions_screened or not nf.pep_screened:
            raise_to(Recommendation.rfi, f"{nf.name}: sanctions/PEP screening did not complete — cannot clear")
        if not nf.search_ran:
            raise_to(Recommendation.rfi, f"{nf.name}: adverse-media search did not complete")
        if nf.sanctions_hit:
            score = getattr(nf, "sanctions_score", 0)
            if CFG.feature("sanctions_auto_str") and score >= _SANCTIONS_AUTO_STR:
                raise_to(Recommendation.str_,
                         f"{nf.name}: near-exact sanctions name match (score {score}) — recommend STR, "
                         f"PENDING analyst identity confirmation (name match only)")
            else:
                raise_to(Recommendation.needs_review,
                         f"{nf.name}: SANCTIONS NAME MATCH (score {score}) — identity NOT confirmed "
                         f"(name match only). Freeze consideration + mandatory sanctions-team "
                         f"confirmation before any filing; a sanctions obligation (asset freeze + "
                         f"OSFI/GAC report) is not the same artifact as a FINTRAC STR.")
        if nf.pep_hit:
            raise_to(Recommendation.rfi, f"{nf.name}: PEP match — enhanced review")
        if nf.decision == MatchDecision.true_match:
            raise_to(Recommendation.rfi, f"{nf.name}: confirmed adverse-media match")
    return fl, reasons


def apply(dossier: EddDossier, assessment: MemberAssessment) -> MemberAssessment:
    """Set the recommendation to the DETERMINISTIC FLOOR — reproducibly.

    The recommendation enum is owned by the floor (screening findings + data quality), NOT by the
    model. Two reasons, both load-bearing:
      1. ARCHITECTURE: "typology indicators are review CONTEXT, not verdicts; the floor is set by
         screening findings only." Letting the model escalate on soft B1–B9 flags violated that.
      2. REPRODUCIBILITY: the model is not bit-reproducible, so a model-authored enum made the SAME
         case flip N/A <-> EDD-RFI across identical reruns — unacceptable for an audit control.
    The model's judgment is NOT discarded: its narrative and its suggested follow-ups are retained
    (the orchestrator renders model follow-ups as advisory when the floor is N/A, or as action items
    when the floor already escalates). The model can thus still direct the human's attention; it just
    cannot make the audited recommendation non-reproducible.
    """
    fl, reasons = floor(dossier)
    try:
        model_rec = Recommendation(assessment.recommendation)
    except Exception:
        model_rec = Recommendation.needs_review
    assessment.recommendation = fl          # deterministic — same input, same recommendation, always
    assessment.floor_reasons = list(reasons)
    assessment.model_suggested_higher = _SEVERITY.get(model_rec, 0) > _SEVERITY[fl]
    if _SEVERITY.get(model_rec, 0) < _SEVERITY[fl]:
        note = (f"[Decision gate] Recommendation set to {fl.value} by the deterministic floor "
                f"(hard findings: " + "; ".join(reasons) + "); the model's draft was lower.")
        assessment.rationale = [note] + list(assessment.rationale)
    elif assessment.model_suggested_higher:
        note = (f"[Decision gate] Recommendation is {fl.value} — set deterministically from screening "
                f"+ data quality. The model additionally flagged transaction-review items (below) for a "
                f"closer look; these are follow-ups for the analyst, not an escalation of the verdict.")
        assessment.rationale = [note] + list(assessment.rationale)
    return assessment
