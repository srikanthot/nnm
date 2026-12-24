"""Business configuration loader (non-secret tunables).

Reads `config/edd.yaml` and merges it over the baked-in DEFAULTS below, so the pipeline
runs even when the file is missing or partial. Model/auth secrets live in config.py / .env;
this module holds the business rules the operator can tune without touching code:
client-type detection, province -> registry routing, counterparty scope, match thresholds,
criminal-check coverage, and feature flags.

Usage:
    from .appconfig import CFG
    CFG.cannabis_keywords, CFG.province_registry("ON"), CFG.feature("pseudonymize_before_llm")
"""
from __future__ import annotations
import os
from functools import lru_cache
from typing import Any

try:
    import yaml
except Exception:  # pragma: no cover - yaml is a hard dep, but never crash config load
    yaml = None

_CONFIG_PATH = os.path.join(os.path.dirname(__file__), "..", "..", "config", "edd.yaml")

DEFAULTS: dict[str, Any] = {
    "client_type": {
        "cannabis_keywords": ["cannabis", "canna", "marijuana", "weed", "thc", "cbd",
                              "hemp", "dispensary"],
    },
    "provinces": {
        "default": "BC",
        "retail_registry": {
            "BC": {"key": "bc_lcrb", "file": "bc_lcrb.csv",
                   "label": "BC LCRB — cannabis retail stores", "source": "gov.bc.ca"},
        },
    },
    "counterparties": {"licence_check_top_n": 20, "report_top_n": 50},
    # PEP at 95: at 90, token-sort fuzzy matching flagged "Yonghua Li" against "Lu Yonghua" /
    # "Liu Yonghao" (different people — common given name, different surname), which floored the
    # recommendation and cascaded to B9. 95 keeps true matches (an exact/name-order variant scores
    # 100) and drops those wrong-person near-names. Sanctions stays sensitive (more serious; a hit
    # routes to a human freeze, not a clear). Tune in config/edd.yaml.
    "thresholds": {"health_canada": 88, "provincial_retail": 85, "sanctions": 90, "pep": 95},
    "criminal": {"all_provinces": True,
                 "provinces": ["BC", "AB", "SK", "MB", "ON", "QC", "NB", "NS", "PE", "NL",
                               "YT", "NT", "NU"]},
    "features": {"pseudonymize_before_llm": True, "reproduce_kyc": False, "write_audit": True,
                 # OFF by default: a name score is not identity, so the tool does not auto-file an
                 # STR. Turn on only with the client SME's sign-off (see decision_gate.py).
                 "sanctions_auto_str": False,
                 # LLM explain-away judge (4th touchpoint): refines B1–B9 review/explained status,
                 # additive-only (can escalate, never downgrade/clear). Fail-closed on error.
                 "llm_explain_away": True,
                 # Adaptive intake: deterministic readers FIRST; a layout-mapping agent is the
                 # fallback for a sheet no deterministic reader recognises. The agent returns a
                 # STRUCTURE recipe (column indices/regexes), never a number; deterministic code
                 # extracts + the reconcile gate validates. Fail-closed on a sheet it can't verify.
                 "adaptive_intake": True},
}


def _deep_merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


class AppConfig:
    def __init__(self, data: dict):
        self._d = data

    # --- client type -------------------------------------------------------
    @property
    def cannabis_keywords(self) -> list[str]:
        return [k.lower() for k in self._d["client_type"]["cannabis_keywords"]]

    def classify_client_type(self, nature_of_business: str) -> str:
        """'cannabis' when the KYC Nature of Business matches a cannabis keyword, else 'other'."""
        t = (nature_of_business or "").lower()
        return "cannabis" if any(k in t for k in self.cannabis_keywords) else "other"

    # --- provinces ---------------------------------------------------------
    @property
    def default_province(self) -> str:
        return (self._d["provinces"]["default"] or "BC").upper()

    def province_registry(self, province: str) -> dict | None:
        """The provincial retail registry config for a province code, or None if unmapped.
        Keys are coerced to strings so an unquoted YAML 'ON' (which parses as bool) still maps."""
        prov = (province or self.default_province).upper()
        reg = {str(k).upper(): v for k, v in self._d["provinces"]["retail_registry"].items()}
        return reg.get(prov)

    @property
    def criminal_provinces(self) -> list[str]:
        return [str(p).upper() for p in self._d["criminal"]["provinces"]]

    @property
    def criminal_all_provinces(self) -> bool:
        return bool(self._d["criminal"]["all_provinces"])

    # --- scope / thresholds ------------------------------------------------
    @property
    def licence_check_top_n(self) -> int:
        return int(self._d["counterparties"]["licence_check_top_n"])

    @property
    def report_top_n(self) -> int:
        return int(self._d["counterparties"]["report_top_n"])

    def threshold(self, name: str) -> int:
        return int(self._d["thresholds"][name])

    # --- feature flags -----------------------------------------------------
    def feature(self, name: str) -> bool:
        return bool(self._d["features"].get(name, False))


@lru_cache(maxsize=1)
def _load() -> AppConfig:
    data = DEFAULTS
    if yaml is not None and os.path.exists(_CONFIG_PATH):
        # A MISSING file is fine (defaults are intended). But a PRESENT-but-malformed file must
        # NOT silently fall back to the baked-in defaults (BC-only, untuned thresholds) — for an
        # AML control that is "running with silently-wrong config". Fail loud instead.
        try:
            with open(_CONFIG_PATH, encoding="utf-8") as f:
                loaded = yaml.safe_load(f)
            if not isinstance(loaded, dict):
                raise ValueError(f"{_CONFIG_PATH} did not parse to a mapping (got {type(loaded).__name__})")
            data = _deep_merge(DEFAULTS, loaded)
        except Exception as e:
            raise RuntimeError(
                f"config/edd.yaml is present but could not be loaded ({e}). Fix or remove it — "
                f"refusing to run on silently-wrong AML configuration.") from e
    return AppConfig(data)


CFG = _load()
