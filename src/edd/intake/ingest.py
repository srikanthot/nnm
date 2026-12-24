"""Format-adaptive transaction ingestion (the hybrid design from the architecture memo).

Why this exists: the bank exports are NOT a fixed template. Across the four real
samples the layout differs every time — 6 vs 7 columns, a leading blank column, the
type code merged into the amount cell, two date columns, and garbage rows (a tracer
number that looks like an amount). A single hard-coded parser cannot read all of them.

The design (EDD-Transaction-Analysis-Architecture-Decision.md):
  1. MAP the columns  -> heuristic first (deterministic); an LLM hook handles a
     first-seen format it can't score confidently. Done ONCE per file, never per row.
  2. NORMALIZE        -> deterministic code applies the map to every row, splits a
     merged type+amount cell, coerces amounts defensively, drops garbage rows.
  3. RECONCILE        -> running book-balance must tie out (opening + Σamounts = closing).
     This is the audit anchor: the LLM/heuristic *proposes* the map, the math *proves* it.
  4. ANALYSE          -> the existing deterministic categorize/sum/flag runs on the
     normalized rows (unchanged).

The LLM never computes a number here — it only proposes the column mapping, and only
when the heuristic is unsure. Everything downstream is deterministic and reproducible.
"""
from __future__ import annotations
import csv
import os
import re
from dataclasses import dataclass, field
from decimal import Decimal

from .excel_cleaner import (
    CleanTxn, TYPE_DIR, _parse_date, _to_amount, _clean_text, _counterparty,
)
from .parsers import parse_amount, looks_like_total_row

# Transaction-type codes seen across the real files — used only to IDENTIFY which
# column holds the type (a column whose first tokens are mostly these wins). Extend
# freely; unknown codes still flow through, they just don't help column detection.
KNOWN_TYPES = {
    "paci", "padi", "emtc", "emtd", "emtr", "mtsc", "mtsd", "da", "ti", "to",
    "ub", "ck", "cheq", "fd", "iew", "bf", "bpy", "sys", "post", "ri", "ckr",
    "oc", "pac", "nsf", "rtn", "dep", "wd",
}
_MONEY = re.compile(r"\(?\s*-?\$?\s*\d[\d,]*\.\d{2}\s*\)?")          # a clear money value
_MONEY_OR_INT = re.compile(r"^\(?\s*-?\$?\s*[\d,]+(\.\d+)?\s*\)?$")  # money OR bare integer
_PLAIN_INT = re.compile(r"^\d{2,}$")


@dataclass
class ColumnMap:
    """Which column holds what. Produced by the heuristic (or an LLM for new formats)."""
    date: int | None = None
    type: int | None = None
    amount: int | None = None
    desc: int | None = None
    seq: int | None = None
    balance: int | None = None          # dedicated balance column, if any
    type_amount_merged: bool = False    # type code and amount share one cell
    balance_in_desc: bool = True        # running balance is the first money token in desc
    source: str = "heuristic"           # heuristic | llm | manual
    confidence: float = 0.0

    def summary(self) -> str:
        parts = [f"date=c{self.date}", f"type=c{self.type}",
                 f"amount=c{self.amount}{' (merged)' if self.type_amount_merged else ''}",
                 f"desc=c{self.desc}", f"seq=c{self.seq}"]
        return f"[{self.source} conf={self.confidence:.2f}] " + " ".join(parts)


@dataclass
class ReconResult:
    checkable: bool
    rows_checked: int = 0
    rows_matched: int = 0
    max_drift: float = 0.0
    opening: float | None = None
    closing_expected: float | None = None
    closing_computed: float | None = None
    order: str = ""
    note: str = ""

    @property
    def match_rate(self) -> float:
        return self.rows_matched / self.rows_checked if self.rows_checked else 0.0

    @property
    def ok(self) -> bool:
        """True only when the running balance provably ties out — the auto-pass gate."""
        return self.checkable and self.rows_checked > 0 and self.match_rate >= 0.98

    @property
    def status(self) -> str:
        if self.ok:
            return "reconciled"            # auto-verified
        if not self.checkable:
            return "not_checkable"         # no running balance to verify against
        return "unverified"                # balance present but doesn't tie -> human

    def summary(self) -> str:
        if self.status == "reconciled":
            return (f"RECONCILED: {self.rows_matched}/{self.rows_checked} rows tie out "
                    f"({100*self.match_rate:.1f}%, order={self.order}), max drift ${self.max_drift:,.2f}")
        if self.status == "not_checkable":
            return f"NOT BALANCE-CHECKABLE — {self.note} → control-total spot-check / human review"
        return (f"UNVERIFIED: only {self.rows_matched}/{self.rows_checked} rows tie out "
                f"({100*self.match_rate:.1f}%) — rows not in a verifiable running-balance order "
                f"(re-pull in statement order, or human-verify) → HOLD")


@dataclass
class IngestResult:
    txns: list[CleanTxn]
    colmap: ColumnMap
    recon: ReconResult
    warnings: list[str] = field(default_factory=list)
    rows_in: int = 0
    rows_kept: int = 0
    rows_dropped: int = 0
    quarantine: list[dict] = field(default_factory=list)   # every dropped/flagged row + reason (no silent loss)
    ambiguous: list[dict] = field(default_factory=list)     # kept rows whose amount parse needs human confirm


# --------------------------------------------------------------------------- #
# read raw rows                                                               #
# --------------------------------------------------------------------------- #
def _read_text(path: str) -> str:
    """Read a text export, detecting its encoding instead of assuming UTF-8.
    Latin-1 / Windows-1252 exports (£, é, accented payee names) decode to mojibake or
    replacement chars under a blind utf-8 read, corrupting counterparty names silently.
    charset-normalizer (research: ~98% vs chardet's ~86%) picks the encoding per file."""
    raw = open(path, "rb").read()
    try:
        from charset_normalizer import from_bytes
        best = from_bytes(raw).best()
        if best is not None:
            return str(best)
    except Exception:
        pass
    return raw.decode("utf-8", errors="replace")


def _sniff_delim(text: str, default: str) -> str:
    """A .csv that is really ';'-delimited (common in European exports, where ',' is the
    decimal mark) would otherwise split every amount in half. Sniff the header line."""
    first = next((ln for ln in text.splitlines() if ln.strip()), "")
    if default == "," and first.count(";") > first.count(","):
        return ";"
    return default


def read_rows(path: str) -> list[list[str]]:
    """Read a raw export into rows of strings. Handles .txt/.tsv/.csv and .xlsx.
    xlsx numeric/date cells are kept as their native objects so no precision is lost on a
    str() round-trip; everything else is stringified for the column profiler."""
    if path.lower().endswith((".xlsx", ".xlsm")):
        from openpyxl import load_workbook
        wb = load_workbook(path, read_only=True, data_only=True)
        rows: list[list] = []
        for ws in wb.worksheets:
            for r in ws.iter_rows(values_only=True):
                # keep numeric and date/datetime cells as native objects (parse_amount and
                # parse_date accept them) so a str() round-trip can't introduce scientific
                # notation on a big number or lose a date. [failure modes 2.9/2.10]
                rows.append(["" if c is None else
                             c if isinstance(c, (int, float)) or hasattr(c, "year") else str(c)
                             for c in r])
        wb.close()
        return rows
    import io
    text = _read_text(path)
    delim = "\t" if path.lower().endswith((".txt", ".tsv")) else _sniff_delim(text, ",")
    return list(csv.reader(io.StringIO(text), delimiter=delim, quotechar='"'))


# --------------------------------------------------------------------------- #
# 1. MAP — heuristic column detection (deterministic), with an LLM hook        #
# --------------------------------------------------------------------------- #
def _cell(s) -> str:
    if s is None:
        s = ""
    return re.sub(r"\s+", " ", str(s).replace("\n", " ").replace("\r", " ")).strip()

def _is_datarow(r: list[str]) -> bool:
    joined = " ".join(_cell(c) for c in r)
    return bool(joined) and bool(_MONEY.search(joined))   # a data row carries a money value

def _col_stats(vals: list[str]) -> dict:
    n = max(len(vals), 1)
    date = typ = money = plainint = 0
    tot_len = 0
    for v in vals:
        c = _cell(v)
        tot_len += len(c)
        if _parse_date(c):
            date += 1
        if c.split(" ")[0].lower() in KNOWN_TYPES:
            typ += 1
        if _MONEY.search(c):                      # clear money marker (decimal/parens/sign)
            money += 1
        if _PLAIN_INT.match(c):
            plainint += 1
    return {"date": date / n, "type": typ / n, "money": money / n,
            "int": plainint / n, "avglen": tot_len / n}


def profile_columns(rows: list[str]) -> ColumnMap:
    """Deterministic column detector. Scores every column over a sample and assigns
    roles greedily. Returns a ColumnMap with a confidence; low confidence => caller
    may fall back to the LLM mapper."""
    sample = [r for r in rows if _is_datarow(r)][:400]
    if not sample:
        return ColumnMap(confidence=0.0, source="heuristic")
    ncol = max(len(r) for r in sample)
    stats = [_col_stats([r[c] if c < len(r) else "" for r in sample]) for c in range(ncol)]

    type_c = max(range(ncol), key=lambda c: stats[c]["type"])
    if stats[type_c]["type"] < 0.15:                       # no real type column
        type_c = None
    date_c = max((c for c in range(ncol) if c != type_c),
                 key=lambda c: stats[c]["date"], default=None)

    merged = type_c is not None and stats[type_c]["money"] > 0.4
    if merged:
        amount_c = type_c
    else:
        cand = [c for c in range(ncol) if c not in (type_c, date_c)]
        # amount = money-heavy but short (the long free-text desc has money in it too,
        # so penalise length to avoid picking the description blob).
        amount_c = max(cand, key=lambda c: stats[c]["money"] - 0.002 * stats[c]["avglen"],
                       default=None)

    used = {type_c, date_c, amount_c}
    desc_c = max((c for c in range(ncol) if c not in used),
                 key=lambda c: stats[c]["avglen"], default=None)
    seq_c = ncol - 1 if stats[ncol - 1]["int"] > 0.5 and (ncol - 1) not in used else None

    conf = min(stats[date_c]["date"] if date_c is not None else 0,
               (stats[amount_c]["money"] if amount_c is not None else 0))
    cm = ColumnMap(date=date_c, type=type_c, amount=amount_c, desc=desc_c, seq=seq_c,
                   type_amount_merged=merged, source="heuristic", confidence=round(conf, 2))
    return cm


def map_columns(rows: list[str], llm_mapper=None, min_conf: float = 0.55) -> ColumnMap:
    """Heuristic first; if it isn't confident and an LLM mapper is supplied, ask the LLM
    for this (first-seen) format. The LLM returns ONLY a mapping spec — never data.

    llm_mapper(sample_rows: list[list[str]]) -> dict | ColumnMap, called at most once.
    Until Foundry/APIM access lands this stays None and the heuristic carries the known
    formats (which it does for all four real samples)."""
    cm = profile_columns(rows)
    if cm.confidence >= min_conf or llm_mapper is None:
        return cm
    sample = [r for r in rows if _is_datarow(r)][:25]
    spec = llm_mapper(sample)                      # pluggable; off until model access lands
    if spec is None:
        return cm
    if isinstance(spec, ColumnMap):
        spec.source = "llm"
        return spec
    return ColumnMap(source="llm", confidence=0.9, **{k: spec[k] for k in
                     ("date", "type", "amount", "desc", "seq") if k in spec})


# --------------------------------------------------------------------------- #
# 2. NORMALIZE — apply the map to every row (deterministic)                    #
# --------------------------------------------------------------------------- #
def _amount_obj(cell: str):
    """Parse a cell to an Amount (exact Decimal value + ambiguity/currency flags).
    Tries the whole cell first, then the first money token embedded in other text."""
    a = parse_amount(cell, decimal_hint=".")       # en-CA source: '.' decimal, ',' grouping
    if a.value is not None:
        return a
    m = _MONEY.search(_cell(cell))
    return parse_amount(m.group(0), decimal_hint=".") if m else a


def _split_type_amount(cell: str):
    """'ck            (3,228.75)' -> ('ck', Amount(-3228.75)). Leading token is the type."""
    c = _cell(cell)
    tok = c.split(" ")[0]
    ttype = tok.lower() if tok.lower() in KNOWN_TYPES else ""
    rest = c[len(tok):] if ttype else c
    return ttype, _amount_obj(rest)


def _balance_from_desc(desc: str) -> float | None:
    # running balance = the first money token after the tracer number
    d = _clean_text(desc)
    d = re.sub(r"^\s*\d{6,}\s*", "", d)             # drop leading tracer
    m = _MONEY.search(d)
    return _to_amount(m.group(0)) if m else None


_BILLION = Decimal(1_000_000_000)

def normalize(rows: list[str], cm: ColumnMap, account: str = "acct"):
    """Apply the column map to every row -> CleanTxn list.
    Returns (txns, quarantine). Nothing is dropped silently: every skipped row is recorded
    in `quarantine` with a reason, and every kept row whose amount parse was ambiguous
    (locale/format uncertainty) is recorded with kept=True so a human can confirm it."""
    out: list[CleanTxn] = []
    quarantine: list[dict] = []
    def _snap(r):   # a short, readable snapshot of the raw row for the audit trail
        return " | ".join(_cell(c) for c in r)[:200]
    for i, r in enumerate(rows, 1):
        if not any(_cell(c) for c in r):
            continue
        def g(ci):
            return r[ci] if ci is not None and ci < len(r) else ""
        # type + amount (merged or separate)
        if cm.type_amount_merged:
            ttype, amtobj = _split_type_amount(g(cm.amount))
        else:
            ttype = _cell(g(cm.type)).split(" ")[0].lower()
            amtobj = _amount_obj(g(cm.amount))
        amt = amtobj.value
        date = _parse_date(_cell(g(cm.date)))
        desc_raw = g(cm.desc)
        bal = (_amount_obj(g(cm.balance)).value if cm.balance is not None
               else _balance_from_desc(desc_raw))
        if ttype == "bf":          # opening-balance anchor — not a transaction, not a credit
            out.append(CleanTxn(account, _seq(g(cm.seq), i), date, "bf", "N", None,
                                bal if bal is not None else amt, "", "", _clean_text(desc_raw)))
            continue
        # --- subtotal / running-total / balance-carried-forward row (NOT a transaction) ---
        # type-gated: real transactions carry a known type code, so a 'total' in a genuine
        # payee description can never trip this — only a typeless total line does. [failure
        # modes 1.5/1.6/1.13: the highest-impact double-count risk]
        if ttype not in KNOWN_TYPES and looks_like_total_row(r):
            quarantine.append({"row": i, "reason": "subtotal/total/balance-forward row — not a transaction", "raw": _snap(r)})
            continue
        # --- garbage-row guard: must have a usable amount AND (a date or a known type) ---
        if amt is None:
            quarantine.append({"row": i, "reason": "no parseable amount", "raw": _snap(r)})
            continue
        if not date and ttype not in KNOWN_TYPES:
            quarantine.append({"row": i, "reason": "no date and unrecognised type code", "raw": _snap(r)})
            continue
        # sanity: a tracer/reference number misread as an amount (e.g. $477B) — reject absurd values
        if abs(amt) >= _BILLION:
            quarantine.append({"row": i, "reason": f"implausible amount {amt} — likely a tracer/reference number misread", "raw": _snap(r)})
            continue
        direction = "C" if amt >= 0 else "D"
        if ttype in TYPE_DIR and TYPE_DIR[ttype][1] in ("C", "D"):
            direction = TYPE_DIR[ttype][1]          # prefer the code's known direction
        desc = _clean_text(desc_raw)
        cp, role = _counterparty(desc)
        out.append(CleanTxn(account, _seq(g(cm.seq), i), date, ttype, direction,
                            amt, bal, cp, role, desc))
        # kept, but the amount parse relied on a locale/format guess -> flag for human confirm.
        # This is the defence for the reconciliation blind spot: a uniform locale misparse
        # (every amount /1000) still chains in the running balance, so reconciliation CANNOT
        # catch it — the parser flags it here instead, at parse time.
        if amtobj.ambiguous:
            quarantine.append({"row": i, "kept": True,
                               "reason": f"ambiguous amount parse ({amtobj.reason})", "raw": amtobj.raw})
    return out, quarantine


def _seq(cell: str, fallback: int) -> int:
    c = _cell(cell)
    return int(c) if _PLAIN_INT.match(c) else fallback


# --------------------------------------------------------------------------- #
# 3. RECONCILE — running balance must tie out (the audit anchor)              #
# --------------------------------------------------------------------------- #
def _run_order(order: list[CleanTxn], tol: Decimal) -> tuple[int, int, Decimal]:
    """prev_balance + amount == this balance, walking the given order. Returns
    (matched, checked, max_drift). Exact Decimal arithmetic — no float drift."""
    checked = matched = 0
    max_drift = Decimal("0")
    prev = None
    for t in order:
        if t.balance is None:
            continue
        if prev is not None and t.amount is not None:
            drift = abs((prev + t.amount) - t.balance)
            checked += 1
            if drift <= tol:
                matched += 1
            if drift > max_drift:
                max_drift = drift
        prev = t.balance
    return matched, checked, max_drift


def reconcile(txns: list[CleanTxn], tol=Decimal("0.02"), min_coverage: float = 0.55) -> ReconResult:
    """The audit anchor. For each account the running book-balance must tie out:
    prev_balance + amount == this balance. This PROVES the column mapping and amount
    parse are correct — the heuristic/LLM proposes the map, the arithmetic proves it.

    Three honest outcomes (the fail-safe never claims a verification it can't make):
      • reconciled    — balance ties out (≥98%)                      -> auto-pass
      • unverified    — balance present but won't chain in any order -> HOLD for human
      • not_checkable — export carries no reliable running balance   -> control-total/human
    The statement order is unknown and inconsistent across exports, so we try file order,
    seq order, and date+seq order and take whichever ties out best."""
    tol = Decimal(str(tol))
    bals = [t for t in txns if t.balance is not None]
    coverage = len(bals) / max(len(txns), 1)
    if coverage < min_coverage or len(bals) < 5:
        total = sum((t.amount or Decimal("0") for t in txns if t.type != "bf"), Decimal("0"))
        return ReconResult(checkable=False, closing_computed=round(total, 2),
                           note=f"only {coverage:.0%} of rows carry a running balance")
    orders = {"file": txns,
              "seq": sorted(txns, key=lambda t: t.seq),
              "date+seq": sorted(txns, key=lambda t: (t.date or "", t.seq))}
    best_name, best = "", (-1, 0, Decimal("0"))
    for name, order in orders.items():
        m, c, d = _run_order(order, tol)
        if m > best[0]:
            best_name, best = name, (m, c, d)
    matched, checked, max_drift = best
    return ReconResult(checkable=True, rows_checked=checked, rows_matched=matched,
                       max_drift=round(max_drift, 2), opening=bals[0].balance,
                       closing_expected=bals[-1].balance, closing_computed=bals[-1].balance,
                       order=best_name)


# --------------------------------------------------------------------------- #
# top level                                                                   #
# --------------------------------------------------------------------------- #
def ingest_file(path: str, account: str | None = None, llm_mapper=None) -> IngestResult:
    """Read -> map columns -> normalize -> reconcile. The one entry point the pipeline
    calls for a raw transaction export, whatever its format."""
    account = account or os.path.splitext(os.path.basename(path))[0]
    rows = read_rows(path)
    cm = map_columns(rows, llm_mapper=llm_mapper)
    txns, quarantine = normalize(rows, cm, account=account)
    dropped = [q for q in quarantine if not q.get("kept")]
    ambiguous = [q for q in quarantine if q.get("kept")]
    recon = reconcile(txns)
    warnings: list[str] = []
    if cm.confidence < 0.55 and cm.source == "heuristic":
        warnings.append("low column-mapping confidence — confirm the mapping "
                        "(first-seen format: send to the LLM mapper or a human).")
    if recon.checkable and not recon.ok:
        warnings.append("running balance did not reconcile — HOLD for human review.")
    if not recon.checkable:
        warnings.append(recon.note)
    if dropped:
        warnings.append(f"{len(dropped)} row(s) quarantined (not counted) — see .quarantine for the reason on each.")
    if ambiguous:
        warnings.append(f"{len(ambiguous)} amount(s) parsed with locale/format ambiguity — HOLD and confirm; "
                        "a uniform locale misparse still chains in the running balance, so reconciliation cannot catch it.")
    kept = len([t for t in txns if t.type != "bf"])
    return IngestResult(txns=txns, colmap=cm, recon=recon, warnings=warnings,
                        rows_in=len(rows), rows_kept=kept, rows_dropped=len(dropped),
                        quarantine=dropped, ambiguous=ambiguous)
