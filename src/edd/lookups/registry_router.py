"""Licence & registry router — province- and type-aware.

Who is checked: the licence/registry check runs for CANNABIS clients only (the orchestrator
gates on client type), on BOTH the entity under review AND its counterparties.

Which registry:
  - Retailer (sells in a store)          -> that PROVINCE's retail registry (BC LCRB, AGCO, …)
  - Processor / cultivator (grows/makes) -> Health Canada (federal)
A counterparty is checked against both, because a retailer pays processors (Health Canada) and
can transact with retailers in its province. A match in either registry = licensed; a cannabis
counterparty in neither is flagged for review.

The province comes from the KYC (orchestrator passes it); it decides which provincial retail
list is loaded. Cultivation/processing is federal, so Health Canada is province-independent.
"""
from __future__ import annotations

from ..appconfig import CFG
from ..models import Counterparty, LicenceResult
from .health_canada import HealthCanadaRegistry
from .provincial_retail import ProvincialRetailRegistry

_PROCESSOR_HINTS = ("processor", "cultivator", "grower", "micro-cultivation",
                    "micro-processing", "nursery", "cultivation")
_RETAILER_HINTS = ("retail", "store", "dispensary", "shop")


class RegistryRouter:
    def __init__(self, province: str | None = None):
        self.province = (province or CFG.default_province).upper()
        self.health_canada = HealthCanadaRegistry()
        self.provincial = ProvincialRetailRegistry(self.province)

    @property
    def sizes(self) -> dict[str, int]:
        """Record counts per registry, for the evidence screenshots and the audit log."""
        return {"health_canada": self.health_canada.size,
                self.provincial.registry_key: self.provincial.size}

    def check_entity(self, entity_name: str, business_type: str = "") -> LicenceResult:
        """The entity's own licence. Route by business type (processor/cultivator -> Health
        Canada; retailer -> the province's retail registry), with a fallback to the other so a
        licensed entity is found wherever it actually appears (business type can be unknown or
        misclassified). A match in either = licensed; not_found only when neither has it."""
        bt = (business_type or "").lower()
        processor = any(h in bt for h in _PROCESSOR_HINTS)
        retailer = any(h in bt for h in _RETAILER_HINTS)
        if retailer and not processor:
            primary, secondary = self.provincial, self.health_canada
        else:
            primary, secondary = self.health_canada, self.provincial   # processor or unknown
        r = primary.check(entity_name)
        if r.status != "not_found":
            return r
        r2 = secondary.check(entity_name)
        return r2 if r2.status != "not_found" else r

    def check_entity_all(self, entity_name: str, business_type: str = "") -> list[LicenceResult]:
        """ALL of the entity's licences — a multi-store retailer has one per store. Retail registry
        is checked for every matching store; falls back to the single-match entity check (incl. Health
        Canada) when the retail registry has none, so a processor/cultivator is still found."""
        bt = (business_type or "").lower()
        processor = any(h in bt for h in _PROCESSOR_HINTS)
        if not processor:
            allp = self.provincial.check_all(entity_name)
            if allp:
                return allp
        single = self.check_entity(entity_name, business_type)
        return [single] if single.status != "not_found" else [single]

    def check_name(self, name: str) -> LicenceResult:
        """Check one name against both registries; a match in either means licensed. Returns the
        match, or a not_found result (combined registry key) when the name is in neither."""
        hc = self.health_canada.check(name)
        if hc.status != "not_found":
            return hc
        prov = self.provincial.check(name)
        if prov.status != "not_found":
            return prov
        combined = f"health_canada/{self.provincial.registry_key}"
        return LicenceResult(counterparty=name, registry=combined, status="not_found")

    def check_counterparty(self, cp: Counterparty) -> LicenceResult:
        return self.check_name(cp.name)
