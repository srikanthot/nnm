"""Compare a pipeline run against the human analyst's completed EDD — the TRUST HARNESS.

Lets the owner validate a NEW entity without eyeballing the .docx: it reads the machine-readable
run artifacts (AUDIT-<case>.json + <case>-counterparties.csv) produced by a pipeline run, diffs
them against an analyst-label JSON (the key outputs of the human EDD), and prints ONE table plus a
TRUSTED / UNTRUSTED verdict.

Usage:
    PYTHONPATH=src python eval/compare_to_analyst.py <run_dir> <analyst_label.json>
    # e.g.  python eval/compare_to_analyst.py out-p3 eval/golden/sample.example.json

Verdict rule (safety-first):
    TRUSTED  = intake complete (zero silent drops) AND no UNDER-escalation vs the analyst.
    Over-escalation, counterparty-resolution gaps and RFI deltas are reported as trend metrics,
    not hard failures (over-escalation is the safe direction; resolution is a quality KPI).
Exit code is non-zero when UNTRUSTED, so it can gate CI / a batch run.
"""
from __future__ import annotations
import csv
import glob
import json
import os
import sys

# escalation order (higher = more severe) — used to tell over- from under-escalation
_RANK = {"N/A": 0, "N\\A": 0, "NA": 0, "EDD-RFI": 1, "RFI": 1, "NEEDS_REVIEW": 2,
         "NEEDS-REVIEW": 2, "STR": 3, "DE-MARKET": 4, "DEMARKET": 4}


def _norm_rec(s: str) -> str:
    return (s or "").strip().upper().replace("—", "-")


def _rank(s: str) -> int:
    return _RANK.get(_norm_rec(s), 1)   # unknown -> treat as RFI-ish (mid)


def _find(run_dir: str, pattern: str):
    hits = glob.glob(os.path.join(run_dir, pattern))
    return hits[0] if hits else None


def _load_counterparties(run_dir: str) -> list[str]:
    path = _find(run_dir, "*-counterparties.csv")
    if not path:
        return []
    names = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for row in csv.DictReader(f):
            n = (row.get("name") or row.get("Counterparty") or row.get("counterparty") or "").strip()
            if n:
                names.append(n)
    return names


def compare(run_dir: str, label_path: str) -> dict:
    audit_path = _find(run_dir, "AUDIT-*.json")
    if not audit_path:
        raise SystemExit(f"no AUDIT-*.json in {run_dir} — run the pipeline first")
    with open(audit_path, encoding="utf-8") as f:
        audit = json.load(f)
    with open(label_path, encoding="utf-8") as f:
        analyst = json.load(f)

    intake = audit.get("intake", {})
    our_rec = audit.get("assessment", {}).get("recommendation", "")
    an_rec = analyst.get("recommendation", "")
    our_cps = [c.lower() for c in _load_counterparties(run_dir)]

    deltas, hard_fail = [], False

    # 1) CONSERVATION (hard gate) — nothing silently dropped
    complete = intake.get("intake_complete", True)
    uncaptured = intake.get("uncaptured_sheets", []) or []
    deltas.append(("conservation", "PASS" if complete else f"FAIL — uncaptured: {', '.join(uncaptured)}",
                   "hard"))
    if not complete:
        hard_fail = True

    # 2) ACCOUNTS — every account the analyst lists is represented
    an_accts = analyst.get("active_accounts") or analyst.get("accounts") or []
    our_accts = intake.get("accounts")
    census_sheets = [c.get("sheet", "") for c in intake.get("sheet_census", [])
                     if c.get("classification") == "transaction"]
    missing_accts = [a for a in an_accts if not any(a.lower() in s.lower() or s.lower() in a.lower()
                                                    for s in census_sheets)] if census_sheets else []
    deltas.append(("accounts", f"pipeline={our_accts} analyst={len(an_accts)}"
                   + (f"  MISSING: {', '.join(missing_accts)}" if missing_accts else ""),
                   "hard" if missing_accts else "ok"))
    if missing_accts:
        hard_fail = True

    # 3) RECOMMENDATION — match / over- / under-escalation (under = hard fail)
    rr, ra = _rank(our_rec), _rank(an_rec)
    if rr == ra:
        verdict = "MATCH"
    elif rr > ra:
        verdict = "OVER-escalation (safe)"
    else:
        verdict = "UNDER-escalation (UNSAFE)"
        hard_fail = True
    deltas.append(("recommendation", f"pipeline={_norm_rec(our_rec)} analyst={_norm_rec(an_rec)} -> {verdict}",
                   "hard" if rr < ra else "ok"))

    # 4) COUNTERPARTY RESOLUTION (trend KPI) — how many analyst identities we surfaced
    an_cps = analyst.get("counterparties", []) or []
    resolved = [c for c in an_cps if any(c.lower() in o or o in c.lower() for o in our_cps)]
    unresolved = [c for c in an_cps if c not in resolved]
    rate = (len(resolved) / len(an_cps) * 100) if an_cps else 100.0
    deltas.append(("counterparty_resolution", f"{rate:.0f}% ({len(resolved)}/{len(an_cps)})"
                   + (f"  unresolved: {', '.join(unresolved)}" if unresolved else ""), "kpi"))

    # 5) LICENCES — how many analyst licence IDs we found
    an_lic = analyst.get("licences", []) or []
    our_lic_ids = {str(c.get("licence_id") or c.get("id") or "").strip()
                   for c in audit.get("licence_registry", {}).get("checks", [])}
    found_lic = [l for l in an_lic if str(l.get("id", "")).strip() in our_lic_ids]
    deltas.append(("licences", f"found {len(found_lic)}/{len(an_lic)} analyst licence(s)"
                   + (f"  MISSING ids: {', '.join(str(l.get('id')) for l in an_lic if l not in found_lic)}"
                      if len(found_lic) < len(an_lic) else ""), "kpi"))

    # 6) RFIs the analyst raised (informational — we often can't detect these from data alone)
    deltas.append(("analyst_rfis", "; ".join(analyst.get("rfis", []) or []) or "(none)", "info"))

    trusted = not hard_fail
    return {"trusted": trusted, "deltas": deltas, "entity": audit.get("entity", ""),
            "case": audit.get("case_number", "")}


def _print(result: dict) -> None:
    print(f"\n=== compare-to-analyst — {result['entity']} ({result['case']}) ===")
    for name, detail, kind in result["deltas"]:
        tag = {"hard": "[GATE]", "kpi": "[KPI ]", "info": "[INFO]", "ok": "[ ok ]"}.get(kind, "[    ]")
        print(f"  {tag} {name:24} {detail}")
    print(f"\n  VERDICT: {'TRUSTED' if result['trusted'] else 'UNTRUSTED (hard-gate failure above)'}\n")


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print(__doc__)
        raise SystemExit(2)
    res = compare(sys.argv[1], sys.argv[2])
    _print(res)
    raise SystemExit(0 if res["trusted"] else 1)
