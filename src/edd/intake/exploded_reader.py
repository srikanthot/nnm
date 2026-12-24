"""Reader for the EXPLODED bank-export format (the real Example Credit Union EDD exports).

Why this exists
---------------
`ingest.py` / `excel_cleaner.py` handle the FOLDED layouts: one row == one
transaction, with the free-text (counterparty, "Email Transfer To: …") kept inside a
single cell. The real EDD exports we received are EXPLODED instead:

    row with a type code in col B   -> starts a transaction (the "header" row)
    following rows with a blank col B -> continuation lines carrying its free text
    PDF page furniture interleaved  -> "Example Credit Union WB Application", "Page 4 of 23",
                                       "Confidential Information", "Member: … Branch: …",
                                       a day-of-week date line, a repeated column banner

Neither existing path reassembles those multi-row records, so this module adds that one
capability and nothing else. It REUSES the hardened primitives rather than re-implementing
them:  parse_amount (exact Decimal, every sign convention incl. OD),  parse_date,
clean_unicode / _clean_text,  the TYPE_DIR direction map, and the CleanTxn contract. Its
output is a list[CleanTxn] identical in shape to what clean_workbook / ingest_file emit, so
everything downstream (analysis.transactions, the member chain, the golden tests) is
unchanged.

Completeness is proven, not assumed — three gates (EDD-Transaction-Finalization-Checklist):
  Gate 1  row conservation   — every raw row is a header, a continuation, an opening
                               balance, a filtered page artifact, or quarantined; the
                               "unaccounted" count must be 0.
  Gate 2  running-balance reconciliation — opening + Σamount must tie to each PRINTED
                               balance, re-anchoring to the bank's printed figure at every
                               row so one hidden-fee row can't poison the whole chain.
  Gate 3  aggregate conservation — opening + ΣC − ΣD == closing.
A row is never silently dropped and a balance break is never silently "fixed": both surface
as an exception for human review, the regulated-production pattern.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal

from .parsers import parse_amount, parse_date
from .excel_cleaner import CleanTxn, TYPE_DIR, _clean_text

TOL = Decimal("0.02")

# --------------------------------------------------------------------------- #
# page furniture — lines the PDF export dumps mid-record that are NOT data     #
# --------------------------------------------------------------------------- #
# Structural, not a content blocklist: these match the bank's report boilerplate, never a
# genuine payee description. Extend freely; a miss only adds noise to a desc, never a number.
_ARTIFACT = re.compile(
    r"(Page\s+\d+\s+of\s+\d+"                       # 'Page 4 of 23'
    r"|Confidential\s+Information"
    r"|First\s+Credit\s+Union"
    r"|WB\s+Application"
    r"|^\s*Summary\s*$"
    r"|Efdate\b.*\bTran\b.*\bAmount"                # the repeated column banner
    r"|^\s*Member\s*:\s"                            # 'Member: 406215 Branch: …'
    r"|^\s*Account\s*:\s"
    r"|^\s*Entered\b"                               # 'Entered 5/15/2026' metadata
    r"|^\s*(Mon|Tues|Wednes|Thurs|Fri|Satur|Sun)day\s*,)",  # 'Wednesday, December 9, 2026'
    re.I,
)
# a clear money token: 1,234.56 / -18.70 / .96   (two decimal places, optional grouping/sign)
_MONEY = re.compile(r"-?\$?\s?[\d,]*\.\d{2}")
# a PRINTED BALANCE token — accepts one OR two decimals, because the PDF export drops a
# trailing zero (prints '67851.4' for 67851.40). Requiring two decimals silently discarded
# every '.x0' balance, losing ~1 in 3 re-anchor points and letting errors run longer.
_BAL = re.compile(r"-?\$?\s?[\d,]*\.\d{1,2}")
_REVERSED = re.compile(r"\breversed\b", re.I)
_KYC_SHEET = re.compile(r"kyc|know.?your", re.I)


def _is_header_code(cell) -> bool:
    """A header row opens a transaction: col B holds a short type token (a code like
    ti/to/sys/emtd/paci/tonc/nf/ri), not a sentence and not a bare number.
    Detected STRUCTURALLY — never a whitelist — so a code we've never seen still opens a
    record (the bug that once dropped a 'tonc' row)."""
    if cell is None:
        return False
    s = str(cell).strip()
    if not s or " " in s or len(s) > 10:
        return False
    # purely numeric (a tracer/amount that leaked into col B) is not a type code
    if re.fullmatch(r"[\d.,\-]+", s):
        return False
    return bool(re.search(r"[A-Za-z]", s))


def _money_tokens(text: str) -> list[str]:
    return _MONEY.findall(text or "")


@dataclass
class _Rec:
    """One reassembled record: its header cells + the continuation lines beneath it."""
    code: str
    col_a: list              # every col-A value in the record (date often splits onto a cont row)
    col_c: object            # header col-C (usually the signed amount, or 'CAD' for sys rows)
    col_e: str               # header col-E (ref + running balance, or 'CAD <ref>')
    col_f: object            # header col-F (sometimes a seq number)
    conts: list[str] = field(default_factory=list)   # artifact-filtered continuation text
    n_cont: int = 0          # genuine continuation rows attached (NOT artifacts) — for Gate 1


def _collect(ws) -> tuple[list[_Rec], int, int]:
    """Walk a sheet into records. Returns (records, rows_in, artifact_rows).
    Every non-blank raw row is classified as exactly ONE of: a header (starts a record),
    a genuine continuation (bumps that record's n_cont), or page furniture (artifacts).
    So rows_in == len(records) + Σ n_cont + artifacts holds exactly — that identity is Gate 1."""
    recs: list[_Rec] = []
    rows_in = artifacts = 0
    cur: _Rec | None = None
    for row in ws.iter_rows(values_only=True):
        r = list(row) + [None] * (6 - len(row)) if len(row) < 6 else list(row)
        if not any(c not in (None, "") for c in r):
            continue                                   # wholly blank row — not counted
        rows_in += 1
        if _is_header_code(r[1]):
            cur = _Rec(code=str(r[1]).strip().lower(), col_a=[r[0]],
                       col_c=r[2], col_e="" if r[4] is None else str(r[4]), col_f=r[5])
            recs.append(cur)
            continue
        # continuation / furniture row
        joined = " ".join(str(c) for c in r if c not in (None, ""))
        if cur is None or _ARTIFACT.search(joined):
            artifacts += 1                             # page furniture, or preamble before rec 1
            continue
        cur.n_cont += 1
        if r[0] not in (None, ""):
            cur.col_a.append(r[0])
        e = r[4] if r[4] not in (None, "") else (r[2] if r[2] not in (None, "") else None)
        if e not in (None, ""):
            cur.conts.append(str(e).strip())
    return recs, rows_in, artifacts


def _rec_date(rec: _Rec) -> str:
    for v in rec.col_a:
        d = parse_date(v)
        if d.iso:
            return d.iso
    for ln in rec.conts:                               # date sometimes lands in a cont line
        d = parse_date(ln)
        if d.iso:
            return d.iso
    return ""


def _rec_amount(rec: _Rec) -> tuple[Decimal | None, bool]:
    """Signed amount. Normal rows carry it in col C; 'sys' rows carry 'CAD <running-balance>' in
    col C and the real posted value (if any) in a 'Post Amount (x.xx)' continuation. Returns
    (amount, from_post_amount)."""
    col_c = rec.col_c
    # A 'sys' row puts 'CAD  <running balance>' in col C (e.g. 'CAD  931,470.72') — that trailing
    # number is the BALANCE, NOT a transaction amount. Parsing it as the amount produced ~$1M phantom
    # 'system-posting' amounts (Maple Leaf Cannabis: 7 sys rows summed to a $6.46M phantom that polluted the
    # counterparty table and §6). For a sys row ignore col C and take the real posted figure from the
    # 'Post Amount (x.xx)' line; if there is none (e.g. a bare 'Reversed'), the row carries no amount.
    sys_cad_balance = ((rec.code or "").strip().lower() == "sys"
                       and isinstance(col_c, str)
                       and re.search(r"\bCAD\b\s*[\(\-]?\s*[\d,]+\.\d", col_c))
    a = None if sys_cad_balance else parse_amount(col_c, decimal_hint=".").value
    if a is not None:
        return a, False
    for ln in rec.conts:
        # the posted figure is often parenthesised, which denotes a charge/debit: 'Post Amount (250.00)'
        m = re.search(r"Post\s+Amount\s*\(?\s*(-?\$?[\d,]*\.\d{2})\)?", ln, re.I)
        if m:
            val = parse_amount(m.group(1), decimal_hint=".").value
            if val is not None and re.search(r"Post\s+Amount\s*\(\s*[\d,]*\.\d{2}\s*\)", ln, re.I):
                val = -abs(val)                    # parenthesised amount = a charge (debit)
            return val, True
    # last resort: a lone signed money token on a continuation line — but NEVER the running balance
    # (a cont line can be a bare balance; grabbing it would re-introduce the phantom amount above).
    bal, _ = _rec_balance(rec)
    for ln in rec.conts:
        if re.fullmatch(r"-?\$?[\d,]*\.\d{2}", ln.strip()):
            v = parse_amount(ln, decimal_hint=".").value
            if v is not None and (bal is None or abs(abs(v) - abs(bal)) > Decimal("0.005")):
                return v, True
    return None, False


def _rec_balance(rec: _Rec) -> tuple[Decimal | None, bool]:
    """Printed running balance. In col E it trails the tracer: '700857 2,031.20' or
    '-18.70 OD'. The OD suffix flips the sign (parse_amount handles it) — THE fix for the
    overdraft rows the old path mis-signed. 'sys' rows print a TRUNCATED balance ('.96 OD'),
    so their printed balance is marked unreliable and skipped by the reconciliation.
    Returns (balance, reliable)."""
    # The printed running balance, when present, sits in the HEADER line's trailing position
    # (tracer-number then balance: '700857  2,031.20' / '(3,039.56)OD'). Scope extraction to that
    # first line ONLY. This is the STRUCTURAL reliability test that replaces the old `code != "sys"`
    # proxy: a 'sys'/free-text header has no money token in the balance position, so the POST-AMOUNT
    # / FEE figures printed in its description below are never mistaken for a running balance — and,
    # conversely, a genuine header balance is trusted whatever the row's type code. (Axis-a.)
    first = (rec.col_e or "").split("\n", 1)[0]
    od = bool(re.search(r"\bOD\b|\bEX\b", first, re.I))
    # A header col-E can carry a scientific-notation TRANSACTION ID (e.g. '2.02606100846126e+19');
    # the balance regex would read its leading '2.02' as the balance. Detect that and DON'T trust the
    # header token — the real printed balance is on a continuation row. (Found on Summit-Ridge CHQ 3:
    # 55% false reconcile failure before this fix.) Also reject any implausibly large value (ID, not money).
    _plaus = lambda v: v is not None and abs(v) < Decimal("1000000000000")
    has_sci = bool(re.search(r"\d\.?\d*e[+-]?\d", first, re.I))
    toks = _BAL.findall(first)
    val = None
    if toks and not has_sci:
        v = parse_amount(toks[-1] + (" OD" if od else ""), decimal_hint=".").value
        if _plaus(v):
            val = v
    if val is None:
        for ln in rec.conts:                           # emtd etc.: 'CAD <ref>' header, balance below
            if re.fullmatch(r"-?\$?[\d,]*\.\d{1,2}(\s*(OD|EX))?", ln.strip(), re.I):
                lod = bool(re.search(r"\b(OD|EX)\b", ln, re.I))
                v = parse_amount(_BAL.findall(ln)[-1] + (" OD" if lod else ""), decimal_hint=".").value
                if _plaus(v):
                    val = v
                    break
    if val is None:
        # a closed account prints a bare '0' (no decimals) for its zero closing balance;
        # accept that exactly — a lone 0 is unambiguous, unlike a multi-digit tracer.
        es = first.replace("CAD", "").strip()
        if re.fullmatch(r"-?0(\.0{1,2})?", es):
            val = Decimal("0")
    reliable = val is not None     # structural: a balance was found in the header position
    return val, reliable


_CP_PATTERNS = [
    (re.compile(r"(?:^|\b)(?:To)\s*:\s*(.+)", re.I), "to"),
    (re.compile(r"(?:^|\b)(?:From)\s*:\s*(.+)", re.I), "from"),
    (re.compile(r"Description\s*:\s*(.+)", re.I), "description"),
]

def _rec_counterparty(rec: _Rec) -> tuple[str, str]:
    for ln in rec.conts:
        for pat, role in _CP_PATTERNS:
            m = pat.search(ln)
            if m:
                name = re.sub(r"\s+", " ", m.group(1)).strip(" .-")
                if name:
                    return name[:120], role
    for ln in rec.conts:                               # member-to-member internal transfers
        m = re.search(r"\bmember\s+(\d{3,}[\w .-]*)", ln, re.I)
        if m:
            return ("member " + m.group(1).strip())[:120], "member"
    return "", ""


# Some bank exports book a deposit under the shorthand code 'd' instead of the canonical 'da'/'fd'.
# 'd' is ALWAYS a deposit in this format (verified across every datasource), but whether it is CASH
# or a CHEQUE deposit lives only in the DESCRIPTION — exactly how the LLM/adaptive path resolves it
# via _infer_type. We resolve it the SAME way here, on the deterministic path, so that:
#   (a) a cash deposit >= $10k can never slip past the LCTR magic-number rule (types [da, fd]) — the
#       deterministic path was silently missing LIFT's $10,060.95 cash deposit, a regulatory false
#       negative, the worst error class for an AML tool; and
#   (b) the transaction TYPE no longer depends on whether the LLM ran — restoring the determinism
#       guarantee the spine relies on (LLM-on booked it 'fd', LLM-off left it a bare 'd').
# NOT a blanket 'd' -> cash: a CHEQUE deposit stays a cheque deposit ('da', which the cash rules
# desc-exclude via [cheque, chq, check]); only a genuine cash / ATM / plain deposit becomes 'fd'.
_CHEQUE_DESC = re.compile(r"\b(cheque|cheq|chq|check)\b", re.I)


def _canonical_deposit_code(code: str, desc: str) -> str:
    if (code or "").strip().lower() != "d":
        return code                                    # only the overloaded 'd' shorthand is remapped
    return "da" if _CHEQUE_DESC.search(desc or "") else "fd"


def _direction(code: str, amount: Decimal | None) -> str:
    d = TYPE_DIR.get(code, (None, None))[1]
    if d in ("C", "D", "N"):
        return d
    if amount is None:
        return "?"
    return "C" if amount >= 0 else "D"


# --------------------------------------------------------------------------- #
# verdict objects                                                             #
# --------------------------------------------------------------------------- #
@dataclass
class SheetReport:
    sheet: str
    rows_in: int = 0
    headers: int = 0
    continuations: int = 0
    artifacts: int = 0
    opening_rows: int = 0
    quarantined: int = 0
    # gate 2
    checked: int = 0
    matched: int = 0
    fee_exceptions: int = 0
    reversals: int = 0
    max_drift: Decimal = Decimal("0")
    flagged_break_total: Decimal = Decimal("0")   # Σ|break| over all flagged rows (for Gate 3)
    # gate 3
    opening: Decimal | None = None
    closing_printed: Decimal | None = None
    closing_computed: Decimal | None = None
    exceptions: list[dict] = field(default_factory=list)

    @property
    def unaccounted(self) -> int:
        """Gate 1: raw rows minus everything we assigned a role to. Target 0."""
        return self.rows_in - (self.headers + self.continuations + self.artifacts
                               + self.opening_rows + self.quarantined)

    @property
    def match_rate(self) -> float:
        return self.matched / self.checked if self.checked else 0.0

    @property
    def gate1(self) -> bool:
        return self.unaccounted == 0

    @property
    def gate2(self) -> str:
        if self.checked == 0:
            return "not_checkable"
        if self.match_rate >= 0.98:
            return "reconciled"
        if self.match_rate >= 0.80:
            # most rows tie; residual breaks are expected returns/reversals/fees. Spot-check, not a
            # floor (row-conservation proves nothing was lost).
            return "mostly_reconciled"
        return "unverified"

    @property
    def aggregate_gap(self) -> Decimal | None:
        """opening + Σamount  vs  the bank's printed closing balance."""
        if self.opening is None or self.closing_printed is None or self.closing_computed is None:
            return None
        return self.closing_computed - self.closing_printed

    @property
    def gate3(self) -> str:
        """Honest aggregate check. 'ok' — ties out. 'explained' — the gap is no larger than the
        flagged exceptions already surfaced (so it's fully attributable to known review items, not
        a hidden parse error). 'UNEXPLAINED' — a gap bigger than the flags can account for."""
        gap = self.aggregate_gap
        if gap is None:
            return "n/a"
        if abs(gap) <= TOL:
            return "ok"
        if abs(gap) <= self.flagged_break_total + TOL:
            return "explained"
        return "UNEXPLAINED"

    def summary(self) -> str:
        gap = self.aggregate_gap
        gaps = "n/a" if gap is None else f"${gap:,.2f}"
        return (f"{self.sheet}: rows_in={self.rows_in} "
                f"txn={self.headers} cont={self.continuations} art={self.artifacts} "
                f"open={self.opening_rows} quar={self.quarantined} | "
                f"G1 unaccounted={self.unaccounted}({'ok' if self.gate1 else 'FAIL'}) | "
                f"G2 {self.gate2} {self.matched}/{self.checked} "
                f"({100*self.match_rate:.0f}%, fee_exc={self.fee_exceptions}, rev={self.reversals}, "
                f"drift≤${self.max_drift:,.2f}) | "
                f"G3 {self.gate3} (gap={gaps}, flagged_Σ=${self.flagged_break_total:,.2f})")


def read_sheet(ws) -> tuple[list[CleanTxn], SheetReport]:
    recs, raw, artifacts = _collect(ws)
    rep = SheetReport(sheet=ws.title, rows_in=raw, artifacts=artifacts)
    txns: list[CleanTxn] = []
    seq = 0
    opening_bal: Decimal | None = None
    recon_items: list[dict] = []        # reconcilable txns, in extraction (row) order

    for rec in recs:
        rep.continuations += rec.n_cont                # Gate 1: account for this record's cont rows
        amount, _from_post = _rec_amount(rec)
        bal, reliable = _rec_balance(rec)
        date = _rec_date(rec)
        desc = _clean_text(" ".join(rec.conts)) if rec.conts else ""
        reversed_ = bool(_REVERSED.search(" ".join(rec.conts)))
        seqf = _seqf(rec.col_f)                        # the statement's own line sequence (true order)

        # opening-balance anchor — not a transaction
        if rec.code == "bf":
            rep.opening_rows += 1
            open_bal = bal if bal is not None else amount
            opening_bal = open_bal
            rep.opening = open_bal
            txns.append(CleanTxn(ws.title, seq, date, "bf", "N", None, open_bal, "", "",
                                 desc or "balance forward"))
            continue

        rep.headers += 1
        if reversed_:
            rep.reversals += 1

        if amount is None:
            # genuine unreadable amount -> quarantine (never dropped silently)
            rep.headers -= 1
            rep.quarantined += 1
            rep.exceptions.append({"seq": seq, "code": rec.code, "date": date,
                                   "reason": "no parseable amount", "col_c": str(rec.col_c),
                                   "col_e": rec.col_e[:60]})
            continue

        seq += 1
        cp, role = _rec_counterparty(rec)
        code = _canonical_deposit_code(rec.code, desc)   # resolve a bank 'd' deposit to canonical da/fd
        direction = _direction(code, amount)
        txns.append(CleanTxn(ws.title, seq, date, code, direction, amount,
                             bal if reliable else None, cp, role, desc))
        recon_items.append({"seq": seq, "seqf": seqf, "amount": amount, "bal": bal,
                            "reliable": reliable, "code": code, "date": date})

    # ---- Gate 2: reconcile in the ORDER THAT TIES BEST ----
    # Many exports group rows by TYPE (all e-transfers, then all deposits…), not chronologically, so
    # the running balance only chains when sorted by the statement's own line sequence (col F). We run
    # both row-order and sequence-order and keep whichever reconciles better — so a chronological
    # export is never hurt and a type-grouped one is fixed, with no per-bank assumption.
    row_pass = _recon_pass(recon_items, opening_bal)
    best = row_pass
    if any(it["seqf"] is not None for it in recon_items):
        seq_items = sorted(recon_items,
                           key=lambda it: (it["seqf"] is None, it["seqf"] if it["seqf"] is not None else it["seq"]))
        seq_pass = _recon_pass(seq_items, opening_bal)
        if seq_pass["matched"] > row_pass["matched"]:
            best = seq_pass
    rep.checked = best["checked"]; rep.matched = best["matched"]
    rep.fee_exceptions = best["fee_exceptions"]; rep.max_drift = best["max_drift"]
    rep.flagged_break_total = best["flagged_break_total"]
    rep.closing_printed = best["closing_printed"]
    rep.exceptions.extend(best["exceptions"])

    # ---- Gate 3: aggregate conservation (opening + ΣC − ΣD == closing) ----
    if rep.opening is not None:
        net = sum((t.amount for t in txns if t.type != "bf" and t.amount is not None),
                  Decimal("0"))
        rep.closing_computed = rep.opening + net
    return txns, rep


def _seqf(v) -> int | None:
    """The statement's own line-sequence number (col F), used to reconstruct true chronological order
    when rows are grouped by type. None when absent/non-numeric."""
    if v is None:
        return None
    try:
        return int(float(str(v).replace(",", "").strip()))
    except (ValueError, TypeError):
        return None


def _recon_pass(items: list[dict], opening_bal: "Decimal | None") -> dict:
    """A pure re-anchoring running-balance reconciliation over `items` IN THE GIVEN ORDER. Returns the
    stats (checked/matched/exceptions/…) without mutating any report — so the caller can try more than
    one ordering and keep the best."""
    running = opening_bal
    checked = matched = fee_exc = 0
    max_drift = Decimal("0"); flagged = Decimal("0"); closing = None
    exceptions: list[dict] = []
    for it in items:
        amount, bal, reliable = it["amount"], it["bal"], it["reliable"]
        if running is None:
            running = (bal - amount) if bal is not None else Decimal("0")
        running = running + amount
        if reliable and bal is not None:
            drift = abs(running - bal)
            checked += 1
            if drift <= TOL:
                matched += 1
            elif it["code"] in ("ri", "rs", "nsf", "rtn", "ckr"):
                fee_exc += 1
                exceptions.append({"seq": it["seq"], "code": it["code"], "date": it["date"],
                                   "reason": f"return/NSF balance break ${drift:.2f} (likely service "
                                             f"charge) — review",
                                   "amount": str(amount), "printed_bal": str(bal)})
            else:
                exceptions.append({"seq": it["seq"], "code": it["code"], "date": it["date"],
                                   "reason": f"balance break ${drift:.2f}", "amount": str(amount),
                                   "printed_bal": str(bal), "running": str(running)})
            if drift > TOL:
                flagged += drift
            if drift > max_drift:
                max_drift = drift
            running = bal                              # RE-ANCHOR to the bank's printed truth
            closing = bal
    return {"checked": checked, "matched": matched, "fee_exceptions": fee_exc,
            "max_drift": max_drift, "flagged_break_total": flagged, "closing_printed": closing,
            "exceptions": exceptions}


def is_exploded(xlsx_path) -> bool:
    """True if any sheet shows the exploded pattern: ≥3 header rows (short type code in col B)
    together with ≥3 blank-key continuation rows carrying col-E text. Cheap scan, first 80
    rows per sheet — the routing seam uses it to send a file to this reader vs the folded path."""
    from openpyxl import load_workbook
    wb = load_workbook(xlsx_path, data_only=True)
    try:
        for ws in wb.worksheets:
            if _KYC_SHEET.search(ws.title or ""):
                continue
            headers = conts = 0
            for i, row in enumerate(ws.iter_rows(values_only=True)):
                if i >= 80:
                    break
                r = list(row) + [None] * (6 - len(row)) if len(row) < 6 else list(row)
                if _is_header_code(r[1]):
                    headers += 1
                elif all(c in (None, "") for c in r[:4]) and r[4] not in (None, ""):
                    conts += 1
            if headers >= 3 and conts >= 3:
                return True
    finally:
        wb.close()
    return False


class _Recon:
    def __init__(self, status: str, note: str):
        self.status = status
        self._note = note
    def summary(self) -> str:
        return self._note


class _ColMap:
    def summary(self) -> str:
        return "[exploded reader] structural header detection (col B = type code); re-anchored reconciliation"


class ExplodedMeta:
    """Duck-typed to the ingest `IngestResult` surface the orchestrator/audit expect
    (`.recon.status`, `.recon.summary()`, `.colmap.summary()`, `.quarantine`, `.ambiguous`,
    `.warnings`) so the exploded path reuses the existing reconciliation reporting unchanged.
    Overall status is fail-closed: 'reconciled' only if EVERY sheet reconciled; otherwise the
    whole file routes to a human."""
    def __init__(self, reports: list[SheetReport]):
        statuses = [r.gate2 for r in reports]
        if statuses and all(s == "reconciled" for s in statuses):
            status = "reconciled"
        elif any(s == "unverified" for s in statuses):
            status = "unverified"
        elif statuses and all(s == "not_checkable" for s in statuses):
            status = "not_checkable"
        else:
            status = "mixed"
        matched = sum(r.matched for r in reports)
        checked = sum(r.checked for r in reports)
        unacc = sum(r.unaccounted for r in reports)
        feeexc = sum(r.fee_exceptions for r in reports)
        g3 = [r.gate3 for r in reports]
        agg = ("all explained" if all(x in ("ok", "explained") for x in g3)
               else "has an UNEXPLAINED aggregate gap")
        note = (f"exploded: {matched}/{checked} balance rows reconcile "
                f"({100*matched/max(checked,1):.1f}%), re-anchored; {unacc} unaccounted; "
                f"aggregate {agg}; {feeexc} known-fee exception(s) flagged for review")
        self.recon = _Recon(status, note)
        self.colmap = _ColMap()
        # surface genuinely unparseable rows the same way ingest does (quarantine lane)
        self.quarantine = [{"row": e.get("seq"), "reason": e["reason"], "raw": e.get("col_e", "")}
                           for r in reports for e in r.exceptions if "no parseable" in e.get("reason", "")]
        self.ambiguous = []
        self.warnings = [r.summary() for r in reports]


def read_exploded(xlsx_path) -> dict:
    """Entry point: read every transaction sheet of an exploded workbook.
    Returns {txns: list[CleanTxn], reports: list[SheetReport]}. KYC sheets are skipped (they
    go to the KYC intake path, not here)."""
    from openpyxl import load_workbook
    wb = load_workbook(xlsx_path, data_only=True)
    all_txns: list[CleanTxn] = []
    reports: list[SheetReport] = []
    try:
        for ws in wb.worksheets:
            if _KYC_SHEET.search(ws.title or ""):
                continue
            has_records = False
            for i, row in enumerate(ws.iter_rows(values_only=True)):
                if i >= 120:
                    break
                if len(row) > 1 and _is_header_code(row[1]):
                    has_records = True
                    break
            if not has_records:
                continue
            txns, rep = read_sheet(ws)
            all_txns.extend(txns)
            reports.append(rep)
    finally:
        wb.close()
    return {"txns": all_txns, "reports": reports}
