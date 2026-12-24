"""Sanctions screening — deterministic, free government lists.

Lists (configurable, agreed start set): Canada SEMA, UN consolidated, OFAC.
These are downloadable (XML/CSV); download snapshots into data/reference/ and this
module loads + name-matches with rapidfuzz. No LLM. A possible listed-person hit is
surfaced immediately (goes to the sanctions team in production).

Download sources (fetch_reference.py will pull these; URLs verified in research):
  Canada SEMA XML : international.gc.ca/.../sanctions/sema-lmes.xml
  UN consolidated : scsanctions.un.org/resources/xml/en/consolidated.xml  (verify path)
  OFAC SDN        : sanctionslist ofac.treasury.gov (SDN.CSV / consolidated)
"""
from __future__ import annotations
import csv
import glob
import os
from rapidfuzz import fuzz

from ..appconfig import CFG
from ..config import settings


# Below this TOTAL loaded-name count the sanctions lists are treated as NOT loaded. The real
# combined OFAC+UN+SEMA set is ~28k names; an empty or truncated download is far below this. The
# point is to FAIL CLOSED (route to human), never to screen a member against an empty list and
# report CLEAR. See the architect's audit, finding #1.
_MIN_TOTAL = 500


def _norm(s: str) -> str:
    """NFKD + accent-strip + lower, so 'José'/'Jose' and 'Muhammad'/'Muḥammad' match."""
    import unicodedata
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    return s.strip().lower()


def _load_names(reference_dir: str) -> tuple[list[tuple[str, str]], dict[str, int]]:
    """Return ([(normalized_name, list_source)], {source: count}). Reads CSV snapshots
    (name,source) in data/reference/sanctions/*.csv."""
    out: list[tuple[str, str]] = []
    counts: dict[str, int] = {}
    pat = os.path.join(reference_dir, "sanctions", "*.csv")
    for path in glob.glob(pat):
        src = os.path.splitext(os.path.basename(path))[0]
        c = 0
        with open(path, encoding="utf-8", errors="replace") as f:
            for row in csv.reader(f):
                if row and row[0].strip():
                    out.append((_norm(row[0]), src)); c += 1
        counts[src] = c
    return out, counts


class SanctionsScreener:
    def __init__(self, reference_dir: str | None = None, threshold: int | None = None):
        self.names, self.loaded = _load_names(reference_dir or settings.reference_dir)
        self.total = len(self.names)
        # ready == the lists actually loaded. When False the pipeline must NOT report CLEAR.
        self.ready = self.total >= _MIN_TOTAL
        # threshold comes from config/edd.yaml (thresholds.sanctions) unless overridden, so tuning
        # the YAML actually takes effect. The value itself is a policy call (sensitivity vs noise).
        self.threshold = threshold if threshold is not None else CFG.threshold("sanctions")

    def check(self, name: str) -> list[dict]:
        """Return matches [{list, matched_name, score}] above threshold (normalized match)."""
        q = _norm(name)
        hits = []
        for listed, src in self.names:
            score = fuzz.token_sort_ratio(q, listed)
            if score >= self.threshold:
                hits.append({"list": src, "matched_name": listed, "score": score})
        return sorted(hits, key=lambda h: -h["score"])
