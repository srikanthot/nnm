"""Pydantic schemas — the typed contract between every stage.

Agent outputs use these as `response_format` so results are machine-parseable
(all fields required; that's a structured-output constraint on Azure).
"""
from __future__ import annotations
from decimal import Decimal
from enum import Enum
from typing import Literal
from pydantic import BaseModel, Field


class FigureVerification(BaseModel):
    """Whether a reported figure (an account's totals / the inflow total) was INDEPENDENTLY proven,
    and by what math — the trust signal the signer sees. Conservative by default: unproven until a
    check passes, never a silent clear.

    `method` is the check that PROVED it (meaningful only when verified): 'balance' = tied to the
    printed running balance; 'printed_total' = tied to a statement-level printed total; 'subtotal' =
    tied to per-day/per-type printed subtotals. When not verified, `method`='none' and `fail_class`
    carries WHY for the deterministic gate (no prose parsing):
      - 'balance_broke' : a running balance was present but rows did not tie (possible extraction/sign
                          error) -> floor to EDD-RFI.
      - 'cumulative'    : the amount column looks like a running/cumulative total, not per-row amounts,
                          and no printed total confirms the reconstruction -> withhold the total, floor.
      - 'no_anchor'     : the SOURCE has no running balance and no printed total to tie against -> a
                          source-completeness gap, NON-blocking (reported, analysis still delivered).
    `reason` is analyst-language (no pipeline internals); `checks` is audit-only."""
    verified: bool = False
    method: Literal["balance", "printed_total", "subtotal", "none"] = "none"
    reason: str = ""
    fail_class: Literal["", "balance_broke", "cumulative", "no_anchor"] = ""
    checks: list[str] = Field(default_factory=list)


class Role(str, Enum):
    owner = "owner"
    officer = "officer"
    director = "director"
    signing_officer = "signing_officer"
    entity = "entity"
    other = "other"


class Party(BaseModel):
    name: str
    title: str = ""
    ownership: str = ""          # e.g. "50%" or "N/A"
    role: Role = Role.other


class Counterparty(BaseModel):
    name: str
    kind: str = "unknown"        # cannabis_supplier | vendor | customer | institution
    txn_count: int = 0
    total_credit: Decimal = Decimal("0")   # exact money — never float (research: float accumulates error)
    total_debit: Decimal = Decimal("0")
    total_other: Decimal = Decimal("0")    # money whose direction couldn't be determined (never dropped)


class MatchDecision(str, Enum):
    true_match = "true_match"
    no_true_match = "no_true_match"
    possible = "possible"        # ambiguous -> route to human


class Recommendation(str, Enum):
    """The member-level verdict. A closed set (not free text) so the model's structured output is
    constrained and the value is reproducible — the deterministic decision gate enforces the floor."""
    n_a = "N/A"                        # relationship continues as normal
    rfi = "EDD-RFI"                    # request information / enhanced review before clearing
    str_ = "STR"                       # suspicious transaction report
    de_market = "de-market"            # exit the relationship
    needs_review = "NEEDS HUMAN REVIEW"  # the automated assessment could not complete

    def __str__(self) -> str:          # so f"{rec}" prints "N/A", not "Recommendation.n_a"
        return self.value


class NameFinding(BaseModel):
    """The per-name screening result (the 'map' output)."""
    name: str
    decision: MatchDecision
    secondary_identifiers_used: list[str] = Field(default_factory=list)
    summary: str                 # the finding — full text, not truncated for layout
    sources: list[str] = Field(default_factory=list)       # URLs the agent relied on
    sanctions_hit: bool = False
    sanctions_score: int = 0          # top fuzzy match score (0-100); gate reserves auto-STR for near-exact
    sanctions_screened: bool = True   # False => the sanctions list wasn't loaded (fail-closed, NOT clear)
    pep_screened: bool = True         # False => the PEP list wasn't loaded (fail-closed, NOT clear)
    criminal_check: str = "pending_manual"   # a manual, human step
    # set deterministically by the map step (NOT the agent) so the report always shows
    # exactly what was searched, even when nothing adverse was found:
    searched_urls: list[str] = Field(default_factory=list)
    hits_checked: int = 0
    search_ran: bool = True       # False => the adverse-media search failed (fail closed)
    query: str = ""               # the exact query used, for the audit trail
    pep_hit: bool = False
    pep_matches: list[str] = Field(default_factory=list)


class LicenceResult(BaseModel):
    counterparty: str
    registry: str                # health_canada | bc_lcrb | none
    status: str                  # active | expired | revoked | not_found | not_applicable
    licence_id: str = ""
    matched_name: str = ""       # the clean registry name that matched (for display/dedupe)


class TxnFlag(BaseModel):
    rule_id: str
    description: str
    account: str = ""
    amount: Decimal = Decimal("0")   # exact money — never float
    date: str = ""
    counterparty: str = ""       # who the flagged transaction was with (sender/receiver)
    memo: str = ""               # short cleaned description — shown when no counterparty was parsed


class TypologyIndicator(BaseModel):
    """A B1–B9 AML typology signal over the transactions. REVIEW CONTEXT, never an auto-verdict:
    it surfaces a candidate for the analyst/agent and does NOT raise the deterministic
    recommendation floor — only screening findings do (decision_gate). The explain-away gate sets
    `status`: 'explained' = fits the member's business profile AND screening is clean (do not
    escalate — this is the Acme-Cannabis over-escalation guard); 'review' = surface to a human."""
    code: str                      # B1 .. B9
    title: str
    fintrac_category: str = ""
    status: str = "review"         # "explained" | "review"
    explain_reason: str = ""
    account: str = ""
    count: int = 0                 # transactions this indicator fired on
    volume: Decimal = Decimal("0") # exact money — never float
    counterparties: list[str] = Field(default_factory=list)
    detail: str = ""


class BeneficialOwner(BaseModel):
    """A declared owner / controller (the KYC 'Direct Related Parties' set). REVIEW CONTEXT:
    structures who ultimately owns/controls the entity + their screening result + whether they also
    transact with the entity. Does NOT raise the decision floor — a BO with a screening hit already
    floors via that party's NameFinding (screening gate)."""
    name: str
    role: str = ""
    ownership: str = ""            # as stated on the KYC ("50%", "N/A", "")
    screening: str = ""           # clear | sanctions | pep | adverse(true) | screening-incomplete | not-screened
    is_counterparty: bool = False  # the owner also appears in the transactions (ties to B3 related-party)
    flags: list[str] = Field(default_factory=list)


class SourceOfFunds(BaseModel):
    """Inflow composition for THIS review period + a business-type consistency check. REVIEW
    CONTEXT only — deterministic, the LLM computes nothing; it never raises the decision floor."""
    business_type: str = ""
    inflow_total: Decimal = Decimal("0")        # exact money — never float
    channels: list[str] = Field(default_factory=list)   # display: "Cash deposits — 62% ($120,000, 48 txns)"
    top_inbound: list[str] = Field(default_factory=list) # display: "Counterparty 1 — $90,000 (merchant/POS)"
    status: str = "review"        # consistent | review
    reasons: list[str] = Field(default_factory=list)


class AccountActivity(BaseModel):
    account: str
    # EXTERNAL member money only — the inflow/outflow an analyst treats as source/use of funds.
    credit_categories: dict[str, Decimal] = Field(default_factory=dict)   # exact money — never float
    debit_categories: dict[str, Decimal] = Field(default_factory=dict)
    # retained but NOT member inflow/outflow: own-account transfers, system postings, returns,
    # unresolved-direction. Shown on their own line so §6 totals can't be inflated by them.
    other_categories: dict[str, Decimal] = Field(default_factory=dict)
    # how these figures were PROVEN (running balance / printed total / not independently verified) —
    # the trust signal the signer sees next to the account's totals. None => not yet assessed.
    verification: FigureVerification | None = None


class MemberAssessment(BaseModel):
    """The member-level 'reduce' output -> fills the EDD package."""
    case_number: str = ""        # set by the orchestrator after the agent runs
    recommendation: Recommendation   # closed set; the deterministic gate enforces the floor
    rationale: list[str] = Field(default_factory=list)
    rfi: list[str] = Field(default_factory=list)
    narrative: str = ""
    # set by the decision gate: the recommendation is the deterministic FLOOR, not the model's verdict
    floor_reasons: list[str] = Field(default_factory=list)
    model_suggested_higher: bool = False   # the model wanted a closer look -> its RFIs are follow-ups


class CounterpartyResolution(BaseModel):
    """What a counterparty IS — the semantic understanding layer. The model supplies the judgment
    (role + whether it fits the stated business); deterministic code uses it to mark ordinary business
    flows 'explained' at the gate, and NEVER to clear the recommendation. Fail-closed: an unknown or
    low-confidence counterparty is treated as external/unexplained."""
    name: str = ""
    role: str = "unknown"            # customer|supplier|pos_settlement|wholesaler|payroll|tax_authority|
                                     # utility|waste_services|landlord|financial_institution|
                                     # related_entity|self_account|unknown
    relationship: str = "external"   # self | related | external
    expected_for_business: bool = False
    confidence: float = 0.0
    rationale: str = ""


class EddDossier(BaseModel):
    """Everything the member-level chain reasons over."""
    case_number: str
    entity_name: str
    parties: list[Party] = Field(default_factory=list)
    counterparties: list[Counterparty] = Field(default_factory=list)
    name_findings: list[NameFinding] = Field(default_factory=list)
    licence_results: list[LicenceResult] = Field(default_factory=list)
    account_activity: list[AccountActivity] = Field(default_factory=list)
    txn_flags: list[TxnFlag] = Field(default_factory=list)
    # Part B — transaction-typology screening (context for the chain, not verdict drivers):
    typologies: list[TypologyIndicator] = Field(default_factory=list)
    # SoF / SoW / BO — EDD review context (deterministic; never raise the decision floor):
    beneficial_ownership: list[BeneficialOwner] = Field(default_factory=list)
    source_of_funds: SourceOfFunds | None = None
    source_of_wealth_note: str = ""   # declared capitalization from the KYC, or an RFI when absent
    # fail-closed inputs for the decision gate (set by the orchestrator):
    recon_status: str = ""         # reconciled | unverified | not_checkable | mixed | ""
    recon_note: str = ""
    # file-level figure verification (how the totals were proven, or the precise gap). Drives the
    # cumulative-column floor; the per-account detail lives on each AccountActivity.verification.
    verification: FigureVerification | None = None
    cp_coverage: float = 1.0       # fraction of transactions with a counterparty extracted (B3/B8/B9 ride on this)
    # ledger completeness: a materially incomplete ledger can license neither a clear nor a filing
    # (Acme-Cannabis CHQ0 export gap — 35.7% of rows had no amount; gate floors to EDD-RFI).
    missing_amount_frac: float = 0.0   # fraction of transactions with NO recoverable amount
    # intake completeness: a mandatory transaction sheet that captured 0 rows = a whole account's
    # activity is MISSING. The analysis is on an incomplete ledger → floor to human, never present a
    # reduced account set as a complete clear. uncaptured_sheets names the missing tab(s).
    intake_complete: bool = True
    uncaptured_sheets: list[str] = Field(default_factory=list)
    # licence-verification fail-closed inputs (cannabis only): a cannabis entity whose own registry
    # check found nothing AND whose KYC asserts no licence cannot sit at N/A (Delta-Harbour).
    client_type: str = ""              # cannabis | other | ""
    entity_licence_status: str = ""    # the entity's OWN registry result: active | not_found | ""
    kyc_licence_asserted: bool = True  # False => KYC carries no licence assertion (default safe: True)
