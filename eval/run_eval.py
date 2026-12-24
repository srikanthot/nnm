"""Phase-4 evaluation harness — the control that checks the control.

Two layers, separated by what they need:

  DETERMINISTIC (runs now, no model):
    - transaction analysis matches the golden case (flag set, counts) — proves the deterministic
      spine is stable across releases
    - the wrong-person / wrong-company guardrail holds (name_match rejects plausible non-matches)

  MODEL + LABELS (runs only when a model deployment is configured AND the case carries the
  analyst's real disposition):
    - recommendation STABILITY — the same member run N times yields the SAME recommendation
      (the gate makes the verdict reproducible even though prose varies)
    - DISPOSITION AGREEMENT — the pipeline's recommendation vs the human reviewer's actual call
    - GROUNDEDNESS (stub) — every rationale line tied to a finding (needs an LLM judge)

Usage:
    PYTHONPATH=src python eval/run_eval.py            # deterministic layer (+ model layer if configured)
    PYTHONPATH=src python eval/run_eval.py --full     # force the full pipeline per case (needs a model)

Add cases as eval/golden/*.json (see sample.example.json for the schema). Exit code is
non-zero if any deterministic check fails, so this can gate CI.
"""
from __future__ import annotations
import glob
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "src"))

from edd.intake.ingest import ingest_file
from edd.intake.excel_cleaner import counterparty_rollup
from edd.analysis.transactions import analyze
from edd.lookups.name_match import best_match

# Adversarial name pairs the matcher must REJECT (query, registry-row). The wrong-person guardrail.
_WRONG_PERSON = [
    ("Green Leaf Holdings", "Green Leaf Wellness Society"),
    ("Pacific Coast Cannabis", "Prairie Cannabis Collective"),
    ("Acme Bakery Ltd", "Cedar Grove Cannabis Co"),
]
# Pairs it must ACCEPT (genuine matches must survive the guardrail).
_SAME_PERSON = [
    ("Terra Labs Inc", "Terra Labs Inc."),
    ("Delta Harbour Cannabis Ltd.", "Delta Harbour Cannabis Limited"),
]


def _model_available() -> bool:
    try:
        from edd.config import settings
        return bool(settings.auth_mode())
    except Exception:
        return False


def _abs(p: str) -> str:
    return p if os.path.isabs(p) else os.path.join(ROOT, p)


def check_deterministic(case: dict) -> list[str]:
    """Return a list of failure strings ([] == pass) for the no-model checks."""
    fails = []
    exp = case.get("deterministic", {})
    txn_path = _abs(case["transactions"])
    if not os.path.exists(txn_path):
        return [f"transactions file not found: {txn_path}"]
    res = ingest_file(txn_path)
    ta = analyze(res.txns)
    roll = counterparty_rollup(res.txns)

    if "min_transactions" in exp and len(res.txns) < exp["min_transactions"]:
        fails.append(f"transactions {len(res.txns)} < expected min {exp['min_transactions']}")
    if "flags_by_rule" in exp:
        from collections import Counter
        got = dict(Counter(f.rule_id for f in ta["flags"]))
        for rule, n in exp["flags_by_rule"].items():
            if got.get(rule, 0) != n:
                fails.append(f"flag '{rule}' = {got.get(rule, 0)}, expected {n} (got {got})")
    if "min_distinct_counterparties" in exp and len(roll) < exp["min_distinct_counterparties"]:
        fails.append(f"counterparties {len(roll)} < expected min {exp['min_distinct_counterparties']}")
    return fails


def check_guardrail() -> list[str]:
    fails = []
    for q, row in _WRONG_PERSON:
        hit, score = best_match(q, [(row,)], lambda r: r[0], 85)
        if hit is not None:
            fails.append(f"wrong-person: '{q}' wrongly matched '{row}' (score {score})")
    for q, row in _SAME_PERSON:
        hit, _ = best_match(q, [(row,)], lambda r: r[0], 85)
        if hit is None:
            fails.append(f"same-person: '{q}' failed to match '{row}' (guardrail too strict)")
    return fails


def check_with_model(case: dict, full: bool) -> tuple[list[str], list[str]]:
    """(failures, notes). Only runs when a model is configured; otherwise everything is a note."""
    notes, fails = [], []
    wm = case.get("with_model", {})
    if not _model_available():
        notes.append("model not configured — stability + disposition-agreement + groundedness SKIPPED")
        return fails, notes
    from edd.orchestrator import run_sync
    import tempfile
    runs = max(2, wm.get("stability_runs", 2))      # need >=2 to detect instability at all
    recs = []
    for _ in range(runs):
        out = tempfile.mkdtemp()
        r = run_sync(_abs(case["kyc"]), _abs(case["transactions"]), out)
        recs.append(str(r.get("recommendation", "?")))
    if len(set(recs)) > 1:
        fails.append(f"recommendation NOT stable across {runs} runs: {recs}")
    else:
        notes.append(f"recommendation stable across {runs} run(s): {recs[0] if recs else '?'}")
    allowed = wm.get("allowed_recommendations")      # schema sanity: verdict must be a known value
    if allowed:
        for rc in set(recs):
            if rc not in allowed:
                fails.append(f"recommendation '{rc}' not in allowed_recommendations {allowed}")
    disp = wm.get("analyst_disposition")
    if disp:
        if recs and recs[0] != disp:
            fails.append(f"disposition mismatch: pipeline={recs[0]} vs analyst={disp}")
        else:
            notes.append(f"agrees with analyst disposition ({disp})")
    else:
        notes.append("analyst_disposition not set — agreement check skipped (label this case to enable)")
    notes.append("groundedness: NOT IMPLEMENTED (needs an LLM judge over rationale vs findings)")
    return fails, notes


def main() -> int:
    full = "--full" in sys.argv
    total_fail = 0

    # The model-free regression gate runs FIRST and ALWAYS — even with zero golden cases — so
    # deleting the example case can never make CI pass with nothing exercised.
    gfails = check_guardrail()
    print(f"[wrong-person guardrail] {'PASS' if not gfails else 'FAIL'}")
    for f in gfails:
        print(f"    ✗ {f}")
    total_fail += len(gfails)

    cases = sorted(glob.glob(os.path.join(HERE, "golden", "*.json")))
    if not cases:
        print("\nNo golden cases in eval/golden/ (add one — see sample.example.json). "
              "The guardrail above still ran.")
        print(f"\n{'ALL CHECKS PASS' if total_fail == 0 else f'{total_fail} CHECK(S) FAILED'}")
        return 1 if total_fail else 0

    # The model layer spends tokens + is nondeterministic, so plain CI stays deterministic/free:
    # it runs ONLY under --full. Without --full we run the deterministic layer + guardrail only.
    print(f"Model layer: {'ON (--full)' if full else 'OFF — pass --full to exercise'} | "
          f"model configured: {_model_available()} | cases: {len(cases)}")
    for path in cases:
        case = json.load(open(path, encoding="utf-8"))
        print(f"\n[case] {case.get('name', os.path.basename(path))}")
        dfails = check_deterministic(case)
        print(f"  deterministic: {'PASS' if not dfails else 'FAIL'}")
        for f in dfails:
            print(f"    ✗ {f}")
        total_fail += len(dfails)
        if full:
            mfails, notes = check_with_model(case, full)
        else:
            mfails, notes = [], ["model layer skipped — run with --full for stability + "
                                 "disposition-agreement + groundedness (spends tokens)"]
        for n in notes:
            print(f"  · {n}")
        for f in mfails:
            print(f"    ✗ {f}")
        total_fail += len(mfails)

    print(f"\n{'ALL CHECKS PASS' if total_fail == 0 else f'{total_fail} CHECK(S) FAILED'}")
    return 1 if total_fail else 0


if __name__ == "__main__":
    sys.exit(main())
