"""Console entry point: `edd-run [word.docx transactions.xlsx [out_dir]]`.

With no paths it reads the first .docx + .xlsx from data/source/ (the SharePoint-style inbox),
exactly like run_local.py. Installed via pyproject's [project.scripts].
"""
from __future__ import annotations
import os
import sys

from .orchestrator import run_sync

_SOURCE_DIR = os.path.join(os.getcwd(), "data", "source")


def _find_in_source(source_dir: str = _SOURCE_DIR):
    if not os.path.isdir(source_dir):
        return None, None
    docx = xlsx = None
    for f in sorted(os.listdir(source_dir)):
        if f.startswith("~$"):
            continue
        low = f.lower()
        if low.endswith(".docx") and docx is None:
            docx = os.path.join(source_dir, f)
        elif low.endswith((".xlsx", ".xlsm")) and xlsx is None:
            xlsx = os.path.join(source_dir, f)
    return docx, xlsx


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) >= 2:
        word, txn = argv[0], argv[1]
        out_dir = argv[2] if len(argv) >= 3 else "./out"
    else:
        word, txn = _find_in_source()
        out_dir = "./out"
        # Single-file package (KYC embedded in the workbook as a typed sheet or a screenshot, no
        # separate .docx) — run the .xlsx as BOTH inputs; the adaptive KYC resolver finds the KYC
        # inside the workbook (typed sheet / vision). So "whatever is in data/source" just runs.
        if not word and txn:
            word = txn
        if not txn:
            print("Put a transactions .xlsx (optionally with a KYC .docx) in data\\source\\, or pass "
                  "paths:\n  edd-run <transactions.xlsx>  (or)  <word.docx> <transactions.xlsx> [out_dir]",
                  file=sys.stderr)
            return 2
    res = run_sync(word, txn, out_dir)
    print("\nEDD package :", res["package"])
    print("Review file :", res["review"])
    if res.get("audit"):
        print("Audit trail :", res["audit"])
    if res.get("warnings"):
        print("\nNeeds attention:")
        for w in res["warnings"]:
            print("  -", w)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
