# eval/ — verification harness (Phase 4)

The "control that checks the control." Run it: `PYTHONPATH=src python eval/run_eval.py`
(exit code is non-zero if a deterministic check fails, so it can gate CI).

## What runs NOW (no model needed)
- **transaction-analysis stability** — each golden case's flag set + counts are pinned, so a
  release that changes the deterministic numbers fails loudly.
- **wrong-person / wrong-company guardrail** — `name_match` must reject plausible non-matches
  (`Green Leaf Holdings` ≠ `Green Leaf Wellness Society`) and keep genuine ones.

## What's WIRED but skips until you have a model + labels
These run only when a model deployment is configured AND a case carries the analyst's real call:
- **recommendation stability** — same member, N runs, same recommendation (the gate makes the
  verdict reproducible even though the narrative prose varies).
- **disposition agreement** — pipeline recommendation vs the human reviewer's actual disposition.
- **groundedness** — stubbed; needs an LLM judge tying each rationale line to a finding.

## Add a case
Drop a JSON in `eval/golden/` (see `sample.example.json`). The `deterministic` block is
checkable today; set `with_model.analyst_disposition` to the reviewer's real call (N/A / EDD-RFI /
STR / de-market) to turn it into a validated case. **~10–15 labelled past members** is the data
that moves this from "well-engineered POC" to "validated control."
