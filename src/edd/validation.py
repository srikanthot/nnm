"""Validation + quarantine — the 'never silently drop or mangle' layer.

Nothing the extractors are unsure about is dropped quietly: it's collected here and
written into a human review manifest. The run never crashes on a bad field — it flags
it and continues (fail-closed to human).
"""
from __future__ import annotations
import re

from .models import Party
from .intake.excel_cleaner import CleanTxn

_HEADERISH = {"name", "title", "ownership", "role", "owner"}


def validate_parties(parties: list[Party], case_number: str, entity_name: str) -> list[str]:
    """Return a list of human-readable issues (empty = clean)."""
    issues: list[str] = []
    if not case_number:
        issues.append("Case number not found in the Word document.")
    if not entity_name:
        issues.append("Entity name not found in the Word document.")
    real = [p for p in parties if p.role.value != "entity"]
    if not real:
        issues.append("NO parties were extracted — check the document / party table.")
    for p in real:
        n = (p.name or "").strip()
        if not n:
            issues.append("A party row has an empty name.")
        elif n.lower() in _HEADERISH:
            issues.append(f"A table header may have leaked in as a name: '{n}'.")
        elif len(n) > 80 or len(n.split()) > 8:
            issues.append(f"Suspiciously long name (possible leaked text): '{n[:50]}...'.")
    return issues


def txn_quarantine(txns: list[CleanTxn]) -> dict:
    """Count fields the cleaner could not resolve — surfaced, never dropped."""
    q = {"total": len(txns), "no_date": 0, "no_amount": 0, "unknown_type": 0,
         "business_no_counterparty": 0}
    for t in txns:
        if not t.date:
            q["no_date"] += 1
        if t.amount is None:
            q["no_amount"] += 1
        if t.direction == "?":
            q["unknown_type"] += 1
    return q


_COMPANY = re.compile(r"\b(ltd|inc|corp|incorporated|limited|co|holdings|labs|growers|"
                      r"productions|agritech|b\.?c\.?)\b", re.I)
_NUMBERED = re.compile(r"\b\d{5,}\b")


def looks_like_company(name: str) -> bool:
    """Heuristic: company-like counterparties get a registry check; individuals don't."""
    n = name.strip()
    if not n:
        return False
    if _COMPANY.search(n) or _NUMBERED.search(n) or "d.b.a" in n.lower():
        return True
    # all-caps multi-word (merchant/processor names) also look like companies
    return n.isupper() and len(n.split()) >= 2
