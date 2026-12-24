# EDD Pipeline — Enhanced Due Diligence (AML)

An **Enhanced Due Diligence** pipeline for AML re-review of higher-risk members (cannabis and other
high-risk business types). It takes a member's KYC document and a transactions export, performs the
screening and analysis an analyst would do, and produces a reviewed, source-linked EDD package for
sign-off.

The screening spine is **deterministic and reproducible**; a chat model is used only for judgment at a
few well-defined touchpoints. The pipeline is **fail-closed** — any failure is recorded and routed to
a human, never silently cleared. It is **model-agnostic**: the chat model is chosen entirely by
configuration (`FOUNDRY_MODEL`); nothing is hardcoded to a specific model.

This repository is the **intelligence layer** — the analysis that turns two input files into an EDD
package. The automation/plumbing that moves files around in production (see the diagram below) is a
separate deployment shell and is **not** in this repository.

## Where it fits — the end-to-end flow

Intended production flow (the member's documents never leave the organisation's systems):

```
  Analyst places the member's files in a SharePoint folder
     (KYC .docx  +  transactions .xlsx)
                     │
                     ▼
  Automation layer  (e.g. Power Automate / Service Bus)   ── deployment shell, NOT in this repo
     detects the new files and triggers a run
                     │
                     ▼
  ┌──────────────────  EDD intelligence pipeline  (THIS repository)  ──────────────────┐
  │  1 Intake        KYC → parties / entity / client-type / province                    │
  │                  Excel → cleaned, reconciled, Decimal-exact transactions            │
  │  2 Screening     per name: adverse media (web search + model judge) + sanctions     │
  │                  + PEP + criminal (criminal is a manual/human step)                 │
  │  3 Licence       registry lookups for licensed business types (federal + province)  │
  │  4 Analysis      categorize → flag transactions against the rules; typologies       │
  │  5 Consolidate   dossier → pseudonymize PII → Reasoner → Critic → Reviewer          │
  │                  → deterministic decision gate sets the recommendation floor        │
  │  6 Output        EDD .docx + CSV workpapers + REVIEW manifest + AUDIT trail         │
  └────────────────────────────────────────────────────────────────────────────────────┘
                     │
                     ▼
  Automation layer writes the EDD package back to the member's SharePoint folder   ── deployment shell
                     │
                     ▼
  Analyst reviews the draft, adds commentary, and signs off (human-in-the-loop by design)
```

**What this repo runs today:** stages 1–6 above, locally. You drop the two input files into
`data/source/` and run one command; the package is written to `out/`. The SharePoint intake, the
automatic trigger, and the write-back are the deployment shell and are not implemented here — the
diagram shows how this pipeline is meant to slot into them.

**Where it runs / what it touches:** the pipeline logic runs locally on the machine you start it on.
Its only outbound calls are: the configured **Azure AI Foundry model** (the four LLM touchpoints),
a **one-time reference-list download** (`fetch_reference.py`), and — only if you enable them — an
adverse-media **search API** and a headless browser for the member's website screenshot. With no model
configured, the deterministic stages still run and the model stages are skipped.

## What it produces (per member)

- an EDD `.docx` package — adverse-media / sanctions / PEP screening, licence & registry checks, the
  account-activity summary, the transaction flags, and the member-level assessment + recommendation
- CSV workpapers — transactions, counterparties, flags
- a **REVIEW** manifest — what was extracted and anything uncertain (nothing is dropped silently)
- an **AUDIT** trail — every action taken and the exact points where the model was used

Only **four LLM touchpoints** are used (the adverse-media relevance judge, and Reasoner / Critic /
Reviewer). Everything else is deterministic Python.

## Reusable module — adverse-media / negative-media screening

The adverse-media search is factored as a **self-contained, application-agnostic module**
([`src/edd/screening/adverse_media.py`](src/edd/screening/adverse_media.py)) with a stable interface:
one entity in → one structured finding out. It imports nothing from the rest of the codebase; the
model client, the search provider, and an audit logger are **injected**, so another project can import
and call it unchanged:

```python
from edd.screening import adverse_media

finding = await adverse_media.screen(
    adverse_media.Entity(name="Example Co", entity_type="company"),
    chat_client=my_chat_client,          # any agent-framework ChatClient
    search=adverse_media.get_search(),   # stub | serp | vital4 (env-selected by default)
    logger=None,                         # optional audit callback (observer only)
)
# finding.decision in {match, no_match, possible}; plus .summary / .sources / .identifiers_used
```

## Setup (once)

```bash
python -m venv .venv
.venv\Scripts\activate                 # Windows   (source .venv/bin/activate on macOS/Linux)
pip install -r requirements.txt
copy .env.example .env                 # then set the model endpoint + key + FOUNDRY_MODEL
python fetch_reference.py              # download screening/registry snapshots into data/reference/
```

Model auth is auto-selected in [`src/edd/config.py`](src/edd/config.py): an **Azure OpenAI API key**
(simplest for local), a public OpenAI key (dev only, gated behind `EDD_ALLOW_PUBLIC_OPENAI=1`), or
**Entra ID / managed identity** via `az login` (the production in-region path). Set `FOUNDRY_MODEL` to
your deployment name — the pipeline does not assume any particular model.

## Run

1. Drop the KYC `.docx` and the transactions `.xlsx` into `data/source/`.
2. ```bash
   set PYTHONPATH=src          # export PYTHONPATH=src on macOS/Linux
   python run_local.py
   ```

Each stage prints what it is doing. Outputs land in `out/`: `EDD-<case>.docx`, `AUDIT-<case>.md`/`.json`,
`REVIEW-<case>.md`, and the CSV workpapers.

## Configuration (no code change)

- [`config/edd.yaml`](config/edd.yaml) — client-type keywords, province → registry map, scope,
  match thresholds, and feature flags (`pseudonymize_before_llm`, `reproduce_kyc`, `write_audit`).
- [`rules/transaction_rules.yaml`](rules/transaction_rules.yaml) — transaction categories and flag
  thresholds.

## Layout

```
run_local.py            entry point (reads data/source/, narrates every step)
fetch_reference.py      downloads the sanctions / PEP / registry snapshots
config/edd.yaml         business config (client-type, provinces, scope, thresholds, features)
rules/                  transaction categories + flag thresholds (YAML)
scripts/                synthetic sample-data generator
eval/                   evaluation harness (see eval/README.md)
tests/                  pytest suite (deterministic; model stages skipped without a model)
data/                   source/ (inbox) · reference/ (lists) · sample/   [all gitignored — PII]
src/edd/
  config.py             model auth + the one chat-client factory
  appconfig.py          loads config/edd.yaml
  models.py             Pydantic contract between stages
  orchestrator.py       wires the stages, fail-closed, with live narration
  intake/               word_parser, excel_cleaner, exploded/adaptive readers, kyc_resolver
  screening/            adverse_media (reusable), sanctions, pep, criminal_manual
  lookups/              name_match, registry_router, health_canada, provincial_retail
  analysis/             transactions (categorize + flag), typologies, sof_bo, economic_roles
  agents/               map_screen, member_chain, decision_gate, explain_away, counterparty_resolver
  privacy/pseudonymize  tokenize member names before the model, restore after
  output/               package_builder, evidence images, audit/worm logging
```

See **[ARCHITECTURE.md](ARCHITECTURE.md)** for the full stage-by-stage design, the fail-closed
invariants, and the reusable-module interface.

## Tests

```bash
set PYTHONPATH=src          # export PYTHONPATH=src on macOS/Linux
pytest -q
```

The suite is deterministic and uses only synthetic data. Model-dependent stages are skipped when no
model is configured — **no real data is required to run the tests.**

## Scope & limitations

- This repo is the analysis pipeline only; the SharePoint intake / automatic trigger / write-back are
  the deployment shell and live elsewhere.
- The criminal/court-record check is a **manual human step** (left as a pending slot; feed-ready).
- Real member data and run outputs are never committed — `data/`, `out/`, and secrets are gitignored.
- It is a human-in-the-loop draft: the output is for an investigator to review and sign off, not an
  automatic decision.
```
