"""Health Canada — licensed cultivators/processors/sellers (cannabis counterparties).

Free public HTML list (Open Government Licence). fetch_reference.py scrapes it into
data/reference/health_canada.csv as (name, province, status). This module matches a
counterparty name, handling numbered-company + d.b.a. forms and carrying status so a
REVOKED/SUSPENDED holder isn't treated as active.
"""
from __future__ import annotations
import csv
import os

from ..appconfig import CFG
from ..config import settings
from ..models import LicenceResult
from . import name_match


def _load(reference_dir: str) -> list[tuple[str, str, str]]:
    path = os.path.join(reference_dir, "health_canada.csv")
    rows: list[tuple[str, str, str]] = []
    if os.path.exists(path):
        with open(path, encoding="utf-8", errors="replace") as f:
            for r in csv.reader(f):
                if r:
                    # blank/absent status -> "unverified", never "active" (fail-closed, mirrors provincial_retail)
                    rows.append((r[0], r[1] if len(r) > 1 else "", r[2] if len(r) > 2 else "unverified"))
    return rows


class HealthCanadaRegistry:
    def __init__(self, reference_dir: str | None = None, threshold: int | None = None):
        self.rows = _load(reference_dir or settings.reference_dir)
        self.threshold = threshold if threshold is not None else CFG.threshold("health_canada")

    @property
    def size(self) -> int:
        return len(self.rows)

    def check(self, counterparty: str) -> LicenceResult:
        # match on trade name / legal name / incorporation number (see name_match)
        row, _score = name_match.best_match(counterparty, self.rows,
                                            lambda r: r[0], self.threshold)
        if row:
            raw_status = (row[2] or "unverified")   # blank status is NOT active
            # startswith, NOT substring — "inactive" must not normalize to "active".
            rs = raw_status.strip().lower()
            status = "active" if rs.startswith("active") else rs
            return LicenceResult(counterparty=counterparty, registry="health_canada",
                                 status=status, licence_id=row[0], matched_name=row[0])
        return LicenceResult(counterparty=counterparty, registry="health_canada", status="not_found")
