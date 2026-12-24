"""Extract the party list from the EDD Word document.

Deterministic first: read the KYC 'Direct Related Parties' table (Name / Title /
Ownership) + the entity + case number via python-docx. Screen EVERY party on the
document (all signing officers, directors, owners and beneficial owners) plus the
entity — no cap.

If the template layout varies across entities, the agent fallback (agents/extract.py,
Phase 2) takes over — this module raises `ExtractionUncertain` so the orchestrator
can route to it.
"""
from __future__ import annotations
import re
from docx import Document
from ..appconfig import CFG
from ..models import Party, Role


class ExtractionUncertain(Exception):
    """Deterministic parse couldn't locate the party table — use the agent fallback."""


# Canadian provinces/territories: full name and common forms -> 2-letter code, for routing the
# provincial retail registry and the criminal check when the KYC gives no explicit province.
_PROVINCES = {
    "british columbia": "BC", "b.c.": "BC", " bc ": "BC",
    "alberta": "AB", "saskatchewan": "SK", "manitoba": "MB", "ontario": "ON",
    "quebec": "QC", "québec": "QC", "new brunswick": "NB", "nova scotia": "NS",
    "prince edward island": "PE", "newfoundland": "NL", "labrador": "NL",
    "yukon": "YT", "northwest territories": "NT", "nunavut": "NU",
}


_ROLE_HINTS = {
    "president": Role.officer, "secretary": Role.officer, "director": Role.director,
    "signor": Role.signing_officer, "signer": Role.signing_officer,
    "signing": Role.signing_officer, "owner": Role.owner, "ops": Role.officer,
}


def _role_for(title: str) -> Role:
    t = (title or "").lower()
    for k, v in _ROLE_HINTS.items():
        if k in t:
            return v
    return Role.other


def _scan_kv_tables(doc) -> dict[str, str]:
    """Collect 2-column 'label | value' rows from all tables (the KYC table is this shape)."""
    kv: dict[str, str] = {}
    for table in doc.tables:
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells]
            if len(cells) == 2 and cells[0] and cells[1]:
                kv[cells[0].lower()] = cells[1]
    return kv


def kv_fields(doc_path: str) -> dict[str, str]:
    """All 'label | value' rows from the KYC tables (for Source-of-Wealth surfacing). {} on failure."""
    try:
        return _scan_kv_tables(Document(doc_path))
    except Exception:
        return {}


def business_type(doc_path: str) -> str:
    """The KYC 'Occupation or Nature of Business' value (e.g. 'Licensed Cannabis Micro
    Processor'), used to route the entity's own licence check to the right registry."""
    try:
        kv = _scan_kv_tables(Document(doc_path))
    except Exception:
        return ""
    for k, v in kv.items():
        if "occupation" in k or "nature of business" in k:
            return v
    return ""


def _detect_province(text: str) -> str:
    """Best-effort province code from free text (e.g. a registered address). '' if none found."""
    t = f" {(text or '').lower()} "
    for needle, code in _PROVINCES.items():
        if needle in t:
            return code
    # bare 2-letter code as its own token, e.g. ", BC "
    m = re.search(r"[,\s](BC|AB|SK|MB|ON|QC|NB|NS|PE|NL|YT|NT|NU)[,\s]", text or "")
    return m.group(1) if m else ""


def province(doc_path: str) -> str:
    """The entity's province code (BC/ON/…). From an explicit KYC 'Province'/'Jurisdiction'
    field if present, else inferred from the registered address, else the configured default."""
    try:
        doc = Document(doc_path)
    except Exception:
        return CFG.default_province
    kv = _scan_kv_tables(doc)
    for k, v in kv.items():
        if "province" in k or "jurisdiction" in k:
            code = _detect_province(v) or (v.strip().upper() if len(v.strip()) == 2 else "")
            if code:
                return code
    # fall back to scanning the address / whole document
    for k, v in kv.items():
        if "address" in k or "location" in k:
            code = _detect_province(v)
            if code:
                return code
    code = _detect_province("\n".join(p.text for p in doc.paragraphs))
    return code or CFG.default_province


# checked-box glyphs / markers that indicate a licence line was positively asserted on the KYC
_CHECKED = ("☒", "☑", "✓", "✔", "[x]", "[X]", "(x)", "(X)")
_LIC_KW = re.compile(r"licen[cs]e|cultivation|processing|micro.?(cult|process)|"
                     r"\bLCRB\b|health canada|retail store|dispensary licen", re.I)
# A licence-NUMBER token in a licence-LABELLED field. Deliberately NOT a bare integer: a bare
# \d{5,} also matches case / member / account / phone / postal numbers, which would let any such
# number sitting near a licence word spoof an assertion and fail the control OPEN (audit #1). We
# require a dedicated licence field whose value is non-trivial (not 'N/A'/'none'/blank).
_NONLIC_VALUE = re.compile(r"^\s*(n/?a|none|nil|-|pending|tbd)?\s*$", re.I)


def licence_asserted(doc_path: str) -> bool:
    """True if the KYC *positively* asserts a cannabis licence — a CHECKED 'Applicable License(s)'
    box on a licence line, or a dedicated licence-labelled field with a real value. Consulted ONLY
    for a cannabis entity whose registry check found nothing (see decision_gate), so the fail-closed
    default is **False**: if we cannot affirmatively see an assertion (including on a parse failure),
    the entity is NOT cleared on an unverifiable licence — it routes to a human. This fixes the
    earlier fail-OPEN behaviour where a bare case/account number spoofed an assertion."""
    try:
        doc = Document(doc_path)
    except Exception:
        return False   # fail-closed: can't confirm an assertion -> treat as not asserted (escalate)
    # a populated, non-trivial licence-LABELLED field is an assertion (the key must be a licence term,
    # so a case/account-number field — a different key — can never satisfy this).
    kv = _scan_kv_tables(doc)
    for k, v in kv.items():
        if _LIC_KW.search(k) and v.strip() and not _NONLIC_VALUE.match(v):
            return True
    # a licence line carrying a CHECKED box, in paragraphs or table cells (the real KYC template's
    # "Please Check Applicable License(s)" block). A bare number on the line no longer counts.
    lines = [p.text for p in doc.paragraphs]
    for table in doc.tables:
        for row in table.rows:
            lines.extend(c.text for c in row.cells)
    for ln in lines:
        if _LIC_KW.search(ln) and any(c in ln for c in _CHECKED):
            return True
    return False


def client_type(doc_path: str) -> str:
    """'cannabis' or 'other'. From an explicit KYC 'Client Type' field if present, else derived
    from the Nature of Business via the configured cannabis keywords. Gates the licence check."""
    try:
        kv = _scan_kv_tables(Document(doc_path))
    except Exception:
        return "other"
    for k, v in kv.items():
        if "client type" in k or "customer type" in k:
            return "cannabis" if "cannabis" in v.lower() else CFG.classify_client_type(v)
    return CFG.classify_client_type(business_type(doc_path))


def extract(doc_path: str) -> tuple[str, str, list[Party]]:
    """Return (case_number, entity_name, parties)."""
    doc = Document(doc_path)
    text = "\n".join(p.text for p in doc.paragraphs)
    kv = _scan_kv_tables(doc)

    def _kv_find(*needles: str) -> str:
        for k, v in kv.items():
            if any(n in k for n in needles):
                return v
        return ""

    case_number = _kv_find("case number", "account number")
    if not case_number:
        m = re.search(r"(?:Case|Account)\s*Number[^\d]*(\d{5,})", text, re.I)
        case_number = m.group(1) if m else ""
    else:
        m = re.search(r"\d{5,}", case_number)
        case_number = m.group(0) if m else case_number

    entity_name = _kv_find("customer name", "entity name", "business name")
    if not entity_name:
        m = re.search(r"Customer Name[s]?\s*[:\-]?\s*(.+)", text, re.I)
        entity_name = m.group(1).splitlines()[0].strip() if m else ""

    parties: list[Party] = []
    for table in doc.tables:
        header = [c.text.strip().lower() for c in table.rows[0].cells] if table.rows else []
        if "name" in header and any("title" in h for h in header):
            ni = header.index("name")
            ti = next((i for i, h in enumerate(header) if "title" in h), 1)
            oi = next((i for i, h in enumerate(header) if "owner" in h), None)
            for row in table.rows[1:]:
                cells = [c.text.strip() for c in row.cells]
                name = cells[ni] if ni < len(cells) else ""
                if not name:
                    continue
                title = cells[ti] if ti < len(cells) else ""
                own = cells[oi] if (oi is not None and oi < len(cells)) else ""
                parties.append(Party(name=name, title=title, ownership=own, role=_role_for(title)))
            break

    if not parties:
        raise ExtractionUncertain(f"No party table found in {doc_path}")

    # Screen EVERY party on the KYC document — all signing officers, directors, owners
    # and beneficial owners, however many there are (no cap). Highest-priority roles first.
    priority = {Role.owner: 0, Role.director: 1, Role.signing_officer: 2,
                Role.officer: 3, Role.other: 4, Role.entity: 5}
    parties = sorted(parties, key=lambda p: priority.get(p.role, 9))

    if entity_name:
        parties.append(Party(name=entity_name, role=Role.entity))
    return case_number, entity_name, parties
