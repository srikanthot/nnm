"""Provincial cannabis RETAIL registries — province-aware.

Cannabis retail is licensed PROVINCIALLY, so the list to check depends on where the entity
operates: BC LCRB in B.C., AGCO in Ontario, AGLC in Alberta, etc.
Cultivators/processors are federal and go to Health Canada instead (see health_canada.py).

Each province's list is sourced into data/reference/<file> and mapped in config/edd.yaml under
provinces.retail_registry. A province with no sourced list yet loads empty — a retailer there
returns not_found (→ RFI) rather than a wrong match, which is the correct, safe behaviour until
the list is added. Matching uses the shared numbered-company / trade-name matcher (name_match).
"""
from __future__ import annotations
import csv
import os

from ..appconfig import CFG
from ..config import settings
from ..models import LicenceResult
from . import name_match


def _load(reference_dir: str, filename: str) -> list[dict]:
    rows: list[dict] = []
    if not filename:
        return rows
    path = os.path.join(reference_dir, filename)
    if os.path.exists(path):
        with open(path, encoding="utf-8", errors="replace") as f:
            rows = list(csv.DictReader(f))
    return rows


class ProvincialRetailRegistry:
    """The cannabis retail registry for one province. Defaults to the configured province."""

    def __init__(self, province: str | None = None, reference_dir: str | None = None,
                 threshold: int | None = None):
        self.province = (province or CFG.default_province).upper()
        cfg = CFG.province_registry(self.province) or {}
        self.registry_key = cfg.get("key", f"{self.province.lower()}_retail")
        self.label = cfg.get("label", f"{self.province} cannabis retail registry")
        self.source = cfg.get("source", "")
        self.filename = cfg.get("file", "")
        self.configured = bool(cfg)
        self.rows = _load(reference_dir or settings.reference_dir, self.filename)
        self.threshold = threshold if threshold is not None else CFG.threshold("provincial_retail")

    @property
    def size(self) -> int:
        return len(self.rows)

    @staticmethod
    def _name_of(r: dict) -> str:
        return r.get("store_name") or r.get("name") or ""

    def check_all(self, entity_name: str) -> list[LicenceResult]:
        """EVERY row that matches the name at/above threshold — a multi-store retailer holds a
        separate licence PER store, all under the same legal name, so we must surface them all
        (not just the best single match), each with its own licence id + status."""
        qf = name_match.forms(entity_name)
        out: list[LicenceResult] = []
        for r in self.rows:
            if name_match.score_forms(qf, name_match.forms(self._name_of(r))) >= self.threshold:
                out.append(LicenceResult(
                    counterparty=entity_name, registry=self.registry_key,
                    status=(r.get("status") or "unverified").strip().lower(),
                    licence_id=r.get("licence", ""), matched_name=self._name_of(r)))
        # de-dup identical (id,status) rows; keep order
        seen, uniq = set(), []
        for lr in out:
            k = (lr.licence_id, lr.status)
            if k not in seen:
                seen.add(k); uniq.append(lr)
        return uniq

    def check(self, entity_name: str) -> LicenceResult:
        best, _score = name_match.best_match(entity_name, self.rows, self._name_of, self.threshold)
        if best:
            # A BLANK status cell must NOT default to "active" (fail-toward-active). Treat it as
            # "unverified" so it won't render as a clean active pass — the analyst confirms status.
            return LicenceResult(counterparty=entity_name, registry=self.registry_key,
                                 status=(best.get("status") or "unverified").strip().lower(),
                                 licence_id=best.get("licence", ""),
                                 matched_name=self._name_of(best))
        return LicenceResult(counterparty=entity_name, registry=self.registry_key, status="not_found")
