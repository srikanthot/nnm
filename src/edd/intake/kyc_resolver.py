"""Adaptive KYC intake — get the parties/entity out of WHATEVER shape the KYC arrives in.

Re-review packages are not uniform. The KYC may be:
  (a) a separate Word document  (the original datasources format)            -> deterministic read
  (b) a typed 'KYC' sheet inside the transactions workbook                   -> deterministic read
  (c) a SCREENSHOT of the KYC pasted into a 'KYC' sheet of the workbook      -> VISION model read

Same principle as the transaction intake: the model is used only to turn an UNSTRUCTURED source
(an image) into STRUCTURE (named fields); deterministic code validates and normalises it to the one
`Party` contract, and a human confirms. The model never sets the case; it transcribes a picture.

Everything downstream (screening, licence, SoF/BO, the chain, the report) is unchanged — this just
feeds it the same `(case_number, entity_name, parties, client_type, province, business_type,
licence_asserted)` regardless of how the KYC was delivered.
"""
from __future__ import annotations

import base64
import json
import re
import zipfile
from dataclasses import dataclass, field

from pydantic import BaseModel, Field

from ..appconfig import CFG
from ..models import Party, Role
from . import word_parser


# --------------------------------------------------------------------------- #
# the normalised result the orchestrator consumes                             #
# --------------------------------------------------------------------------- #
@dataclass
class ResolvedKyc:
    case_number: str = ""
    entity_name: str = ""
    parties: list = field(default_factory=list)       # list[Party]
    client_type: str = ""
    province: str = ""
    business_type: str = ""
    licence_asserted: bool = True
    source: str = "none"                              # word | excel_typed | excel_vision | none
    warnings: list = field(default_factory=list)


# --------------------------------------------------------------------------- #
# vision structured-output contract (model transcribes a KYC image to this)   #
# --------------------------------------------------------------------------- #
class VisionParty(BaseModel):
    name: str = ""
    title: str = ""
    ownership: str = ""


class KycExtraction(BaseModel):
    case_number: str = ""
    entity_name: str = ""
    nature_of_business: str = ""
    province: str = ""
    parties: list[VisionParty] = Field(default_factory=list)
    licences_checked: list[str] = Field(default_factory=list)


_ROLE_HINTS = {
    "president": Role.officer, "secretary": Role.officer, "director": Role.director,
    "signor": Role.signing_officer, "signer": Role.signing_officer, "signing": Role.signing_officer,
    "owner": Role.owner, "ops": Role.officer, "accountant": Role.other, "bookkeeper": Role.other,
}


def _role_for(title: str) -> Role:
    t = (title or "").lower()
    for k, v in _ROLE_HINTS.items():
        if k in t:
            return v
    return Role.other


def _normalise(case, entity, parties_in, nature, province, licences, source) -> ResolvedKyc:
    """Turn raw extracted fields (from any source) into the one Party contract + derived attributes."""
    warnings = []
    parties = []
    for p in parties_in:
        name = (getattr(p, "name", None) or p.get("name", "")).strip() if not isinstance(p, Party) else p.name
        if not name:
            continue
        title = (getattr(p, "title", None) or (p.get("title", "") if isinstance(p, dict) else "")) or ""
        own = (getattr(p, "ownership", None) or (p.get("ownership", "") if isinstance(p, dict) else "")) or ""
        parties.append(Party(name=name, title=title, ownership=own, role=_role_for(title)))
    if entity:
        parties.append(Party(name=entity, role=Role.entity))

    client_type = "cannabis" if "cannabis" in (nature or "").lower() else CFG.classify_client_type(nature)
    prov = (province or "").strip().upper()
    if prov and len(prov) != 2:
        prov = word_parser._detect_province(province) or ""
    prov = prov or CFG.default_province
    licence_asserted = bool(licences) or source == "word"   # word path validates its own assertion

    if not entity:
        warnings.append("KYC: entity/customer name not found — confirm before relying on the package.")
    if not [p for p in parties if p.role != Role.entity]:
        warnings.append("KYC: no related parties extracted — confirm the owner/director/signatory list.")
    # ownership sanity (owners only)
    pcts = []
    for p in parties:
        m = re.search(r"(\d+(?:\.\d+)?)\s*%", p.ownership or "")
        if m:
            pcts.append(float(m.group(1)))
    if pcts and not (90.0 <= sum(pcts) <= 110.0):
        warnings.append(f"KYC: declared ownership sums to {sum(pcts):.0f}% (not ~100%) — confirm the "
                        f"full ownership structure.")
    return ResolvedKyc(case_number=case or "", entity_name=entity or "", parties=parties,
                       client_type=client_type, province=prov, business_type=nature or "",
                       licence_asserted=licence_asserted, source=source, warnings=warnings)


# --------------------------------------------------------------------------- #
# (b) typed KYC sheet inside a workbook                                        #
# --------------------------------------------------------------------------- #
def _find_kyc_sheet(path):
    from openpyxl import load_workbook
    try:
        wb = load_workbook(path, read_only=True, data_only=True)
    except Exception:
        return None, None
    for ws in wb.worksheets:
        if "kyc" in (ws.title or "").lower():
            return ws.title, [list(r) for r in ws.iter_rows(values_only=True)]
    return None, None


def _typed_kyc_from_grid(grid) -> tuple[bool, dict]:
    """Extract case/entity/nature/province + a party table from a grid of typed cells. Returns
    (found_parties, fields). Mirrors word_parser's KYC table logic on a 2-D grid."""
    rows = [[("" if c is None else str(c).strip()) for c in r] for r in grid]
    kv = {}
    for r in rows:
        cells = [c for c in r if c != ""]
        if len(cells) >= 2 and cells[0]:
            kv.setdefault(cells[0].lower(), cells[1])

    def find(*needles):
        for k, v in kv.items():
            if any(n in k for n in needles):
                return v
        return ""

    case = find("case number", "account number", "identifier")
    m = re.search(r"\d{5,}", case or "")
    case = m.group(0) if m else case
    entity = find("customer name", "entity name", "business name")
    nature = find("occupation", "nature of business")
    province = find("province", "jurisdiction")

    # party table: a row with Name + Title headers, then rows beneath
    parties = []
    for i, r in enumerate(rows):
        low = [c.lower() for c in r]
        if "name" in low and any("title" in c for c in low):
            ni = low.index("name")
            ti = next((j for j, c in enumerate(low) if "title" in c), ni + 1)
            oi = next((j for j, c in enumerate(low) if "owner" in c), None)
            for rr in rows[i + 1:]:
                nm = rr[ni] if ni < len(rr) else ""
                if not nm:
                    continue
                if nm.lower() in ("name", ""):
                    continue
                parties.append({"name": nm,
                                "title": rr[ti] if ti < len(rr) else "",
                                "ownership": rr[oi] if (oi is not None and oi < len(rr)) else ""})
            break
    return bool(parties), {"case": case, "entity": entity, "nature": nature,
                           "province": province, "parties": parties}


# --------------------------------------------------------------------------- #
# (c) screenshot KYC -> vision model                                          #
# --------------------------------------------------------------------------- #
def _workbook_images(path) -> list[bytes]:
    """PNG/JPG bytes embedded in the workbook (the screenshot KYC). The KYC sheet is the only
    image-bearing sheet in these packages; if that ever changes, map via the drawing rels."""
    out = []
    try:
        z = zipfile.ZipFile(path)
        for n in z.namelist():
            if re.search(r"xl/media/.*\.(png|jpe?g)$", n, re.I):
                out.append(z.read(n))
    except Exception:
        pass
    return out


_VISION_INSTR = (
    "You are transcribing a credit-union KYC form shown as an image (a screenshot). Read it exactly "
    "and return ONLY JSON with keys: case_number (the identifier/case number), entity_name "
    "(Customer/Entity name), nature_of_business (Occupation or Nature of Business), province (2-letter "
    "code if shown, else ''), parties (array of {name, title, ownership}) for EVERY Direct Related "
    "Party / owner / director / signatory row, and licences_checked (array of the licence lines that "
    "are CHECKED/ticked). Transcribe names and percentages exactly as written. Do not infer or invent. "
    "Return JSON only, no prose."
)


def _json_from(text: str) -> dict:
    """Pull the first JSON object out of a model reply (handles ```json fences / stray prose)."""
    if not text:
        return {}
    m = re.search(r"\{.*\}", text, re.S)
    try:
        return json.loads(m.group(0)) if m else {}
    except Exception:
        return {}


async def _vision_extract(images: list[bytes], *, out_dir=None, case: str = "") -> KycExtraction:
    """One vision pass per image (merged), structured to KycExtraction. WORM-logged. Raises on a
    hard model error so the caller fails closed."""
    from ..config import foundry_chat_client, settings
    from ..output import worm

    inner = getattr(foundry_chat_client(), "client", None)
    if inner is None:
        raise RuntimeError("no underlying model client for vision")
    content = [{"type": "input_text", "text": _VISION_INSTR}]
    for img in images[:4]:
        uri = "data:image/png;base64," + base64.b64encode(img).decode()
        content.append({"type": "input_image", "image_url": uri})
    resp = await inner.responses.create(model=settings.foundry_model,
                                        input=[{"role": "user", "content": content}])
    text = resp.output_text or ""
    data = _json_from(text)
    extraction = KycExtraction(**{k: data.get(k, getattr(KycExtraction(), k)) for k in KycExtraction.model_fields})
    if out_dir:
        worm.log_call(out_dir, case, touchpoint="kyc_vision",
                      prompt="[vision] " + _VISION_INSTR, inputs={"images": len(images)},
                      output=extraction.model_dump(mode="json"))
    return extraction


# --------------------------------------------------------------------------- #
# the resolver                                                                #
# --------------------------------------------------------------------------- #
async def resolve(word_path: str, txn_path: str, *, out_dir=None, enable_vision: bool = True) -> ResolvedKyc:
    """Resolve the KYC from whatever was supplied: a Word doc, a typed KYC sheet, or a screenshot."""
    import os

    # (a) a real Word KYC
    if word_path and os.path.isfile(word_path) and word_path.lower().endswith(".docx"):
        try:
            case, entity, parties = word_parser.extract(word_path)
            if parties:
                return ResolvedKyc(
                    case_number=case, entity_name=entity, parties=parties,
                    client_type=word_parser.client_type(word_path),
                    province=word_parser.province(word_path),
                    business_type=word_parser.business_type(word_path),
                    # DETECT the licence assertion from the KYC — never assume True. Hardcoding True
                    # made the "licence not found + not asserted -> RFI" floor dead on the Word path,
                    # so a non-BC / genuinely-unlicensed cannabis entity could silently clear.
                    licence_asserted=word_parser.licence_asserted(word_path), source="word")
        except word_parser.ExtractionUncertain:
            pass
        except Exception:
            pass

    # the KYC may live in the transactions workbook (one-file packages)
    wb_path = None
    for p in (txn_path, word_path):
        if p and os.path.isfile(p) and p.lower().endswith((".xlsx", ".xlsm")):
            wb_path = p
            break

    if wb_path:
        # (b) typed KYC sheet
        name, grid = _find_kyc_sheet(wb_path)
        if grid is not None:
            found, f = _typed_kyc_from_grid(grid)
            if found:
                return _normalise(f["case"], f["entity"], f["parties"], f["nature"], f["province"],
                                  [], source="excel_typed")
        # (c) screenshot KYC -> vision
        if enable_vision:
            imgs = _workbook_images(wb_path)
            if imgs:
                try:
                    x = await _vision_extract(imgs, out_dir=out_dir)
                    r = _normalise(x.case_number, x.entity_name, x.parties, x.nature_of_business,
                                   x.province, x.licences_checked, source="excel_vision")
                    r.warnings.insert(0, "KYC extracted from a SCREENSHOT by the vision model — analyst "
                                         "must verify the parties/ownership before sign-off.")
                    return r
                except Exception as e:  # noqa: BLE001 — fail closed to human
                    return ResolvedKyc(source="none",
                                       warnings=[f"KYC screenshot present but vision extraction failed "
                                                 f"({e}) — human must enter the parties."])

    return ResolvedKyc(source="none",
                       warnings=["No readable KYC found (no Word doc, no typed KYC sheet, no screenshot) "
                                 "— human must supply the parties/entity."])
