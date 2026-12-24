"""Wire the whole local EDD pipeline end-to-end for one member — resiliently, out loud.

    intake (Word + Excel) -> dedupe -> screen (map) -> licence lookups ->
    transaction analysis -> consolidate -> Reasoning/Critic/Review (reduce) -> package.

Every stage prints what it is doing and what it got (so you watch it live in the
terminal and see exactly where anything goes wrong), and every stage is wrapped: a
failure is recorded and the run continues (fail-closed to human), so nothing gets
'stuck'. A REVIEW manifest is written alongside the package listing what was extracted
and anything uncertain — nothing is dropped silently.

Everything runs locally. No Service Bus / Blob / Table (that is the deployment shell).
"""
from __future__ import annotations
import asyncio
import csv
from decimal import Decimal
import os
import re
import sys
import time
from collections import Counter
from datetime import datetime

# cannabis-business name hints -> run the licence check even without an Ltd/Inc suffix
_CANNABIS_KW = re.compile(r"cannabis|\bcanna\b|weed|\bTHC\b|\bCBD\b|growers?|botanic|extract|"
                          r"\bbud\b|\bbuds\b|hemp|dispensary|herbal|\bleaf\b|flower", re.I)

from .appconfig import CFG
from .models import Counterparty, EddDossier, MemberAssessment, Recommendation
from .intake import word_parser
from .intake.word_parser import ExtractionUncertain
from .intake.excel_cleaner import (clean_directory, clean_workbook, counterparty_rollup,
                                   normalize_counterparties, normalize_types)
from .intake.ingest import ingest_file
from .intake.exploded_reader import is_exploded, read_exploded, ExplodedMeta
from .analysis.typologies import screen as screen_typologies, extraction_coverage
from .analysis.transactions import analyze, load_rules
from .lookups.registry_router import RegistryRouter
from .screening.criminal_manual import criminal_check
from .agents.map_screen import screen_all
from .agents.member_chain import assess
from .agents import decision_gate
from .output.package_builder import build
from .output import audit
from . import validation

_QUIET = os.getenv("EDD_QUIET", "").lower() in ("1", "true", "yes")
_N = 9  # number of narrated steps


def _say(line: str = "") -> None:
    if not _QUIET:
        print(line, flush=True)


def _step(i: int, title: str) -> None:
    _say(f"\n▶ [{i}/{_N}] {title}")


def _ok(line: str) -> None:
    _say(f"    ✓ {line}")


def _info(line: str) -> None:
    _say(f"    • {line}")


def _warn(line: str) -> None:
    _say(f"    ⚠ {line}")


def _rule(ch: str = "=") -> None:
    _say(ch * 70)


def _is_clean_workbook(path: str) -> bool:
    """A tidy named-column extract (Date/Type/Amount header), not a raw bank export."""
    try:
        from openpyxl import load_workbook
        wb = load_workbook(path, read_only=True, data_only=True)
        hdr = [str(c).strip().lower() if c is not None else ""
               for c in next(wb.worksheets[0].iter_rows(values_only=True), [])]
        wb.close()
        return "amount" in hdr and "date" in hdr and "type" in hdr
    except Exception:
        return False


def _load_txns(txn_path: str):
    """Returns (txns, ingest_meta, warnings). Raw exports — any format — go through the
    format-adaptive ingestion (map columns → normalize → reconcile). A directory of
    legacy per-account .tsv sheets or a tidy named-column workbook use the originals.
    A clean workbook that yields NO rows (e.g. every tab skipped) falls back to the hardened
    ingest path rather than silently returning zero transactions."""
    if os.path.isdir(txn_path):
        # The legacy per-account .tsv directory reader has lighter hardening than the .xlsx/ingest
        # path (locale-ambiguity + encoding). Gate it so the production flow can't hit it by
        # accident; a developer opts in explicitly with EDD_ALLOW_TSV_DIR=1.
        if os.getenv("EDD_ALLOW_TSV_DIR") not in ("1", "true", "True"):
            raise ValueError(
                f"'{txn_path}' is a directory (legacy .tsv path). Pass the .xlsx export instead, "
                f"or set EDD_ALLOW_TSV_DIR=1 to use the legacy reader deliberately.")
        return clean_directory(txn_path), None, ["legacy .tsv directory reader used (EDD_ALLOW_TSV_DIR) "
                                                 "— lighter hardening than the .xlsx path; verify totals"]
    if txn_path.lower().endswith((".xlsx", ".xlsm")) and is_exploded(txn_path):
        # Real Example Credit Union exports arrive EXPLODED: one type-code header row per
        # transaction, blank-key continuation rows carrying its free text, and PDF page
        # furniture interleaved. The exploded reader reassembles those multi-row records into
        # CleanTxn and runs the three completeness gates (row conservation, re-anchored
        # running-balance reconciliation, aggregate conservation), surfacing every return /
        # reversal / hidden-fee break as a flagged exception rather than silently fixing it.
        # Folded "clean" workbooks and the heuristic ingest path below are untouched.
        ex = read_exploded(txn_path)
        return ex["txns"], ExplodedMeta(ex["reports"]), []
    if txn_path.lower().endswith((".xlsx", ".xlsm")) and _is_clean_workbook(txn_path):
        txns, w = clean_workbook(txn_path)
        if not txns:                              # nothing parsed — don't drop to []; use the robust path
            meta = ingest_file(txn_path)
            return meta.txns, meta, w + ["clean_workbook produced 0 transactions — fell back to ingest.normalize"]
        return txns, None, w
    meta = ingest_file(txn_path)
    return meta.txns, meta, []


def _write_manifest(out_dir, case, entity, parties, counterparties, quar, warnings, ingest_meta=None):
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"REVIEW-{case or 'case'}.md")
    lines = [f"# EDD run review — {entity or '(entity not found)'} (case {case or 'N/A'})", ""]
    if warnings:
        lines += ["## ⚠ Needs attention (confirm before relying on the package)"]
        lines += [f"- {w}" for w in warnings] + [""]
    lines += ["## Parties extracted (confirm the list is complete & correct)"]
    lines += [f"- {p.name}  ({p.title or p.role.value}{', ' + p.ownership if p.ownership else ''})"
              for p in parties] or ["- (none)"]
    lines += ["", "## Key counterparties screened for licence"]
    lines += [f"- {c.name}  [{c.kind}]  credit ${c.total_credit:,.0f} / debit ${c.total_debit:,.0f}"
              for c in counterparties] or ["- (none)"]
    lines += ["", "## Transaction data quality (quarantine — nothing dropped)"]
    lines += [f"- {k}: {v}" for k, v in quar.items()]
    if ingest_meta is not None:
        # every row the ingester skipped, with the reason it was skipped (no silent loss)
        if ingest_meta.quarantine:
            lines += ["", "### Rows quarantined by the ingester (NOT counted — review each)"]
            lines += [f"- row {q['row']}: {q['reason']}  `{q.get('raw','')}`" for q in ingest_meta.quarantine]
        # kept rows whose amount parse relied on a locale/format guess -> confirm the value
        if ingest_meta.ambiguous:
            lines += ["", "### Amounts flagged ambiguous (KEPT but confirm — reconciliation cannot catch a uniform locale misparse)"]
            lines += [f"- row {q['row']}: {q['reason']}  `{q.get('raw','')}`" for q in ingest_meta.ambiguous]
        if not ingest_meta.quarantine and not ingest_meta.ambiguous:
            lines += ["", "_Ingester: every row parsed cleanly; no quarantine, no ambiguous amounts._"]
    open(path, "w", encoding="utf-8").write("\n".join(lines))
    return path


def _adverse_search_string():
    """The exact Google String applied to each name (for the report's transparency line)."""
    try:
        from .screening.adverse_media import SEARCH_KEYWORDS
        return f'"<name>" and ({SEARCH_KEYWORDS})'
    except Exception:
        return ""


def _slug(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", (s or "name")).strip("-")[:40] or "name"


def _capture_evidence(entity_name, findings, name_results, out_dir,
                      licence_results=None, registry_sizes=None):
    """Build the screening-evidence images and capture the member's business website.
      * search_shots[name]    — a 'search results' screenshot rendered OFFLINE from the real
                                hits (title/url/snippet) — the analyst's Google screenshot,
                                without scraping Google (which blocks bots).
      * sanctions_shots[name] — a 'watchlist lookup' screenshot (lists checked + CLEAR/HIT).
      * registry_shots[name]  — a 'licence & registry lookup' screenshot: list searched, size,
                                the name forms searched by, and the ACTIVE match or not-found+RFI.
      * business_shot         — the member's own website (needs the network).
    Fully graceful: missing browser -> empty dicts, the report keeps its text tables.
    Returns (search_shots, sanctions_shots, registry_shots, business_url, business_shot)."""
    search_shots: dict[str, str] = {}
    sanctions_shots: dict[str, str] = {}
    registry_shots: dict[str, str] = {}
    business_url = business_shot = None
    business_http_status = None
    try:
        from .screening import screenshots
        from .output import evidence_image
        from .lookups import name_match
    except Exception as e:
        _info(f"evidence: module unavailable ({e}) — report keeps its text tables")
        return (search_shots, sanctions_shots, registry_shots, business_url, business_shot,
                business_http_status)
    shots_dir = os.path.join(out_dir, "shots")
    made = 0
    for f in findings:                        # offline-rendered evidence images (no network)
        ap = os.path.join(shots_dir, f"search-{_slug(f.name)}.png")
        if evidence_image.adverse_media_image(f.name, f.query, name_results.get(f.name, []), ap):
            search_shots[f.name] = ap; made += 1
        sp = os.path.join(shots_dir, f"sanctions-{_slug(f.name)}.png")
        # pass the readiness flags so a list that did NOT load renders "NOT SCREENED",
        # never a green CLEAR under the amber table row (same fail-closed rule as the table)
        if evidence_image.sanctions_image(f.name, not f.sanctions_hit, not f.pep_hit,
                                          f.pep_matches, sp,
                                          sanctions_ready=getattr(f, "sanctions_screened", True),
                                          pep_ready=getattr(f, "pep_screened", True)):
            sanctions_shots[f.name] = sp; made += 1
    _info(f"evidence images rendered: {made} (search + watchlist, per name)")
    # licence/registry lookup evidence — one image per checked party (entity + cannabis cps)
    registry_sizes = registry_sizes or {}
    seen_reg = set()
    for lr in (licence_results or []):
        key = (lr.registry, (lr.matched_name or lr.counterparty).lower())
        if key in seen_reg:
            continue
        seen_reg.add(key)
        size = registry_sizes.get(lr.registry)
        if size is None:                       # combined key -> sum the parts we know
            size = sum(registry_sizes.get(k, 0) for k in str(lr.registry).split("/")) or None
        rp = os.path.join(shots_dir, f"registry-{_slug(lr.counterparty)}.png")
        if evidence_image.registry_image(lr.counterparty, lr.registry, lr.status,
                                         lr.matched_name, lr.licence_id,
                                         name_match.forms(lr.counterparty), size, rp):
            registry_shots[lr.counterparty] = rp
    if registry_shots:
        _info(f"registry lookup images rendered: {len(registry_shots)}")
    if screenshots.available():               # the member's own business website (needs network)
        try:
            from .screening.adverse_media import get_search
            raw = getattr(get_search(), "_one", None)   # raw SERP query (no adverse keywords)
            if callable(raw):
                def _sf(q):
                    return [(h.get("link") or h.get("url") or "")
                            for h in (raw(q) or []) if (h.get("link") or h.get("url"))]
                business_url = screenshots.find_business_website(entity_name, _sf)
                if business_url:
                    bp = os.path.join(shots_dir, "business-website.png")
                    cap = screenshots.capture(business_url, bp, full_page=True)
                    if cap:
                        business_shot = bp
                        business_http_status = cap.get("status")
                        if business_http_status and business_http_status >= 400:
                            _info(f"evidence: business website returned HTTP {business_http_status} "
                                  f"— capture kept as evidence of an unreachable site — {business_url}")
                        else:
                            _info(f"evidence: business website captured — {business_url}")
                    else:
                        _info(f"evidence: business website found but capture failed — {business_url}")
                else:
                    _info("evidence: no business website found in search results")
        except Exception as e:
            _info(f"evidence: business-website step error ({e})")
    return (search_shots, sanctions_shots, registry_shots, business_url, business_shot,
            business_http_status)


def _kyc_blocks(word_path, limit=120):
    """Ordered content of the uploaded KYC doc — paragraphs AND tables, in document
    order — so the package can reproduce the submitted first page faithfully."""
    try:
        from docx import Document as _D
        from docx.table import Table
        from docx.text.paragraph import Paragraph
        from docx.oxml.ns import qn
        d = _D(word_path)
        blocks = []
        for child in d.element.body.iterchildren():
            if child.tag == qn("w:p"):
                p = Paragraph(child, d)
                txt = p.text.strip()
                style = p.style.name if p.style else ""
                if txt or "Heading" in style or "Title" in style:
                    blocks.append({"t": "p", "text": txt, "style": style})
            elif child.tag == qn("w:tbl"):
                tb = Table(child, d)
                rows = [[c.text.strip() for c in r.cells] for r in tb.rows]
                blocks.append({"t": "table", "rows": rows})
            if len(blocks) >= limit:
                break
        return blocks
    except Exception:
        return []


def _write_csvs(out_dir, case, roll, kinds, flags):
    """Excel-ready detail exports so an analyst can pull the data straight out."""
    os.makedirs(out_dir, exist_ok=True)
    cp_path = os.path.join(out_dir, f"EDD-{case or 'case'}-counterparties.csv")
    with open(cp_path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["counterparty", "kind", "txn_count", "total_credit", "total_debit", "total_other"])
        for n, e in sorted(roll.items(), key=lambda kv: -(kv[1]["credit"] + kv[1]["debit"] + kv[1].get("other", 0))):
            w.writerow([n, kinds.get(n, "customer"), e["n"], round(e["credit"], 2),
                        round(e["debit"], 2), round(e.get("other", 0), 2)])
    fl_path = os.path.join(out_dir, f"EDD-{case or 'case'}-flags.csv")
    with open(fl_path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["rule", "account", "amount", "date", "description"])
        for fl in flags:
            w.writerow([fl.rule_id, fl.account, fl.amount, fl.date, fl.description])
    return cp_path, fl_path


async def run(word_path: str, txn_path: str, out_dir: str = "./out") -> dict:
    warnings: list[str] = []
    case_number = entity_name = ""
    parties = []
    txns = []
    t0 = time.perf_counter()
    t_screen = t_reduce = 0.0
    kinds: dict[str, str] = {}

    _rule()
    _say("  EDD PIPELINE  ·  local run")
    _rule()

    # 1  read the source folder
    _step(1, "Reading the source documents")
    if word_path == txn_path:
        _info(f"Single workbook (KYC + transactions in one file): {txn_path}")
    else:
        _info(f"KYC document : {word_path}")
        _info(f"Transactions : {txn_path}")
    if not os.path.exists(word_path):
        _warn("Word document not found at that path.")
    if not os.path.exists(txn_path):
        _warn("Transaction file/folder not found at that path.")

    # 2  Adaptive KYC intake — Word doc OR a typed KYC sheet OR a SCREENSHOT (vision) in the
    #    workbook. The resolver normalises all three to the one Party contract + attributes, so the
    #    rest of the pipeline is unchanged regardless of how the KYC was delivered.
    _step(2, "Resolving the KYC (adaptive: Word / Excel sheet / screenshot)")
    from .intake.kyc_resolver import resolve as resolve_kyc
    from .config import settings as _kyc_settings
    kyc_business_type, kyc_licence_asserted = "", True
    client_type, province = "", ""
    try:
        rk = await resolve_kyc(word_path, txn_path, out_dir=out_dir,
                               enable_vision=(_kyc_settings.auth_mode() != "none"))
        case_number, entity_name, parties = rk.case_number, rk.entity_name, rk.parties
        client_type, province = rk.client_type, rk.province
        kyc_business_type, kyc_licence_asserted = rk.business_type, rk.licence_asserted
        for w in rk.warnings:
            _warn(w)
            warnings.append(w)
        _ok(f"KYC source: {rk.source}   entity: {entity_name or '(not found)'}   "
            f"case: {case_number or '(not found)'}")
        _ok(f"{len([p for p in parties if p.role.value != 'entity'])} parties   "
            f"client type: {client_type}   province: {province}")
        for p in parties:
            if p.role.value != "entity":
                _info(f"{p.name} — {p.title or p.role.value}"
                      f"{' (' + p.ownership + ')' if p.ownership else ''}")
    except Exception as e:
        _warn(f"KYC resolution failed: {e}")
        warnings.append(f"KYC resolution failed: {e}")
    if not client_type:
        client_type, province = "cannabis", CFG.default_province   # safe default: run the checks
    warnings += validation.validate_parties(parties, case_number, entity_name)

    # 3  raw export -> mapped, normalized, reconciled transactions
    _step(3, "Ingesting the transactions (map → normalize → reconcile)")
    ingest_meta = None
    accts, uncaptured_sheets, intake_complete = [], [], True
    try:
        if (CFG.feature("adaptive_intake") and os.path.isfile(txn_path)
                and txn_path.lower().endswith((".xlsx", ".xlsm"))):
            # Adaptive intake: deterministic readers FIRST per sheet; the layout-mapping agent is the
            # fallback only for a sheet no deterministic reader recognises. Agent returns STRUCTURE,
            # code extracts the numbers, the reconcile gate validates — fail-closed on an unverifiable
            # sheet. A workbook whose every sheet parses deterministically never calls the model.
            from .config import settings as _settings
            from .intake.adaptive_reader import read_workbook
            txns, ingest_meta = await read_workbook(
                txn_path, out_dir=out_dir, case=case_number,
                enable_llm=(_settings.auth_mode() != "none"))
            load_warnings = []                    # meta.warnings carries them (iterated below)
        else:
            txns, ingest_meta, load_warnings = _load_txns(txn_path)
        for w in load_warnings:                   # skipped tabs / fallback notes — surface, never silent
            _warn(w)
            warnings.append(w)
        # Account count comes from the SOURCE census (every transaction sheet), NOT from the rows
        # that happened to parse — so a sheet that captured nothing can never silently shrink the
        # account set and be presented as complete.
        source_sheets = getattr(ingest_meta, "transaction_sheets", None) or sorted({t.sheet for t in txns})
        accts = sorted(set(source_sheets))
        uncaptured_sheets = list(getattr(ingest_meta, "uncaptured_sheets", []) or [])
        intake_complete = getattr(ingest_meta, "intake_complete", True)
        _ok(f"{len(txns)} transactions across {len(accts)} source account(s): {', '.join(accts) or '-'}")
        if not intake_complete:
            _warn(f"INTAKE INCOMPLETE — {len(uncaptured_sheets)} transaction sheet(s) not captured: "
                  f"{', '.join(uncaptured_sheets)}")
        if ingest_meta is not None:
            _info(f"column map {ingest_meta.colmap.summary()}")
            _info(f"reconciliation — {ingest_meta.recon.summary()}")
            for w in ingest_meta.warnings:
                _warn(w)
                warnings.append(w)
            if ingest_meta.recon.status == "not_checkable" and intake_complete:
                # a FORMAT limitation (no running-balance column in the source), NOT missing data —
                # but ONLY assert completeness when the census + row-conservation actually passed
                # (intake_complete). Never claim "complete data" over a dropped/failed sheet.
                warnings.append("Note: some tab(s) carry no running-balance column in the source, so the "
                                "totals could not be machine-reconciled against a printed balance. Every "
                                "captured transaction passed row-conservation (0 lost / 0 fabricated on the "
                                "captured sheets); spot-check the totals if desired.")
            elif ingest_meta.recon.status != "reconciled":
                warnings.append(f"Transaction balance {ingest_meta.recon.status}: a running balance was "
                                "present but did not fully tie out — analyst to verify the totals before sign-off.")
    except Exception as e:
        _warn(f"transaction ingestion failed: {e}")
        warnings.append(f"Transaction ingestion failed: {e}")
    quar = validation.txn_quarantine(txns)
    _info(f"data quality — no date: {quar['no_date']}, no amount: {quar['no_amount']}, "
          f"unknown type: {quar['unknown_type']}")
    if quar["no_amount"]:
        warnings.append(f"{quar['no_amount']} transactions have no recoverable amount "
                        f"(likely the CHQ0 export gap — get the intact .xlsx).")

    # 4  counterparties + REGISTRY-DECIDES classification
    _step(4, "Rolling up counterparties & classifying (registry decides)")
    party_names = [p.name for p in parties if p.role.value != "entity"]
    # Clean counterparty names + strip third-party PII from every txn BEFORE anything consumes them
    # (rollup, typologies, flags table, and the model narrative) — so raw ATM/branch memos, other
    # members' account numbers and authorizer names never reach the report or the model.
    normalize_counterparties(txns, party_names, entity_name)
    normalize_types(txns)        # map any bank's type codes -> canonical, so the flag layer is bank-agnostic
    roll = counterparty_rollup(txns, party_names, entity_name)   # merges fragments, tags utilities/own-stores
    router = RegistryRouter(province)
    registry_sizes = router.sizes
    # The licence & registry check runs for CANNABIS clients only. For a
    # non-cannabis high-risk client it is skipped entirely — counterparties are still rolled up
    # and classified as customer/vendor, but no registry lookups run.
    run_licence = (client_type == "cannabis")
    cannabis, others, licence_results = [], [], []
    entity_licence_status = ""       # the entity's OWN registry result (fail-closed input for the gate)
    try:
        if run_licence and entity_name:
            # ALL of the entity's licences — a multi-store retailer holds one per store (same legal
            # name, different licence id/location). Surfacing every one matches the analyst, who lists
            # each store's licence + expiry.
            entity_lrs = router.check_entity_all(entity_name, kyc_business_type)
            licence_results.extend(entity_lrs)
            # the entity is 'active' if ANY of its store licences is active; else the best status seen.
            if any(lr.status == "active" for lr in entity_lrs):
                entity_licence_status = "active"
            elif entity_lrs:
                entity_licence_status = entity_lrs[0].status
            if len(entity_lrs) > 1:
                _ok(f"entity licences found: {len(entity_lrs)} "
                    f"({', '.join(lr.licence_id for lr in entity_lrs if lr.licence_id)})")
    except Exception as e:
        _warn(f"entity licence check failed: {e}")
        warnings.append(f"Entity licence check failed: {e}")
    for n, e in roll.items():
        cp = Counterparty(name=n, txn_count=e["n"], total_credit=e["credit"], total_debit=e["debit"],
                          total_other=e.get("other", Decimal("0")))
        if cp.total_other:        # unknown-direction money must be seen, not silently excluded
            warnings.append(f"Counterparty '{n}' has ${cp.total_other:,.0f} in unknown-direction "
                            f"transactions — direction undetermined; analyst to review.")
        hint = e.get("kind_hint", "")
        if hint == "cash":                                      # ATM / cash deposit channel
            cp.kind = "cash deposit"
            others.append(cp)
            kinds[n] = cp.kind
            continue
        if hint in ("related_party", "institution", "self"):    # owner, tax/utility, or own store
            cp.kind = hint
            others.append(cp)
            kinds[n] = hint
            continue
        # Licence check (cannabis clients only) runs on: company-suffix names, cannabis-keyword
        # names, OR any payee (money out) — a cannabis supplier like "Dunn Cannabis" has no suffix.
        if (run_licence and (validation.looks_like_company(n) or _CANNABIS_KW.search(n)
                             or cp.total_debit > cp.total_credit)):
            lr = router.check_name(n)                      # both registries: HC + the province's retail
            if lr.status != "not_found":
                cp.kind = ("cannabis_supplier" if lr.registry == "health_canada"
                           else "cannabis_retailer")
                licence_results.append(lr)
                cannabis.append(cp)
                kinds[n] = cp.kind
                continue
        # classify by money DIRECTION: mostly money in = customer/payer, mostly out = vendor/payee.
        cp.kind = "customer" if cp.total_credit >= cp.total_debit else "vendor"
        others.append(cp)
        kinds[n] = cp.kind
    top = sorted(others, key=lambda c: -(c.total_credit + c.total_debit + c.total_other))[:CFG.licence_check_top_n]
    key_counterparties = cannabis + top
    related = [c for c in others if c.kind == "related_party"]
    if not run_licence:
        _info(f"non-cannabis client ({client_type}) — licence/registry check skipped")
    _ok(f"{len(roll)} distinct counterparties — {len(cannabis)} cannabis supplier(s) matched, "
        f"{len(related)} related-party, top {len(top)} others kept")
    if related:
        _warn(f"related-party flows present ({len(related)}): "
              + ", ".join(c.name for c in related[:6]))

    # 5  licence & registry lookups
    _step(5, f"Licence & registry lookups (Health Canada / {router.provincial.registry_key})")
    for lr in licence_results:
        _info(f"{lr.counterparty} — {lr.registry}: {lr.status}")
    if not licence_results:
        _info("(no registry matches)" if run_licence else "(skipped — non-cannabis client)")

    # 6  per-name screening (map) — fail-closed if the model is unavailable
    _step(6, "Screening each name — adverse media + sanctions [MAP]")
    findings = []
    name_results: dict = {}
    _t = time.perf_counter()
    try:
        findings, name_results = await screen_all(parties, out_dir=out_dir, case=case_number)
        _ok(f"{len(findings)} name(s) screened")
        for f in findings:
            _info(f"{f.name}: {f.decision.value}"
                  f"{'  (SANCTIONS HIT)' if f.sanctions_hit else ''}")
    except Exception as e:
        _warn(f"screening agent unavailable — routed to human: {e}")
        warnings.append(f"Screening (agent) failed — routed to human: {e}")
    t_screen = time.perf_counter() - _t
    _info(f"screening took {t_screen:.1f}s")

    # 7  deterministic transaction analysis (B0 rule flags) + B1–B9 typology screening
    _step(7, "Deterministic transaction analysis (categorize + flag + typologies)")
    rules = load_rules()
    typ_indicators = []
    cp_coverage = extraction_coverage(txns)
    try:
        ta = analyze(txns, rules, party_names, entity_name)
        _ok(f"{len(ta['flags'])} B0 flag(s) across {len(ta['activity'])} account(s)")
        # Understand WHAT each counterparty is (semantic resolver touchpoint) BEFORE the typology gate,
        # so ordinary business flow (POS processor, payroll, wholesaler, utilities, own-account sweeps)
        # is marked 'explained' at source rather than over-flagged as external/unknown. Judgment only —
        # it sets no number and cannot clear the recommendation; fail-closed on the unknown.
        from .agents.counterparty_resolver import resolve as resolve_counterparties
        from .config import settings as _settings
        resolutions = {}
        try:
            resolutions = await resolve_counterparties(
                roll, nature_of_business=(kyc_business_type or client_type), client_type=client_type,
                party_names=party_names, entity_name=entity_name, out_dir=out_dir, case=case_number,
                enable_llm=(_settings.auth_mode() != "none"))
            _ok(f"counterparty understanding: {sum(1 for r in resolutions.values() if r.expected_for_business)}"
                f"/{len(roll)} resolved as expected for the business")
        except Exception as e:
            _info(f"counterparty resolver skipped: {e}")
        # B1–B9 typology indicators — REVIEW CONTEXT (explain-away gated), never verdict drivers.
        # B6 profile-mismatch needs the REAL KYC nature-of-business, not the coarse client_type.
        typ = screen_typologies(txns, parties, findings, rules,
                                client_type=client_type, business_type=(kyc_business_type or client_type),
                                entity_name=entity_name, resolutions=resolutions)
        typ_indicators = typ["indicators"]
        ta["flags"].extend(typ["flags"])          # B-level per-row flags join the flags table + CSV
        from collections import Counter as _C
        by_rule = _C(fl.rule_id for fl in ta["flags"])
        for rid, n in by_rule.items():
            _info(f"{rid}: {n}")
        _rev = sum(1 for i in typ_indicators if i.status == "review")
        _ok(f"{len(typ_indicators)} typology indicator(s): {_rev} to review, "
            f"{len(typ_indicators) - _rev} explained (context) · counterparty coverage {cp_coverage:.0%}")
    except Exception as e:
        _warn(f"transaction analysis failed: {e}")
        warnings.append(f"Transaction analysis failed: {e}")
        ta = {"activity": [], "flags": []}

    recon_status = ingest_meta.recon.status if ingest_meta is not None else ""
    recon_note = ingest_meta.recon.summary() if ingest_meta is not None else ""
    if cp_coverage < 0.70:
        warnings.append(f"Counterparty extraction coverage {cp_coverage:.0%} below 70% — related-party / "
                        f"concentration / screening tie-in can't be fully assessed; routed to human review.")

    # ledger completeness — the fraction of rows with no recoverable amount (fail-closed gate input)
    missing_amount_frac = round(quar["no_amount"] / quar["total"], 4) if quar.get("total") else 0.0
    if missing_amount_frac >= 0.20:
        warnings.append(f"{missing_amount_frac:.0%} of transactions have no recoverable amount — the "
                        f"dollar picture is materially incomplete; routed to human review (get the intact export).")
    # cannabis licence-verification fail-closed input: only meaningful for cannabis clients whose
    # OWN registry check found nothing — then the KYC assertion (from the resolver) decides clear-vs-RFI.
    if run_licence and entity_licence_status == "not_found" and not kyc_licence_asserted:
        warnings.append("Cannabis entity licence not found in any registry and not asserted in the "
                        "KYC — confirm the BC LCRB / Health Canada licence before clearing.")

    # SoF / SoW / BO — deterministic EDD review context (never raises the floor; over-flagging guard
    # intact). BO structures the declared owners + screening + whether they transact (B3 link); SoF
    # is the inflow composition + business-type consistency for THIS review period; SoW is surfaced
    # from the KYC or flagged as an RFI (not derivable from 6 months of transactions).
    beneficial_owners, sof, sow_note = [], None, ""
    sof_bo_rfi: list[str] = []
    try:
        from .analysis import sof_bo
        biz_type = kyc_business_type or client_type   # from the adaptive KYC resolver (any source)
        sof = sof_bo.source_of_funds(txns, roll, party_names, entity_name, biz_type, client_type)
        from .analysis.economic_roles import transfer_breakdown as _tb
        txn_transfer_breakdown = _tb(txns, party_names=party_names, entity_name=entity_name)
        beneficial_owners, bo_rfi = sof_bo.beneficial_ownership(parties, findings, roll, party_names, entity_name)
        sow_note, sow_rfi = sof_bo.source_of_wealth_note(word_parser.kv_fields(word_path))
        sof_bo_rfi = bo_rfi + sow_rfi
        _ok(f"SoF: {sof.status} ({len(sof.channels)} inflow channels) · "
            f"BO: {len(beneficial_owners)} owner(s) · SoW: {'declared' if sow_note else 'RFI (not documented)'}")
        if sof.status == "review":
            for r in sof.reasons:
                _warn(f"SoF review: {r}")
    except Exception as e:
        _warn(f"SoF/SoW/BO analysis skipped: {e}")

    # figure-verification (how the totals were PROVEN, or the precise gap) — attach the per-account
    # verdict to each AccountActivity so it renders next to that account's totals, and the file-level
    # roll-up to the dossier so the decision gate can floor the cumulative-column withhold.
    sheet_verifs = getattr(ingest_meta, "sheet_verifications", {}) or {}
    for _aa in ta["activity"]:
        if _aa.account in sheet_verifs:
            _aa.verification = sheet_verifs[_aa.account]
    file_verification = getattr(ingest_meta, "verification", None)

    dossier = EddDossier(
        case_number=case_number, entity_name=entity_name, parties=parties,
        counterparties=key_counterparties, name_findings=findings,
        licence_results=licence_results, account_activity=ta["activity"], txn_flags=ta["flags"],
        typologies=typ_indicators, recon_status=recon_status, recon_note=recon_note,
        verification=file_verification,
        cp_coverage=cp_coverage, missing_amount_frac=missing_amount_frac,
        intake_complete=intake_complete, uncaptured_sheets=uncaptured_sheets,
        client_type=client_type, entity_licence_status=entity_licence_status,
        kyc_licence_asserted=kyc_licence_asserted,
        beneficial_ownership=beneficial_owners, source_of_funds=sof, source_of_wealth_note=sow_note,
    )

    # 7b  LLM explain-away judge (4th touchpoint) — additive-only refinement of the B1–B9 review/
    #     explained status. It can ESCALATE explained→review, never downgrade/clear; it sets no
    #     number and no recommendation. Pseudonymised inputs, WORM-logged, fail-closed (on any
    #     error the deterministic statuses stand).
    if typ_indicators and CFG.feature("llm_explain_away"):
        try:
            from .agents.explain_away import judge as explain_away_judge
            from .privacy import pseudonymize as _pii
            _map = _pii.build_mapping(dossier) if CFG.feature("pseudonymize_before_llm") else {}
            _scrub = (lambda t: _pii.scrub_json(t or "", _map)) if _map else None
            screening_clean = not any(
                getattr(f, "sanctions_hit", False) or getattr(f, "pep_hit", False)
                or getattr(getattr(f, "decision", None), "value", "") == "true_match"
                for f in findings)
            before = {i.code: i.status for i in dossier.typologies}
            dossier.typologies = await explain_away_judge(
                dossier.typologies, business_profile=(kyc_business_type or client_type),
                screening_clean=screening_clean,
                scrub=_scrub, out_dir=out_dir, case=case_number)
            esc = [i.code for i in dossier.typologies if before.get(i.code) == "explained" and i.status == "review"]
            if esc:
                _info(f"explain-away judge escalated to review: {', '.join(esc)}")
        except Exception as e:
            _info(f"explain-away judge skipped (deterministic statuses kept): {e}")

    # 8  reduce — fail-closed to a 'needs human review' assessment
    _step(8, "Member-level Reasoning → Critic → Review [REDUCE]")
    _t = time.perf_counter()
    try:
        assessment = await assess(dossier, out_dir=out_dir)
        _ok(f"recommendation: {assessment.recommendation}")
    except Exception as e:
        _warn(f"assessment agent unavailable — package marked for human review: {e}")
        warnings.append(f"Assessment (agent) failed — package marked for human review: {e}")
        assessment = MemberAssessment(case_number=case_number, recommendation="NEEDS HUMAN REVIEW",
                                      rationale=["Automated assessment unavailable; see warnings."])
    # deterministic floor — also covers the fallback path (idempotent for the normal path)
    assessment = decision_gate.apply(dossier, assessment)

    # Deterministic STANDING RFI items — guaranteed in the package regardless of what the LLM wrote,
    # matching standard EDD practice where licence-currency + data-completeness follow-ups
    # accompany the recommendation (the human Acme-Cannabis EDD's RFIs were exactly licence-currency
    # items: "municipal/provincial licences expired / missing"). We can confirm a licence EXISTS and
    # is active in the registry, but our snapshots carry no expiry and no municipal permits, so
    # currency is a human/SharePoint step — surfaced here, never silently assumed.
    # Two kinds of follow-up, kept DISTINCT so N/A-with-routine-checklist never looks like an
    # escalation: STANDING = routine items asked of most members (licence currency, SoW, spot-checks)
    # — they do NOT change the recommendation; BLOCKING = tied to a floor reason, the specific thing
    # to resolve before a clear. Blocking items are merged into the gate's RFI list; standing items
    # render separately under their own heading.
    standing_rfi, blocking_rfi = [], []
    if run_licence and any(getattr(lr, "status", "") == "active" for lr in licence_results):
        standing_rfi.append(
            "Confirm each cannabis licence is CURRENT / not expired, per store: the registries verify "
            "existence and active status but NOT expiry dates or municipal permits — check the internal "
            "licence records / SharePoint (provincial + municipal) and raise an RFI for any lapsed one.")
    # Honesty guard: if no registry data is loaded for this member's province/type, the automated
    # licence check could not actually verify anything — say so, never imply a licence was checked.
    if run_licence:
        _prov_reg = CFG.province_registry(province)
        _retail_n = registry_sizes.get(_prov_reg["key"], 0) if _prov_reg else 0
        _is_grower = any(k in (kyc_business_type or "").lower()
                         for k in ("process", "cultiv", "nursery"))
        _checkable = (registry_sizes.get("health_canada", 0) > 0) if _is_grower else (_retail_n > 0)
        if not _checkable:
            standing_rfi.append(
                f"Verify the cannabis licence manually: no licence-registry data is loaded for this "
                f"member's province/type ({province or 'unknown'}), so the automated registry check could "
                f"not confirm it — confirm the licence in the provincial registry / internal records.")
    if not intake_complete:       # BLOCKING — a whole account's activity is missing (floored above)
        blocking_rfi.append(
            f"Obtain a clean export of the transaction tab(s) that could not be captured "
            f"({', '.join(uncaptured_sheets) or 'see warnings'}) and re-run — the account set is "
            f"incomplete and the analysis cannot be relied on until every account is present.")
    if missing_amount_frac >= 0.20:   # BLOCKING — materially incomplete ledger (floored)
        blocking_rfi.append(
            f"Obtain the intact transactions export before final sign-off: {missing_amount_frac:.0%} of "
            f"rows have no recoverable amount, so the dollar totals cannot be relied on until the "
            f"complete ledger is re-run.")
    _recon = getattr(dossier, "recon_status", "")
    if _recon in ("unverified", "mixed"):   # BLOCKING — a material balance break floored the rec
        blocking_rfi.append(
            "Verify the transaction totals against the account statement(s): an account's activity could "
            "not be reconciled to its running balance (materially), so the parsed totals are uncertain — "
            "confirm them (and that no transactions are missing or duplicated) before sign-off.")
    elif _recon == "mostly_reconciled":      # STANDING — minor breaks (returns/fees); spot-check only
        standing_rfi.append(
            "Spot-check the transaction totals: most rows tie to the running balance; the few that do "
            "not are consistent with returns/reversals/fees (row-conservation confirms none were lost).")
    standing_rfi += sof_bo_rfi                    # BO-opacity + Source-of-Wealth RFI items
    # When the recommendation is N/A (clean deterministic floor) the model's own clarification items
    # are ADVISORY, not "action required to clear" — otherwise an N/A verdict would contradict a list
    # of blocking RFIs. Move them to the standing (optional follow-up) list.
    if str(assessment.recommendation) == str(Recommendation.n_a) and assessment.rfi:
        standing_rfi = list(assessment.rfi) + standing_rfi
        assessment.rfi = []
    # blocking items lead the gate's RFI list; standing items are kept separate (rendered on their own)
    for item in reversed(blocking_rfi):
        if item not in assessment.rfi:
            assessment.rfi.insert(0, item)
    assessment.rfi = [r for r in assessment.rfi if r not in standing_rfi]   # don't duplicate standing

    t_reduce = time.perf_counter() - _t
    _info(f"reasoning took {t_reduce:.1f}s")

    # 8b  capture supporting screenshots (business website + adverse-media source pages) if a
    #     browser is available — graceful no-op otherwise (links are kept in the report).
    search_shots, sanctions_shots, registry_shots, business_url, business_shot = {}, {}, {}, None, None
    business_http_status = None
    try:
        # Playwright's SYNC api refuses to run inside an asyncio loop (this run() is async),
        # so do the capture on a worker thread where there is no running loop.
        (search_shots, sanctions_shots, registry_shots, business_url, business_shot,
         business_http_status) = await asyncio.to_thread(
            _capture_evidence, entity_name, findings, name_results, out_dir,
            licence_results, registry_sizes)
        n = len(search_shots) + len(sanctions_shots) + len(registry_shots) + (1 if business_shot else 0)
        if n:
            _ok(f"captured {n} evidence image(s)")
    except Exception as e:
        _info(f"evidence capture skipped: {e}")

    # 9  build the package (+ CSVs + manifest)
    _step(9, "Building the EDD package")
    cp_csv, fl_csv = _write_csvs(out_dir, case_number, roll, kinds, ta["flags"])
    matched = len({(lr.registry, (lr.matched_name or lr.licence_id or lr.counterparty).lower())
                   for lr in licence_results})
    elapsed = round(time.perf_counter() - t0, 1)

    # review period (min/max transaction date)
    dates = sorted(t.date for t in txns if getattr(t, "date", ""))
    date_from, date_to = (dates[0], dates[-1]) if dates else ("", "")

    # counterparty mix + top-by-volume (joined with licence status)
    cp_kinds = dict(Counter(kinds.values()))
    lic_by_name = {}
    for lr in licence_results:
        for key in (lr.counterparty, lr.matched_name):
            if key:
                lic_by_name[key.lower()] = lr.status
    top_counterparties = [
        {"name": n, "kind": kinds.get(n, "customer"), "txn": e["n"],
         "credit": round(e["credit"], 2), "debit": round(e["debit"], 2),
         "other": round(e.get("other", 0), 2), "licence": lic_by_name.get(n.lower(), "")}
        for n, e in sorted(roll.items(),
                           key=lambda kv: -(kv[1]["credit"] + kv[1]["debit"] + kv[1].get("other", 0)))[:CFG.report_top_n]
    ]

    stats = {
        "client_type": client_type,
        "province": province,
        "parties": len([p for p in parties if p.role.value != "entity"]),
        "accounts": len(accts),                      # from the SOURCE census, not surviving rows
        "transactions": len(txns),
        "intake_complete": intake_complete,
        "uncaptured_sheets": uncaptured_sheets,
        "transfer_breakdown": locals().get("txn_transfer_breakdown") or {},
        "sheet_census": list(getattr(ingest_meta, "census", []) or []),
        "standing_rfi": standing_rfi,     # routine follow-ups — rendered apart from blocking RFIs
        "distinct_counterparties": len(roll),
        "counterparties_matched": matched,
        "cannabis_suppliers": len(cannabis),
        "flags": len(ta["flags"]),
        "elapsed_s": elapsed,
        "screen_s": round(t_screen, 1),
        "reduce_s": round(t_reduce, 1),
        # second-precision so a fresh run is always distinguishable from a stale/re-exported file
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "flags_csv": os.path.basename(fl_csv),
        "date_from": date_from,
        "date_to": date_to,
        "cp_kinds": cp_kinds,
        "top_counterparties": top_counterparties,
        "kyc_blocks": _kyc_blocks(word_path),
        "reproduce_kyc": CFG.feature("reproduce_kyc"),   # wire the flag (was read by the builder, never set)
        "search_string": _adverse_search_string(),
        "search_shots": search_shots,
        "sanctions_shots": sanctions_shots,
        "registry_shots": registry_shots,
        "business_url": business_url,
        "business_shot": business_shot,
        "business_http_status": business_http_status,
        "name_results": name_results,
    }
    # Guard the package build: a formatting error must NOT lose the manifest AND the audit trail
    # (which are the record that the review ran). Build failure -> warn + continue to both.
    try:
        package = build(dossier, assessment, out_dir, stats=stats)
    except Exception as e:  # noqa: BLE001
        package = ""
        _warn(f"package build failed: {e} — manifest + audit still written")
        warnings.append(f"EDD package build failed: {e} (manifest + audit were still written)")
    try:
        manifest = _write_manifest(out_dir, case_number, entity_name, parties, key_counterparties,
                                   quar, warnings, ingest_meta=ingest_meta)
    except Exception as e:  # noqa: BLE001 — a manifest write error must not skip the audit block below
        manifest = ""
        _warn(f"review manifest write failed: {e} — audit trail still written")
        warnings.append(f"Review manifest write failed: {e}")
    _ok(f"package : {package or '(build failed — see manifest)'}")
    _ok(f"review  : {manifest}")
    _ok(f"counterparties CSV: {cp_csv}")
    _ok(f"flags CSV         : {fl_csv}")

    # audit / explainability manifest — exactly what ran and where the LLM was used
    audit_path = ""
    if CFG.feature("write_audit"):
        try:
            criminal = criminal_check(entity_name or "member", province)
            rules_applied = sorted({fl.rule_id for fl in ta["flags"]})
            record = audit.build_record(
                case=case_number, entity=entity_name, client_type=client_type, province=province,
                parties=parties, findings=findings, licence_results=licence_results,
                flags=ta["flags"], assessment=assessment, stats=stats, registry_sizes=registry_sizes,
                pseudonymized=CFG.feature("pseudonymize_before_llm"), criminal=criminal,
                rules_applied=rules_applied, ingest_meta=ingest_meta, warnings=warnings)
            audit_path = audit.write_audit(out_dir, record)
            if audit_path:
                _ok(f"audit   : {audit_path}")
        except Exception as e:
            _info(f"audit manifest skipped: {e}")

    _say("")
    _rule("-")
    _say("  RUN STATS")
    _info(f"client type: {client_type} · province: {province} · "
          f"licence check: {'run' if run_licence else 'skipped (non-cannabis)'}")
    _info(f"review period: {date_from or '?'} to {date_to or '?'}")
    _info(f"parties {stats['parties']} · accounts {stats['accounts']} · "
          f"transactions {stats['transactions']:,}")
    _info(f"distinct counterparties {stats['distinct_counterparties']:,} "
          f"({', '.join(f'{v} {k}' for k, v in cp_kinds.items())}) · "
          f"registry matches {stats['counterparties_matched']} · "
          f"cannabis suppliers {stats['cannabis_suppliers']}")
    _info(f"transaction flags {stats['flags']:,}")
    _info(f"timing — screening {stats['screen_s']}s · reasoning {stats['reduce_s']}s · "
          f"total {stats['elapsed_s']}s")
    _rule("-")
    if warnings:
        _say(f"  DONE — with {len(warnings)} item(s) needing attention (see the review file).")
    else:
        _say("  DONE — clean run, 0 warnings.")
    _rule()

    return {"package": package, "review": manifest, "audit": audit_path, "warnings": warnings,
            "recommendation": str(assessment.recommendation)}


def run_sync(word_path: str, txn_path: str, out_dir: str = "./out") -> dict:
    return asyncio.run(run(word_path, txn_path, out_dir))
