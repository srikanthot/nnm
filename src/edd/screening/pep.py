"""PEP screening — deterministic, free public list (OpenSanctions PEPs).

Same idea as sanctions: load name snapshots from data/reference/pep/*.csv (name,source)
and fuzzy-match. The list is large (~100k+ names), so we use rapidfuzz.process with a
score cutoff (fast C path) instead of a Python loop. No LLM. A possible PEP match is a
flag for enhanced review, not a block.

Source/licence note: OpenSanctions PEPs is free for non-commercial use (CC BY-NC 4.0).
For production, an OpenSanctions commercial licence or a licensed feed is needed
(e.g. Vital4). fetch_reference.py downloads the snapshot.
"""
from __future__ import annotations
import csv
import glob
import os
import unicodedata
from rapidfuzz import fuzz, process

from ..appconfig import CFG
from ..config import settings

# Below this the PEP list is treated as NOT loaded -> fail closed, never report CLEAR (audit #1).
_MIN_TOTAL = 1000


def _norm(s: str) -> str:
    """NFKD + accent-strip + lower, so 'José'/'Jose' match and matching is case-insensitive."""
    s = unicodedata.normalize("NFKD", s or "")
    return "".join(c for c in s if not unicodedata.combining(c)).strip().lower()


def _load_names(reference_dir: str) -> list[tuple[str, str, str]]:
    """Return [(normalized, original, source)]."""
    out: list[tuple[str, str, str]] = []
    pat = os.path.join(reference_dir, "pep", "*.csv")
    for path in glob.glob(pat):
        src = os.path.splitext(os.path.basename(path))[0]
        with open(path, encoding="utf-8", errors="replace") as f:
            for row in csv.reader(f):
                if row and row[0].strip():
                    out.append((_norm(row[0]), row[0].strip(), src))
    return out


class PepScreener:
    def __init__(self, reference_dir: str | None = None, threshold: int | None = None):
        rows = _load_names(reference_dir or settings.reference_dir)
        self.norms = [r[0] for r in rows]                 # matched against (normalized)
        self.orig = {r[0]: r[1] for r in rows}            # normalized -> original (for display)
        self.sources = {r[0]: r[2] for r in rows}
        self.total = len(self.norms)
        self.ready = self.total >= _MIN_TOTAL
        # from config/edd.yaml (thresholds.pep) unless overridden — tuning the YAML takes effect.
        self.threshold = threshold if threshold is not None else CFG.threshold("pep")

    def check(self, name: str) -> list[dict]:
        """Return [{list, matched_name, score}] for PEP matches above threshold (normalized)."""
        if not self.norms:
            return []
        hits = process.extract(_norm(name), self.norms, scorer=fuzz.token_sort_ratio,
                               score_cutoff=self.threshold, limit=5)
        return [{"list": self.sources.get(m, "pep"), "matched_name": self.orig.get(m, m),
                 "score": int(s)} for m, s, _ in hits]
