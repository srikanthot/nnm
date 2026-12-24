"""BC LCRB — cannabis retail store licences.

Back-compat shim: BC is now one province handled by the generic ProvincialRetailRegistry.
This class keeps the old name/import working (registry key stays 'bc_lcrb'). New code should
prefer ProvincialRetailRegistry(province) so other provinces route correctly.

Source: the BC government's free public Excel 'List of legal retailers'
(cannabis_retail_stores_in_bc.xlsx), loaded into data/reference/bc_lcrb.csv by fetch_reference.py.
"""
from __future__ import annotations

from .provincial_retail import ProvincialRetailRegistry


class BcLcrbRegistry(ProvincialRetailRegistry):
    def __init__(self, reference_dir: str | None = None, threshold: int | None = None):
        super().__init__(province="BC", reference_dir=reference_dir, threshold=threshold)
