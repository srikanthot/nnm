# Architecture

Ground-truth map of the system: the intended end-to-end flow, what this repository implements, the
stage-by-stage pipeline, the fail-closed invariants, and the reusable adverse-media module.

## End-to-end flow (how it is meant to run in production)

The member's documents stay inside the organisation's systems the whole way through. An analyst drops
the inputs into SharePoint; an automation layer runs the pipeline and writes the result back to the
same place for review.

```
  ┌──────────────┐     places KYC .docx + transactions .xlsx
  │   Analyst    │ ───────────────────────────────────────────────►  ┌────────────────────────┐
  └──────────────┘                                                    │  SharePoint (member     │
         ▲                                                            │  folder / inbox)        │
         │  reviews the draft, adds commentary, signs off            └───────────┬────────────┘
         │                                                                        │ new files detected
         │                                                                        ▼
  ┌──────┴───────────────────┐        writes the EDD package      ┌───────────────────────────────┐
  │  SharePoint (member       │ ◄───────────────────────────────  │  Automation layer             │
  │  folder — output)         │                                   │  (Power Automate / Service    │
  └───────────────────────────┘                                   │   Bus / Blob / Table)         │
                                                                   └───────────────┬───────────────┘
                                 ═══════════════════════════════════════════════════│═══════════════
                                   DEPLOYMENT SHELL (not in this repo)              │ triggers a run
                                 ═══════════════════════════════════════════════════│═══════════════
                                   THIS REPOSITORY — the intelligence pipeline      ▼
                       ┌─────────────────────────────────────────────────────────────────────────┐
                       │ 1 Intake → 2 Screening → 3 Licence → 4 Analysis → 5 Consolidate → 6 Output│
                       │                                                                           │
                       │  outbound calls: the configured Azure AI Foundry model (4 touchpoints),   │
                       │  a one-time reference-list download, optional search API + screenshot      │
                       └─────────────────────────────────────────────────────────────────────────┘
```

**In this repository:** stages 1–6 (the box above). Run locally, it reads the two input files from
`data/source/` and writes the package to `out/`. **Not in this repository:** the SharePoint intake,
the automatic trigger, and the write-back — that is the deployment shell, shown here only for context.

The split is deliberate: the deployment shell is organisation-specific plumbing, while the pipeline is
portable, deterministic, and testable on its own.

## Pipeline stages → files

| # | Stage | Files | Model? |
|---|-------|-------|--------|
| 1 | **Intake** — Word → case / entity / parties / client-type / province; Excel → Decimal-exact cleaned transactions + counterparty rollup | `intake/word_parser.py`, `intake/excel_cleaner.py`, `intake/exploded_reader.py`, `intake/adaptive_reader.py`, `intake/ingest.py`, `intake/kyc_resolver.py`, `validation.py` | no* |
| 2 | **Per-name screening [MAP]** — adverse media (web search + relevance judge) + sanctions + PEP + criminal, one pass per party | `agents/map_screen.py`, `screening/adverse_media.py`, `screening/sanctions.py`, `screening/pep.py`, `screening/criminal_manual.py` | 1 (adverse-media judge) |
| 3 | **Licence & registry lookups** — licensed business types only; entity and counterparties; routed by province + type | `lookups/registry_router.py`, `lookups/provincial_retail.py`, `lookups/health_canada.py`, `lookups/bc_lcrb.py`, `lookups/name_match.py` | no |
| 4 | **Transaction analysis** — categorize → flag against the YAML rules; behavioural typologies | `analysis/transactions.py`, `analysis/typologies.py`, `analysis/economic_roles.py`, `analysis/sof_bo.py`, `rules/transaction_rules.yaml` | no |
| 5 | **Consolidate [REDUCE]** — build dossier → pseudonymize → Reasoner → Critic → Reviewer → decision gate | `agents/member_chain.py`, `privacy/pseudonymize.py`, `agents/decision_gate.py` | 3 (Reasoner/Critic/Reviewer) |
| 6 | **Output** — EDD `.docx` + evidence images + CSV workpapers + REVIEW manifest + AUDIT trail | `output/package_builder.py`, `output/evidence_image.py`, `output/audit.py`, `output/worm.py` | no |

`orchestrator.py` wires all six stages, fail-closed, with live narration. `config.py` holds model auth
and the single chat-client factory. `appconfig.py` loads `config/edd.yaml`. `models.py` is the Pydantic
contract between every stage. Agents return Pydantic models via `response_format`; `Recommendation`
is a closed enum.

(*Intake can optionally use the vision model to read a KYC supplied as a screenshot; the Word/Excel
paths are deterministic.)

**Exactly four model touchpoints** — the adverse-media relevance judge, and Reasoner / Critic /
Reviewer. Everything else is deterministic Python; the AUDIT trail records these four by name. The
pipeline is **model-agnostic** — the model is chosen by `FOUNDRY_MODEL`, never hardcoded.

## Reusable adverse-media module

`screening/adverse_media.py` is application-agnostic: it imports nothing from the rest of the codebase.
Its interface is one entity in → one structured finding out:

```
screen(entity, *, chat_client, search=None, logger=None) -> AdverseMediaFinding
```

The model client, the search provider (`stub` | `serp` | `vital4`), and an optional audit logger are
all injected, so other projects can import and call it unchanged. `agents/map_screen.py` is the EDD
adapter: it maps a `Party` to the module's `Entity`, runs the deterministic watchlist checks
(sanctions / PEP / criminal), and composes the EDD `NameFinding`.

## Fail-closed invariants

The system fails **closed to a human**, never **open to "clear."**

1. **Screening lists must load.** The sanctions/PEP screeners expose `ready` (a minimum-row floor).
   An empty or short list sets `*_screened=False` on the finding, which blocks a clear.
2. **The recommendation has a deterministic floor.** `decision_gate.floor()` derives a floor from hard
   findings (sanctions hit → human review / STR per policy; PEP / confirmed adverse / incomplete screen
   / broken reconcile / cumulative-column withhold → RFI). The model can only be raised to the floor,
   never below it; it runs at temperature 0 with a fixed seed.
3. **No wrong-entity clear.** `name_match` drops a subset token-match to a stricter comparison so a
   short name does not match a longer, more specific one.
4. **Ingest fails closed.** A missing amount column raises rather than silently producing zeros;
   unparsed rows are quarantined, never dropped.
5. **Figure verification.** Reported totals are verified against the statement's running balance or
   printed totals where available; a contradiction or a cumulative-column misread floors the
   recommendation rather than publishing an unverified figure.
6. **Stage isolation.** Every stage is wrapped so one failing stage records a warning and routes to
   human review; it never crash-clears the run.
7. **PII minimization.** `privacy/pseudonymize.py` tokenizes member/party names before the model and
   restores them after. Source data and run outputs are gitignored; keys live only in `.env`.

## Configuration

Transaction thresholds and categories live in `rules/transaction_rules.yaml`; client-type, province →
registry routing, scope, match thresholds, and feature flags live in `config/edd.yaml`. Both are edited
without touching code. Model and auth come from `.env` (see `.env.example`).
