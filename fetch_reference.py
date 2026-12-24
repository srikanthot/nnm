"""Download the REAL free screening + cannabis-licence lists into the reference folder.

Run this ONCE (and whenever you want to refresh) before the pipeline. It pulls:
  Sanctions (public-domain government sources):
    - OFAC SDN           -> <ref>/sanctions/ofac.csv
    - UN Consolidated    -> <ref>/sanctions/un.csv
    - Canada SEMA        -> <ref>/sanctions/sema.csv
  PEP (OpenSanctions, free for non-commercial use — production needs a licence):
    - OpenSanctions PEPs -> <ref>/pep/opensanctions_peps.csv
  Cannabis licences (free public government lists):
    - Health Canada licensed cultivators/processors/sellers -> <ref>/health_canada.csv
    - BC LCRB licensed cannabis retail stores               -> <ref>/bc_lcrb.csv

Each source is independent and fail-closed: if one URL/format fails, the script logs
it and still writes the others. The cannabis fetchers use openpyxl (BC xlsx) and
beautifulsoup4 (Health Canada HTML table) — both already in requirements.txt.

Defaults to ./data/reference, which is exactly where the pipeline reads (settings.reference_dir),
so a single run refreshes everything the pipeline uses.

Usage (Windows, from the repo root):
    py -3.12 fetch_reference.py
(or set REFERENCE_DIR=./some/other/dir first to write elsewhere)
"""
from __future__ import annotations
import csv
import hashlib
import io
import json
import os
import sys
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

REF = os.getenv("REFERENCE_DIR", "./data/reference")
SANCT = os.path.join(REF, "sanctions")
PEP = os.path.join(REF, "pep")
UA = {"User-Agent": "Mozilla/5.0 (EDD-POC reference fetch)"}
TIMEOUT = 120


def _get(url: str) -> bytes:
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return r.read()


def _get_first(urls: list[str]) -> bytes:
    last = None
    for u in urls:
        try:
            print(f"      fetching {u}")
            return _get(u)
        except Exception as e:  # noqa: BLE001
            last = e
            print(f"      ... failed: {e}")
    raise last or RuntimeError("no url")


def _write(path: str, names, source: str, min_rows: int = 50) -> int:
    """Atomic + row-floor write. Build a temp file; promote it only if it has at least
    `min_rows` rows, so a truncated/empty download can NEVER overwrite a good snapshot
    (audit: reference-data integrity / fail-open #1). Returns the row count written."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    seen, n = set(), 0
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        for nm in names:
            nm = (nm or "").strip()
            key = nm.lower()
            if len(nm) < 2 or key in seen:
                continue
            seen.add(key)
            w.writerow([nm, source])
            n += 1
    return _finalize(tmp, path, n, min_rows, "names")


def _finalize(tmp: str, path: str, n: int, min_rows: int, label: str) -> int:
    """Promote a temp snapshot to `path` only if it clears the row floor; else keep the old one."""
    if n >= min_rows:
        os.replace(tmp, path)                       # atomic promote
        _record_snapshot(path, n)                   # date + rows + sha256 for the audit trail
        print(f"    -> {path}  ({n:,} {label})")
    else:
        if os.path.exists(tmp):
            os.remove(tmp)
        kept = "kept existing snapshot" if os.path.exists(path) else "NO snapshot written"
        print(f"    !! REFUSED: {path} had only {n} rows (< floor {min_rows}) — {kept}")
    return n


def _record_snapshot(path: str, rows: int, ref_dir: str | None = None) -> None:
    """Record {relpath: {fetched_utc, rows, sha256}} in <ref>/_snapshots.json so the audit trail
    can state exactly which list VERSION a run used. Best-effort — never breaks a fetch."""
    ref_dir = ref_dir or REF
    try:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        manifest = os.path.join(ref_dir, "_snapshots.json")
        data = {}
        if os.path.exists(manifest):
            with open(manifest, encoding="utf-8") as f:
                data = json.load(f)
        data[os.path.relpath(path, ref_dir).replace("\\", "/")] = {
            "fetched_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "rows": rows, "sha256": h.hexdigest()}
        tmp = manifest + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, sort_keys=True)
        os.replace(tmp, manifest)
    except Exception as e:  # noqa: BLE001
        print(f"      (snapshot metadata not recorded for {path}: {e})")


# ---------------- OFAC SDN (CSV, no header, name in column 1) ----------------
def ofac():
    print("[1/4] OFAC SDN")
    data = _get_first([
        "https://sanctionslistservice.ofac.treas.gov/api/PublicationPreview/exports/SDN.CSV",
        "https://www.treasury.gov/ofac/downloads/sdn.csv",
    ])
    rows = csv.reader(io.StringIO(data.decode("utf-8", "replace")))
    names = []
    for r in rows:
        if len(r) > 1 and r[1] and r[1].strip() not in ("-0-", ""):
            names.append(r[1])
    _write(os.path.join(SANCT, "ofac.csv"), names, "OFAC-SDN", min_rows=1000)


# ---------------- UN Consolidated (XML: INDIVIDUAL + ENTITY) ----------------
def un():
    print("[2/4] UN Consolidated")
    data = _get_first(["https://scsanctions.un.org/resources/xml/en/consolidated.xml"])
    root = ET.fromstring(data)
    names = []
    for ind in root.iter("INDIVIDUAL"):
        parts = [ (ind.findtext(t) or "").strip()
                  for t in ("FIRST_NAME", "SECOND_NAME", "THIRD_NAME", "FOURTH_NAME") ]
        nm = " ".join(p for p in parts if p)
        if nm:
            names.append(nm)
    for ent in root.iter("ENTITY"):
        nm = (ent.findtext("FIRST_NAME") or "").strip()
        if nm:
            names.append(nm)
    _write(os.path.join(SANCT, "un.csv"), names, "UN-Consolidated", min_rows=100)


# ---------------- Canada SEMA (XML, defensive: collect name-ish fields) ------
def sema():
    print("[3/6] Canada SEMA (Consolidated Autonomous Sanctions)")
    data = _get_first([
        "https://www.international.gc.ca/world-monde/assets/office_docs/"
        "international_relations-relations_internationales/sanctions/sema-lmes.xml",
    ])
    root = ET.fromstring(data)
    names = []
    # Actual schema: <data-set><record> with bilingual tags LastName-NomDeFamille,
    # GivenName-Prenom, Aliases-Alias. An entity's name sits in LastName with GivenName empty.
    for rec in root.iter():
        if rec.tag.split("}")[-1].lower() != "record":
            continue
        f = {}
        for ch in rec:
            f[ch.tag.split("}")[-1]] = (ch.text or "").strip()
        primary = " ".join(p for p in (f.get("GivenName-Prenom", ""),
                                       f.get("LastName-NomDeFamille", "")) if p)
        if primary:
            names.append(primary)
        for a in (f.get("Aliases-Alias", "") or "").replace(";", "\n").split("\n"):
            a = a.strip()
            if len(a) > 1:
                names.append(a)
    _write(os.path.join(SANCT, "sema.csv"), names, "Canada-SEMA", min_rows=100)


# ---------------- OpenSanctions PEPs (simple CSV, 'name' column) -------------
def pep():
    print("[4/6] OpenSanctions PEPs (large file — this one takes a minute)")
    url = "https://data.opensanctions.org/datasets/latest/peps/targets.simple.csv"
    req = urllib.request.Request(url, headers=UA)
    os.makedirs(PEP, exist_ok=True)
    out = os.path.join(PEP, "opensanctions_peps.csv")
    tmp = out + ".tmp"
    n, seen = 0, set()
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        text = io.TextIOWrapper(r, encoding="utf-8", errors="replace")
        rd = csv.DictReader(text)
        with open(tmp, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            for row in rd:
                nm = (row.get("name") or "").strip()
                key = nm.lower()
                if len(nm) < 2 or key in seen:
                    continue
                seen.add(key)
                w.writerow([nm, "OpenSanctions-PEP"])
                n += 1
    _finalize(tmp, out, n, 1000, "names")


# ---------------- Health Canada licensed cultivators/processors/sellers (HTML table) --------
def health_canada():
    print("[5/6] Health Canada — licensed cultivators/processors/sellers")
    from bs4 import BeautifulSoup
    url = ("https://www.canada.ca/en/health-canada/services/drugs-medication/cannabis/"
           "industry-licensees-applicants/licensed-cultivators-processors-sellers.html")
    html = _get(url).decode("utf-8", "replace")
    soup = BeautifulSoup(html, "html.parser")
    out = []
    for table in soup.find_all("table"):
        heads = " ".join(th.get_text(" ", strip=True).lower() for th in table.find_all("th"))
        if "holder" not in heads:                     # the licence-holder table
            continue
        for tr in table.find_all("tr"):
            if tr.find("td") is None:          # pure header / sub-header row — not a holder
                continue
            cells = tr.find_all(["td", "th"])
            if len(cells) < 2:
                continue
            name = cells[0].get_text(" ", strip=True)
            if not name or name.lower().startswith(("licence holder", "to ")):
                continue
            prov = cells[1].get_text(" ", strip=True) if len(cells) > 1 else ""
            lic = cells[2].get_text(" ", strip=True).lower() if len(cells) > 2 else ""
            status = ("revoked" if "revok" in lic else
                      "suspended" if "suspend" in lic else "active")
            out.append((name, prov, status))
    os.makedirs(REF, exist_ok=True)
    path = os.path.join(REF, "health_canada.csv")
    tmp = path + ".tmp"
    seen, n = set(), 0
    with open(tmp, "w", newline="", encoding="utf-8") as f:   # name,province,status (no header)
        w = csv.writer(f)
        for name, prov, status in out:
            key = name.lower()
            if len(name) < 2 or key in seen:
                continue
            seen.add(key); w.writerow([name, prov, status]); n += 1
    _finalize(tmp, path, n, 100, "licence holders")


# ---------------- BC LCRB licensed cannabis retail stores (public xlsx) ----------------------
def bc_lcrb():
    print("[6/6] BC LCRB — licensed cannabis retail stores")
    from openpyxl import load_workbook
    url = ("https://www2.gov.bc.ca/assets/gov/employment-business-and-economic-development/"
           "business-management/liquor-regulation-licensing/reports/cannabis_retail_stores_in_bc.xlsx")
    data = _get(url)
    wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    ws = wb.active
    rows = [list(r) for r in ws.iter_rows(values_only=True)]
    wb.close()
    # locate the header row and map the name/licence columns (layout isn't guaranteed stable)
    hdr_i = 0
    for i, r in enumerate(rows[:12]):
        joined = " ".join(str(c).lower() for c in r if c)
        if any(k in joined for k in ("licen", "store", "name", "retail")):
            hdr_i = i; break
    headers = [str(c or "").strip().lower() for c in rows[hdr_i]]
    def col(*keys):
        for j, h in enumerate(headers):
            if any(k in h for k in keys):
                return j
        return None
    name_cols = [c for c in (col("licensee", "legal"),
                             col("store", "doing business", "dba", "operating", "trade"),
                             col("name")) if c is not None] or [0]
    lic_c = col("licence number", "license number", "licence", "number")
    stat_c = col("status", "state")
    exp_c = col("expiry", "expiration", "valid to", "valid until")
    os.makedirs(REF, exist_ok=True)
    path = os.path.join(REF, "bc_lcrb.csv")
    tmp = path + ".tmp"
    seen, n = set(), 0
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f); w.writerow(["store_name", "licence", "status", "expiry"])
        for r in rows[hdr_i + 1:]:
            if not r or not any(r):
                continue
            lic = (str(r[lic_c]).strip() if (lic_c is not None and lic_c < len(r) and r[lic_c]) else "")
            # parse the real status/expiry when the sheet has those columns (don't fabricate active)
            status = (str(r[stat_c]).strip().lower() if (stat_c is not None and stat_c < len(r) and r[stat_c]) else "active")
            expiry = (str(r[exp_c]).strip() if (exp_c is not None and exp_c < len(r) and r[exp_c]) else "")
            for nc in name_cols:                       # emit both legal + store name so either matches
                nm = str(r[nc]).strip() if (nc < len(r) and r[nc] not in (None, "")) else ""
                key = nm.lower()
                if len(nm) > 2 and key not in seen:
                    seen.add(key); w.writerow([nm, lic, status, expiry]); n += 1
    _finalize(tmp, path, n, 50, "store/licensee names")


def main():
    print(f"Reference dir: {REF}\n")
    ok, fail = [], []
    for label, fn in [("OFAC", ofac), ("UN", un), ("SEMA", sema), ("PEP", pep),
                      ("HealthCanada", health_canada), ("BC-LCRB", bc_lcrb)]:
        try:
            fn()
            ok.append(label)
        except Exception as e:  # noqa: BLE001
            fail.append(label)
            print(f"    !! {label} failed: {e}")
        print()
    print("=" * 50)
    print(f"Done. Loaded: {', '.join(ok) or 'none'}" + (f"   Failed: {', '.join(fail)}" if fail else ""))
    if fail:
        print("A failed source is skipped — the others are still usable. Re-run to retry.")


if __name__ == "__main__":
    main()
