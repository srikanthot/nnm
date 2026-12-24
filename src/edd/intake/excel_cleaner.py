"""Clean the Example Credit Union 'WB Application Summary' statement dump.

This is the proven cleaner from the sample analysis, packaged as a module.
Input: a directory of per-account sheets (.tsv as exported) OR an .xlsx workbook.
Output: list[CleanTxn] + a counterparty rollup.

Handles: embedded page-headers mid-cell, mixed date formats, concatenated
amount+description, free-text counterparty (From:/To:/Description:/Auth by:),
transaction-type codes, and CHQ0 amount reconstruction from balance deltas.
"""
from __future__ import annotations
import csv
import os
import re
from dataclasses import dataclass, field
from decimal import Decimal

from .parsers import parse_amount, parse_date as _hard_parse_date, clean_unicode

HDR = re.compile(r"(Community\s+|unity\s+)?Savings\s+WB\s+Application\s*Summary.*?"
                 r"(Book\s+Balance|Tracer\s+Number)", re.I | re.S)
HDR2 = re.compile(r"Thursday,\s+\w+\s+\d+,\s+\d{4}\s+Page\s+\d+\s+of\s+\d+", re.I)
MONTHS = {m: i for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], 1)}

TYPE_DIR = {  # code -> (label, direction C/D/N)
    "bf": ("Brought forward", "N"), "paci": ("Pre-Auth Credit incoming", "C"),
    "emtc": ("Interac e-Transfer credit", "C"), "da": ("Deposit Anywhere", "C"),
    "ti": ("Transfer in", "C"), "emtr": ("Interac cancel/return", "C"),
    "sys": ("System entry", "C"), "emtd": ("Interac e-Transfer debit", "D"),
    "to": ("Transfer out", "D"), "ub": ("Utility bill payment", "D"),
    "padi": ("Pre-Auth Debit", "D"), "ck": ("Cheque", "D"), "cheq": ("Cheque", "D"),
}


@dataclass
class CleanTxn:
    sheet: str
    seq: int
    date: str
    type: str
    direction: str
    amount: Decimal | None       # exact money — Decimal, never float
    balance: Decimal | None
    counterparty: str
    cp_role: str
    desc: str


def _clean_text(s: str) -> str:
    s = clean_unicode(s)          # NFC + strip zero-width/control + normalise NBSP/whitespace
    s = s.replace('"', ' ')
    s = HDR.sub(" ", s)
    s = HDR2.sub(" ", s)
    s = re.sub(r"Confidential Information|Member:\s*\d+\s*Branch:.*?CAD", " ", s, flags=re.I)
    return re.sub(r"\s+", " ", s).strip()


def _parse_date(s) -> str:
    """Delegates to the hardened parser (parsers.parse_date): ISO, slash (dd/mm & mm/dd),
    compact bank formats, long month names, Excel serials, datetime objects. Returns ''
    when unrecognised rather than guessing."""
    return _hard_parse_date(s).iso


def _to_amount(tok):
    """Delegates to the hardened parser (parsers.parse_amount): exact Decimal, locale-aware,
    every sign convention ((), trailing/leading -, CR/DR, OD), currency-symbol tolerant.
    Returns a Decimal or None. decimal_hint='.' = en-CA Canadian source."""
    return parse_amount(tok, decimal_hint=".").value


def _counterparty(desc: str) -> tuple[str, str]:
    for pat, role in [(r"Email Transfer From:\s*(.+?)(?:\s+Auth by:|$)", "from"),
                      (r"Email Transfer To:\s*(.+?)(?:\s+Auth by:|$)", "to"),
                      (r"Description\s*:\s*(.+?)(?:\s+Auth by:|\s+Completed By|$)", "description")]:
        m = re.search(pat, desc, re.I)
        if m:
            name = re.sub(r"\s+(cheq|plan24|member|Origin)\b.*$", "", m.group(1), flags=re.I).strip(" .-")
            if name:
                return name, role
    m = re.search(r"Ubtype\s+(\S+)", desc, re.I)
    if m:
        return f"UtilityBill:{m.group(1)}", "utility"
    return "", ""


def clean_sheet(sheet: str, rows: list[list[str]]) -> list[CleanTxn]:
    out: list[CleanTxn] = []
    for f in rows:
        if not any(c.strip() for c in f):
            continue
        if f and f[0] == "":
            f = f[1:]
        if not f or f[0].strip().lower() == "date":
            continue
        date_raw = f[0].strip().strip('"')
        ttype = f[1].strip().strip('"').lower() if len(f) > 1 else ""
        seq = int(f[-1]) if re.match(r"^\d+$", f[-1].strip()) else 0
        amt = _to_amount(f[2]) if len(f) > 2 else None
        joined = " ".join(f[2:])
        bal = None
        mb = re.match(r"^\s*([\d,]+\.\d{2})\b", joined)
        if mb:
            bal = _to_amount(mb.group(1))
        desc = _clean_text(joined)
        cp, role = _counterparty(desc)
        label, direction = TYPE_DIR.get(ttype, (ttype or "?", "?"))
        out.append(CleanTxn(sheet, seq, _parse_date(date_raw), ttype, direction,
                            amt, bal, cp, role, desc))
    # Reconstruct any lost per-transaction amount from running-balance deltas. GENERAL — triggers on
    # the STRUCTURAL condition (a row has a balance but no amount), not a specific sheet name, so it
    # works for any bank's export with that gap, not just the sampled "CHQ0" tab.
    if any(r.balance is not None and r.amount is None for r in out):
        out.sort(key=lambda r: r.seq)
        prev = None
        for r in out:
            if r.balance is not None and prev is not None and r.amount is None:
                r.amount = round(r.balance - prev, 2)
            if r.balance is not None:
                prev = r.balance
    return out


def clean_directory(tsv_dir: str) -> list[CleanTxn]:
    """Clean all *.tsv sheets in a directory (the sample export format)."""
    txns: list[CleanTxn] = []
    for fn in sorted(os.listdir(tsv_dir)):
        if not fn.lower().endswith(".tsv"):
            continue
        # utf-8-sig strips a BOM if present; errors="replace" keeps a stray Windows-1252 byte
        # from killing the read (legacy .tsv dev path — the production .xlsx path is ingest.py).
        with open(os.path.join(tsv_dir, fn), encoding="utf-8-sig", errors="replace", newline="") as fh:
            rows = list(csv.reader(fh, delimiter="\t"))
        txns.extend(clean_sheet(os.path.splitext(fn)[0], rows))
    return txns


_TXN_COLS = ("date", "type", "direction", "counterparty", "description")


def _amount_col(header: list[str]) -> int | None:
    """Find the money column, tolerant of real-world labels: 'Amount', 'Amount (CAD)',
    'Transaction Value', 'Amt', 'Value'. A real txn sheet must not be dropped just because
    its money column isn't literally named 'amount'."""
    # Prefer a column that actually says "amount"; only then fall back to amt/value variants.
    # Exclude "value date" (a ubiquitous bank DATE column) — it must never be read as the money
    # column, or amounts silently become unparseable/wrong.
    for i, h in enumerate(header):
        if "amount" in (h or "").strip().lower():
            return i
    for i, h in enumerate(header):
        hl = (h or "").strip().lower()
        if "date" in hl:
            continue
        if hl in ("amt", "amt.") or hl.startswith("value") or hl.endswith("value"):
            return i
    return None


def clean_workbook(xlsx_path: str) -> tuple[list[CleanTxn], list[str]]:
    """Read a CLEAN workbook (one sheet per account) with named columns:
    Date, Type, Amount, Direction, Counterparty, Description.
    Use this for a tidy extract or the generated sample; `clean_directory` is for the
    raw statement dump. Direction defaults from the type map if the column is absent.

    Returns (txns, warnings). A sheet with no detectable money column is NOT fatal: a
    cover/empty sheet is skipped silently, but a sheet that looks like data (txn-like headers
    or several populated columns) is skipped WITH a surfaced warning — never a silent drop, and
    never nuking the good sheets. The caller surfaces the warnings and, if zero rows come back,
    falls back to the hardened ingest path."""
    from openpyxl import load_workbook
    wb = load_workbook(xlsx_path, read_only=True, data_only=True)
    txns: list[CleanTxn] = []
    warnings: list[str] = []
    for ws in wb.worksheets:
        rows = ws.iter_rows(values_only=True)
        header = [str(h).strip().lower() if h is not None else "" for h in next(rows, [])]
        idx = {name: header.index(name) for name in _TXN_COLS if name in header}
        amt_i = _amount_col(header)
        if amt_i is None:
            # No money column. Distinguish a cover/empty sheet (skip quietly) from a data sheet
            # we couldn't parse (surface it — never silently drop real transactions).
            txnlike = [c for c in _TXN_COLS if c in idx]
            nonempty = [h for h in header if h]
            if len(txnlike) >= 2 or len(nonempty) >= 3:
                warnings.append(f"Sheet '{ws.title}' skipped — no amount/value column detected "
                                f"(headers: {nonempty}). Review this tab manually before sign-off.")
            continue                          # cover/empty sheet — skip quietly
        idx["amount"] = amt_i
        for seq, row in enumerate(rows, 1):
            def col(name):
                i = idx.get(name)
                return row[i] if i is not None and i < len(row) else None
            ttype = str(col("type") or "").strip().lower()
            amount = _to_amount(col("amount"))   # parse_amount handles int/float/Decimal/str -> exact Decimal
            direction = str(col("direction") or "").strip().upper()[:1]
            if direction not in ("C", "D", "N"):
                direction = TYPE_DIR.get(ttype, ("", "?"))[1]
            raw_date = col("date")
            # Always normalize to ISO (YYYY-MM-DD): a datetime cell via strftime, a text cell via
            # _parse_date — so month-bucketing (date[:7]) and date sorts can't be corrupted by a
            # locale string like "01/03/2026" slipping through unparsed.
            date = (raw_date.strftime("%Y-%m-%d") if hasattr(raw_date, "strftime")
                    else _parse_date(str(raw_date or "")))
            cp = str(col("counterparty") or "").strip()
            desc = str(col("description") or "")
            role = "column"
            if not cp:
                # Counterparty hardening: a clean workbook often has NO counterparty column (the
                # Evergreen-Fields case — 0 extracted), but the description carries "Email Transfer
                # To:/From:", "Description :" or "Ubtype". Fall back to the same extractor the raw
                # path uses so B3/B8/B9 (which ride on counterparties) aren't starved.
                cp, role = _counterparty(_clean_text(desc))
            txns.append(CleanTxn(ws.title, seq, date, ttype, direction, amount, None,
                                 cp, role, desc))
    wb.close()
    return txns, warnings


# Institutions / tax -> one CLEAN label each (not the whole memo string).
_INSTITUTION_MAP = [
    (re.compile(r"province of (british columbia|bc)|gov(ernment)? of bc|minister of finance", re.I),
     "Province of BC"),
    (re.compile(r"\bCRA\b|canada revenue|receiver general", re.I), "CRA"),
    (re.compile(r"\bGST\b|\bHST\b", re.I), "GST/HST"),
    (re.compile(r"corptxinst|corporate tax", re.I), "Corporate tax"),
    (re.compile(r"payroll tax|\bWCB\b|worksafe|income tax", re.I), "Payroll / WCB tax"),
]
_BRINKS = re.compile(r"\bbrinks", re.I)
# ATM / cash-deposit memo markers — any of these means a cash deposit through an ATM/network,
# not a named payer. Collapse the whole family to one "ATM / cash deposit" counterparty.
_ATM_CASH = re.compile(r"atm deposit|cdn exch|originatm|night deposit|cash deposit|card deposit",
                       re.I)
# internal / inter-account transfer memos (carry third-party member numbers / authorizer names)
# NOTE: must also match its OWN canonical output ("Inter-account transfer") so re-canonicalisation
# downstream is idempotent — else the hint reverts to external and B2/B10 fire on sweeps again.
_INTERNAL_XFER = re.compile(r"\bibnk\b|origin\s+ibnk|transfer\s+(out|in)\b|inter-?account|^member\s+\d{3,}", re.I)
# trailing statement reference numbers that make every line look unique ("... 8469",
# "... Book Balance 68233") — strip so the same payee collapses to one counterparty.
_REFNUM = re.compile(r"\s+(book\s+balance\s+)?\d{2,}\s*$", re.I)
# Only unambiguous multi-word memo lead-ins — a real company name won't start with these.
_MEMO_LEAD = re.compile(r"^(to cover|payment for|payment to|transfer to|transfer for|"
                        r"etransfer to|e-transfer to|to replace ck\s*#?\s*\d*\s*/?)"
                        r"[\s:#._-]*", re.I)


def _entity_core(entity_name: str) -> str:
    """The distinctive part of the member's own name (drops 'cannabis/ltd/inc' etc.),
    e.g. 'Acme Cannabis Ltd.' -> 'acme cannabis'. Used to fold the member's own
    stores and rent/cheque memos into one 'self' counterparty instead of re-screening them."""
    core = re.sub(r"\b(cannabis|ltd|inc|corp|incorporated|limited|co|holdings|group|the)\b\.?",
                  " ", entity_name or "", flags=re.I)
    core = re.sub(r"[^a-z0-9 ]", " ", core.lower())
    return re.sub(r"\s+", " ", core).strip()


# High threshold: own-name variants score 100 against the entity; the nearest similar-but-different
# cannabis co we tested ("Sky High Cannabis", sharing 'sky'+'cannabis') scored 82, so 90 cleanly
# separates. This catches the member's OWN account at ANOTHER institution (a bare own-name
# counterparty with no 'transfer out'/ibnk memo, which _INTERNAL_XFER can't see), WITHOUT the
# core-banking member-number map. A merely similar name stays external.
_NAME_SELF_THRESHOLD = 90


def _name_is_self(raw: str, entity_name: str, aliases: list[str] | None = None) -> bool:
    """True when the counterparty name resolves to the member's OWN name/alias by fuzzy
    structural match (not a substring, not a type code). Strips memo lead-ins first so
    'transfer to Summit Ridge' matches on the name, not the memo verb. Matches ONLY the
    entity's own name/aliases — owner/signatory names are handled as 'related_party' below."""
    from ..lookups.name_match import forms, score_forms
    cp = _MEMO_LEAD.sub("", raw or "").strip(" :\t-_")
    if len(re.sub(r"[^a-z0-9]", "", cp.lower())) < 4:
        return False
    cp_forms = forms(cp)
    for name in [entity_name, *(aliases or [])]:
        if name and score_forms(cp_forms, forms(name)) >= _NAME_SELF_THRESHOLD:
            return True
    return False


# Pure bank-memo boilerplate: a transaction-TYPE description carrying NO payee/payer entity. It lands
# in the counterparty field on the adaptive/LLM intake path (a description column read as the
# counterparty), where "Deposit", "Clearing Cheque - Origin clearings", "Pre-Authorized Debit -
# Incoming Description", "Post Amount (250.00) Fees (250.00)" then masquerade as named counterparties
# in §5/§6b (and draw a pointless licence check). The deterministic reader leaves these empty; we
# resolve them to NO counterparty so BOTH paths agree and only real parties appear. Checked AFTER the
# institution/self/related-party resolvers, so a real entity wrapped in boilerplate (a PAD to PROVINCE
# OF BC, an e-transfer to a named person) still resolves to that entity.
_BANK_BOILERPLATE = re.compile(
    r"\b("
    r"pre[-\s]?auth\w*|deposit\w*|withdrawal\w*|clearing\w*|cheque\w*|chq|check\w*|"
    r"post\s*amount|fee\w*|maintenance|service\s*charge\w*|origin\w*|ibnk|efdate|eft\w*|"
    r"tran\s*amo\w*|transaction\w*|incoming|outgoing|description|descr\w*|reversed|reversal\w*|"
    r"system|entry|generated|debit\w*|credit\w*|interac|e[-\s]?transfer\w*|email\s*transfer|"
    r"amount|ubtype|corptx\w*|batch\w*|settlement\w*|originach"
    r")\b", re.I)


def _is_pure_bank_boilerplate(s: str) -> bool:
    """True when `s` is a bank transaction-type description with no real entity name — after removing
    the boilerplate words and every digit/punctuation char, fewer than 3 letters remain."""
    residual = _BANK_BOILERPLATE.sub(" ", s)
    residual = re.sub(r"[^a-zA-Z]+", "", residual)
    return len(residual) < 3


def canonical_counterparty(raw: str, party_names: list[str],
                           entity_name: str = "") -> tuple[str, str]:
    """Collapse the free-text counterparty to a canonical name + a classification hint.
    hint is "" | "related_party" | "institution" | "self"."""
    s = (raw or "").strip()
    if not s:
        return "", ""
    s = _REFNUM.sub("", s).strip()          # drop trailing statement ref numbers first
    if not s:
        return "", ""
    # Brinks cash-in-transit (fragmented by date/route) -> one payee
    if _BRINKS.search(s):
        return "Brinks (cash deposit)", "institution"
    # ATM / cash deposits: the "Description:" is the ATM network / branch (e.g. "Kootenay Savings
    # Cu Trail", "Coast Capital Cu Sooke"), NOT a payer, and "Originatm#…" fragments every deposit
    # into a unique string. Left raw, one cash channel masquerades as many named "customers" and a
    # recurring cash stream looks like a recurring obligation. Collapse to ONE cash bucket.
    if _ATM_CASH.search(s):
        return "ATM / cash deposit", "cash"
    # institutions / tax / utilities -> clean canonical label. Checked BEFORE the internal-transfer
    # collapse because a tax/utility payment ("Utility Bill Payment - Origin ibnk Ubtype CRA GST")
    # routes through the same 'ibnk' rail but is NOT an inter-account transfer — it must resolve to
    # the institution (CRA), not be hidden in the transfer bucket.
    for rx, label in _INSTITUTION_MAP:
        if rx.search(s):
            return f"Institution: {label}", "institution"
    if s.startswith("UtilityBill:") or re.search(r"utility bill", s, re.I):
        lbl = s.split(":", 1)[1].strip() if s.startswith("UtilityBill:") else "Utilities"
        return f"Institution: {lbl}", "institution"
    # Internal / inter-account transfers ("...ibnk...", "Transfer out/in - Origin ...", bare
    # "member <number> ..."): these carry ANOTHER member's account number and sometimes an
    # authorizer's personal name ("Auth by: …"). Collapse to a clean channel label and DROP the
    # embedded third-party PII — it must not reach a client/regulator deliverable.
    if _INTERNAL_XFER.search(s):
        # own-account / inter-account sweeps are NOT a layering, pass-through or round-trip signal —
        # tag them 'self' so B2/B8/B10 and the explain-away gate treat them as known intra-network
        # movement (they were over-firing "review" on every multi-account member otherwise).
        # NOTE: transfers to genuinely RELATED businesses can hide in this bucket; resolving those
        # (e.g. Clarity/Hive) needs the core-banking member-number→name map (not in the txn data).
        return "Inter-account transfer", "self"
    low = s.lower()
    # the member's OWN / affiliated stores and its own rent/cheque memos
    core = _entity_core(entity_name)
    if len(core) >= 5 and core in low:
        return entity_name, "self"
    # own account at ANOTHER institution: a bare own-name counterparty (no 'transfer out'/ibnk
    # memo for _INTERNAL_XFER to catch, and core not a clean substring) still resolves to self by
    # fuzzy name-match against the entity's own name/aliases, with a high threshold. (Summit-Ridge's
    # BMO e-transfers showed counterparty 'Summit Ridge' and were mis-screened as an external retailer.)
    if _name_is_self(s, entity_name):
        return entity_name, "self"
    # related party (owner / signatory), even when wrapped in a memo
    for full in party_names:
        toks = full.lower().split()
        if not toks:
            continue
        first, last = toks[0], toks[-1]
        if (first in low and last in low) or low.strip() == first:
            return full, "related_party"
    # pure bank-memo boilerplate with no real entity (e.g. "Deposit", "Clearing Cheque - Origin
    # clearings", "Pre-Authorized Debit - Incoming Description") -> NO counterparty, matching the
    # deterministic reader. Must come AFTER the entity resolvers above so a real party wrapped in
    # boilerplate is kept; see _is_pure_bank_boilerplate.
    if _is_pure_bank_boilerplate(s):
        return "", ""
    # generic memo cleanup (preserve a trailing "Inc." etc. — only trim spaces/colons/dashes)
    cleaned = _MEMO_LEAD.sub("", s).strip(" :\t-_")
    return (cleaned or s), ""


# third-party PII that rides inside raw memos and must not reach the report / typologies / model
_PII_AUTHBY = re.compile(r"\bauth(?:oriz\w*)?\s*by\s*:?.*$", re.I)   # "Auth by: <name/number> ..."
_PII_MEMBER = re.compile(r"\bmember\s+\d{3,}\b", re.I)
_PII_LONGNUM = re.compile(r"\b\d{6,}\b")                             # account / member / tracer numbers


def redact_pii(s: str) -> str:
    """Strip third-party PII (authorizer names, member/account numbers) from a free-text memo."""
    if not s:
        return s
    s = _PII_AUTHBY.sub("", s)
    s = _PII_MEMBER.sub("member [redacted]", s)
    s = _PII_LONGNUM.sub("[redacted]", s)
    return re.sub(r"\s{2,}", " ", s).strip(" -:")


def normalize_counterparties(txns: list[CleanTxn], party_names: list[str] | None = None,
                             entity_name: str = "") -> list[CleanTxn]:
    """Rewrite each txn's counterparty to its canonical display name and redact third-party PII from
    the counterparty + description, so no raw bank memo (ATM branch ids, another member's account
    number, an authorizer's name) reaches the report, the typologies, or the model. Idempotent — the
    canonical label re-canonicalises to itself. Run once after load, before rollup/typologies."""
    party_names = party_names or []
    for t in txns:
        src = t.counterparty or t.desc or ""
        canon, hint = canonical_counterparty(src, party_names, entity_name)
        if canon:
            t.counterparty = canon
        # a cash/ATM or internal-transfer memo carries branch ids / member numbers / authorizer
        # names — replace the whole description with the clean channel label (drop the raw tail).
        if hint == "cash" or canon in ("Inter-account transfer", "Brinks (cash deposit)"):
            t.desc = canon
        else:
            t.desc = redact_pii(t.desc)
    return txns


# canonical transaction-type codes the YAML rules + TYPE_DIR understand. A code already in this set
# is left UNTOUCHED (so the sampled bank's export is a no-op); a foreign institution's code
# (DEP / WD / WIRE / CHK / ETFR …) is mapped so the five watched channels still fire.
_CANON_TYPES = set(TYPE_DIR) | {"fd", "mtsc", "mtsd", "oc"}
_TYPE_SYNONYM = {       # exact-token -> code; direction-dependent -> (credit_code, debit_code)
    "dep": "fd", "deposit": "fd", "cashdeposit": "fd", "atm": "fd", "cash": "fd",
    "wd": "to", "withdrawal": "to", "wdl": "to", "dr": "to", "cr": "fd",
    "wire": ("mtsc", "mtsd"), "swift": ("mtsc", "mtsd"), "wiretransfer": ("mtsc", "mtsd"),
    "etfr": ("emtc", "emtd"), "emt": ("emtc", "emtd"), "etransfer": ("emtc", "emtd"),
    "interac": ("emtc", "emtd"), "eft": ("emtc", "emtd"), "etr": ("emtc", "emtd"),
    "chk": ("da", "ck"), "chq": ("da", "ck"), "cheque": ("da", "ck"), "check": ("da", "ck"),
    "pad": "padi", "pac": "paci", "pap": "padi", "preauth": "padi",
    "bill": "ub", "utility": "ub", "billpay": "ub",
    "tfr": ("ti", "to"), "transfer": ("ti", "to"), "xfer": ("ti", "to"), "trf": ("ti", "to"),
}


def normalize_types(txns: list[CleanTxn]) -> list[CleanTxn]:
    """Map each txn's type to a canonical code the rules understand, so the five watched channels
    (e-transfer / wire / cash / cheque / large-single) fire for ANY bank's code set — not only the
    sampled institution's. A code already canonical is left untouched (no-op for the known format);
    an unknown code is mapped by exact-token synonym, else inferred from description + direction.
    Deterministic; sets no amount and no decision. Run once after load, before analysis."""
    from .adaptive_reader import _infer_type          # lazy: avoids a circular import
    for t in txns:
        code = re.sub(r"[^a-z]", "", (t.type or "").strip().lower())
        if code in _CANON_TYPES:
            continue                                   # already canonical — never corrupt it
        mapped = _TYPE_SYNONYM.get(code)
        if isinstance(mapped, tuple):
            mapped = mapped[0] if t.direction == "C" else mapped[1]
        if not mapped:
            inferred = _infer_type(((t.type or "") + " " + (t.desc or "")), t.direction)
            mapped = inferred if inferred != "txn" else ""
        if mapped:
            t.type = mapped
    return txns


def counterparty_rollup(txns: list[CleanTxn], party_names: list[str] | None = None,
                        entity_name: str = "") -> dict[str, dict]:
    party_names = party_names or []
    bykey: dict[str, dict] = {}
    display: dict[str, str] = {}
    for t in txns:
        if not t.counterparty:
            continue
        canon, hint = canonical_counterparty(t.counterparty, party_names, entity_name)
        if not canon:
            continue
        key = canon.casefold()              # case-insensitive dedupe ("Acme" == "acme")
        display.setdefault(key, canon)
        e = bykey.setdefault(key, {"n": 0, "credit": Decimal("0"), "debit": Decimal("0"),
                                   "other": Decimal("0"), "role": t.cp_role, "kind_hint": hint})
        e["n"] += 1
        a = abs(t.amount or 0)
        if t.direction == "C":
            e["credit"] += a
        elif t.direction == "D":
            e["debit"] += a
        else:
            e["other"] += a          # unknown/neutral direction — keep the money visible, never drop it
    return {display[k]: v for k, v in bykey.items()}      # re-key by display name
