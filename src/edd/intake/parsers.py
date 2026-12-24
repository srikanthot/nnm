"""Hardened, auditable value parsers for messy transaction exports.

Built from transaction-cleaning robustness research.
Every rule here is deterministic and traceable — for AML we must be able to explain
exactly how a raw string became a number, and flag anything ambiguous for a human
instead of silently guessing.

Design rules the research is unanimous on:
  • MONEY is exact: parse to decimal.Decimal, NEVER float. Float accumulates error over
    thousands of rows (0.1+0.2 != 0.3) — disqualifying when totals must tie to the cent.
    [Modern Treasury; Python decimal docs; Atomic Object]
  • LOCALE is resolved per value with an explicit hint, not guessed globally. When both
    separators are present the rightmost is the decimal (structurally unambiguous); a
    single-separator-with-3-trailing-digits case is genuinely ambiguous -> FLAG it.
    [Babel; the 500-formats + mainbook write-ups]
  • SIGN hides in many conventions: (), <>, leading/trailing minus, CR/DR/OD. Recognise
    all of them; never drop the sign. [Oracle EPM sign handling; DocuClipper]
  • TEXT is normalised: NFKC for digits/width-folding on the numeric path, NFC + strip
    zero-width/control chars for names. [Microsoft globalization; UTS#39; Di Cristofaro]
  • Nothing is silently dropped: a value we cannot parse returns a reason, for quarantine.
"""
from __future__ import annotations
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, date, timedelta
from decimal import Decimal, ROUND_HALF_UP, InvalidOperation

# --------------------------------------------------------------------------- #
# text normalisation                                                          #
# --------------------------------------------------------------------------- #
_ZERO_WIDTH = dict.fromkeys(map(ord, "​‌‍⁠﻿"), None)  # ZWSP/ZWNJ/ZWJ/WJ/BOM
_SPACES = "           \t"  # NBSP, thin, etc.

def clean_unicode(s: str) -> str:
    """NFC + strip zero-width/control chars + collapse all whitespace. For text/names.
    NFC (not NFKC) so 'café' (two encodings) compare equal without destroying content."""
    if s is None:
        return ""
    s = unicodedata.normalize("NFC", str(s))
    s = s.translate(_ZERO_WIDTH)
    s = "".join(ch for ch in s if ch == "\n" or unicodedata.category(ch)[0] != "C")  # drop control
    for sp in _SPACES:
        s = s.replace(sp, " ")
    return re.sub(r"\s+", " ", s).strip()


# --------------------------------------------------------------------------- #
# MONEY                                                                        #
# --------------------------------------------------------------------------- #
@dataclass
class Amount:
    value: Decimal | None          # exact, 2dp — None means not parseable
    raw: str                       # the original string, kept for audit
    currency: str = ""             # symbol/code seen, if any ('$', 'CAD', 'EUR'…)
    sign_source: str = ""          # how the sign was decided ('', 'paren', 'trailing-', 'DR', 'OD'…)
    ambiguous: bool = False        # parse relied on a guess a human should confirm
    reason: str = ""               # why it failed / why it's ambiguous

    def __bool__(self) -> bool:
        return self.value is not None


_CUR_SYMBOLS = "$€£¥₹₨¢₩₪₫₴₦"
_CUR_CODES = re.compile(r"\b(CAD|USD|EUR|GBP|AUD|JPY|CHF|CNY|INR|MXN|HKD|NZD|SGD|ZAR)\b", re.I)
_NEG_WORDS = re.compile(r"\b(OD|O/D|OVERDRAWN|OVERDRAFT)\b", re.I)
_DIGITS_ONLY = re.compile(r"[0-9]")

def parse_amount(raw, decimal_hint: str | None = ".") -> Amount:
    """Parse one money cell to an exact Decimal, or return a reason it couldn't.

    decimal_hint = the decimal separator the SOURCE uses ('.' for en-CA Canadian data,
    ',' for European). It only decides the genuinely-ambiguous single-separator case; a
    value whose structure contradicts the hint (e.g. '1.234,56' when hint='.') is parsed
    by structure AND flagged, so an EU file fed into an en-CA pipeline is caught, not
    silently corrupted. Pass None to force every ambiguous case to flag."""
    if raw is None:
        return Amount(None, "", reason="empty")
    # numeric cell straight from a workbook — trust the value, just make it exact.
    if isinstance(raw, bool):
        return Amount(None, str(raw), reason="boolean, not an amount")
    if isinstance(raw, (int, Decimal)):
        return Amount(Decimal(raw).quantize(Decimal("0.01"), ROUND_HALF_UP), str(raw))
    if isinstance(raw, float):
        # a float already lost precision; recover the shortest decimal via repr(str).
        d = Decimal(str(raw)).quantize(Decimal("0.01"), ROUND_HALF_UP)
        return Amount(d, repr(raw))

    original = str(raw)
    s = clean_unicode(original)
    if not s:
        return Amount(None, original, reason="empty")
    s = unicodedata.normalize("NFKC", s)          # fold full-width digits etc. on numeric path

    neg = False
    sign_source = ""
    currency = ""

    # currency symbols / codes (record, then remove)
    for sym in _CUR_SYMBOLS:
        if sym in s:
            currency = sym; s = s.replace(sym, "")
    mcode = _CUR_CODES.search(s)
    if mcode:
        currency = currency or mcode.group(0).upper()
        s = _CUR_CODES.sub("", s)

    # negative conventions (any one of them)
    if _NEG_WORDS.search(s):
        neg = True; sign_source = "OD"; s = _NEG_WORDS.sub("", s)
    if ("(" in s and ")" in s):
        neg = True; sign_source = sign_source or "paren"; s = s.replace("(", "").replace(")", "")
    if ("<" in s and ">" in s):
        neg = True; sign_source = sign_source or "angle"; s = s.replace("<", "").replace(">", "")
    m_drcr = re.search(r"\b(DR|CR)\b", s, re.I)   # DR=debit(-), CR=credit(+). Polarity is the
    if m_drcr:                                     # banking standard; flagged so a source whose
        tag = m_drcr.group(1).upper()              # convention differs can be caught per-source.
        if tag == "DR":
            neg = True; sign_source = sign_source or "DR"
        else:
            sign_source = sign_source or "CR"
        s = re.sub(r"\b(DR|CR)\b", "", s, flags=re.I)
    s = s.strip()
    if s.endswith("-"):                            # trailing minus
        neg = True; sign_source = sign_source or "trailing-"; s = s[:-1].strip()
    if s.startswith("-"):
        neg = True; sign_source = sign_source or "leading-"; s = s[1:].strip()

    if not _DIGITS_ONLY.search(s):
        return Amount(None, original, currency=currency, reason="no digits")

    # strip grouping that is NEVER a decimal separator: apostrophe (Swiss) and spaces.
    s = s.replace("'", "").replace("’", "").replace(" ", "")

    ambiguous = False
    amb_reason = ""
    has_c, has_d = "," in s, "." in s
    if has_c and has_d:
        # both present -> the RIGHTMOST is the decimal separator (structurally unambiguous).
        dec = "," if s.rfind(",") > s.rfind(".") else "."
        grp = "." if dec == "," else ","
        s = s.replace(grp, "")
        s = s.replace(dec, ".")
        if decimal_hint and dec != decimal_hint:
            ambiguous = True
            amb_reason = f"number uses '{dec}' as decimal but source expected '{decimal_hint}' (locale mismatch)"
    elif has_c or has_d:
        sep = "," if has_c else "."
        count = s.count(sep)
        after = len(s.split(sep)[-1])
        if count > 1:
            s = s.replace(sep, "")                 # repeated -> grouping -> integer
        elif decimal_hint is not None:
            if sep == decimal_hint:
                s = s.replace(sep, ".")            # hinted decimal
            else:
                if after == 3:
                    s = s.replace(sep, "")         # hinted grouping, 3 digits -> drop
                else:
                    s = s.replace(sep, ".")        # not 3 digits -> must be decimal; trust structure
                    ambiguous = True
                    amb_reason = f"'{sep}{s.split('.')[-1]}' not grouping-shaped though source expected '{decimal_hint}' decimal"
        else:  # no hint -> apply structure, flag the 3-digit ambiguity
            if after == 3:
                ambiguous = True; amb_reason = f"single '{sep}' with 3 trailing digits is ambiguous (1{sep}234)"
                s = s.replace(sep, "")             # default to grouping, but flagged
            else:
                s = s.replace(sep, ".")
    # else: pure integer string, nothing to do

    try:
        v = Decimal(s)
    except (InvalidOperation, ValueError):
        return Amount(None, original, currency=currency, sign_source=sign_source,
                      reason=f"unparseable number {s!r}")
    if neg:
        v = -v
    # flag >2dp (bank amounts are 2dp; more places => a misread decimal separator)
    q = v.quantize(Decimal("0.01"), ROUND_HALF_UP)
    if v != q and not ambiguous:
        ambiguous = True
        amb_reason = f"more than 2 decimal places ({v}) — possible decimal-separator misread"
    return Amount(q, original, currency=currency, sign_source=sign_source,
                  ambiguous=ambiguous, reason=amb_reason)


# --------------------------------------------------------------------------- #
# DATES                                                                        #
# --------------------------------------------------------------------------- #
@dataclass
class DateParse:
    iso: str                       # 'YYYY-MM-DD' or ''
    raw: str = ""
    fmt: str = ""                  # how it was read ('iso','dmy-slash','excel-serial'…)
    ambiguous: bool = False
    reason: str = ""

    def __bool__(self) -> bool:
        return bool(self.iso)


_MONTHS = {m.lower(): i for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], 1)}
_MONTHS_FULL = {m.lower(): i for i, m in enumerate(
    ["January", "February", "March", "April", "May", "June", "July", "August",
     "September", "October", "November", "December"], 1)}
_EXCEL_EPOCH = date(1899, 12, 30)       # Excel's day 0 (with the 1900 leap-year bug baked in)

def _yyyy(y: int) -> int:
    if y >= 100:
        return y
    return 2000 + y if y <= 68 else 1900 + y   # 2-digit pivot (POSIX-style)

def parse_date(raw, dayfirst_hint: bool | None = None) -> DateParse:
    """Parse a date cell to ISO 'YYYY-MM-DD', or return a reason it couldn't.

    dayfirst_hint resolves the irreducibly-ambiguous all-numeric slash case (03/04/2024):
    True = DD/MM (intl), False = MM/DD (US), None = assume ISO/intl order but FLAG it.
    A component > 12 disambiguates on its own regardless of the hint."""
    if raw is None:
        return DateParse("", "", reason="empty")
    if isinstance(raw, datetime):
        return DateParse(raw.date().isoformat(), str(raw), fmt="datetime")
    if isinstance(raw, date):
        return DateParse(raw.isoformat(), str(raw), fmt="date")

    s = clean_unicode(raw).strip().strip('"')
    if not s:
        return DateParse("", str(raw), reason="empty")

    # Excel serial date (a bare integer in a plausible calendar range ~1954–2064).
    if re.fullmatch(r"\d{4,5}", s):
        n = int(s)
        if 20000 <= n <= 60000:
            d = _EXCEL_EPOCH + timedelta(days=n)
            return DateParse(d.isoformat(), s, fmt="excel-serial", ambiguous=True,
                             reason="interpreted a bare integer as an Excel date serial")

    # datetime string from a workbook: 'YYYY-MM-DD 00:00:00'
    m = re.match(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})[ T]\d", s)
    if m:
        y, mo, d = map(int, m.groups())
        return _mk(y, mo, d, s, "datetime-str")

    # ISO 'YYYY-MM-DD' or 'YYYY/MM/DD'
    m = re.fullmatch(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", s)
    if m:
        y, mo, d = map(int, m.groups())
        return _mk(y, mo, d, s, "iso")

    # compact bank formats: 01Jan2024 / 1-Jan-24 / 1-Jan-2024
    m = re.fullmatch(r"(\d{1,2})[-/ ]?([A-Za-z]{3,})[-/ ]?(\d{2,4})", s)
    if m and m.group(2)[:3].lower() in _MONTHS:
        d = int(m.group(1)); mo = _MONTHS[m.group(2)[:3].lower()]; y = _yyyy(int(m.group(3)))
        return _mk(y, mo, d, s, "dMy-compact")

    # 'Jan 15, 2024' / 'January 15, 2024'
    m = re.fullmatch(r"([A-Za-z]{3,})\.?\s+(\d{1,2}),?\s+(\d{2,4})", s)
    if m and m.group(1)[:3].lower() in _MONTHS:
        mo = _MONTHS[m.group(1)[:3].lower()]; d = int(m.group(2)); y = _yyyy(int(m.group(3)))
        return _mk(y, mo, d, s, "Mdy-long")

    # all-numeric slash/dot/dash: dd/mm/yyyy vs mm/dd/yyyy (ambiguous)
    m = re.fullmatch(r"(\d{1,2})[-/.](\d{1,2})[-/.](\d{2,4})", s)
    if m:
        a, b, y = int(m.group(1)), int(m.group(2)), _yyyy(int(m.group(3)))
        amb = False; reason = ""
        if a > 12 and b <= 12:
            d, mo = a, b                      # unambiguous: first is day
        elif b > 12 and a <= 12:
            mo, d = a, b                      # unambiguous: second is day
        elif dayfirst_hint is True:
            d, mo = a, b
        elif dayfirst_hint is False:
            mo, d = a, b
        else:
            d, mo = a, b                      # default day-first, but FLAG
            amb = True; reason = "ambiguous numeric date (dd/mm vs mm/dd) — assumed day-first"
        r = _mk(y, mo, d, s, "numeric-slash")
        if r.iso:
            r.ambiguous = r.ambiguous or amb; r.reason = r.reason or reason
        return r

    return DateParse("", str(raw), reason=f"unrecognised date format {s!r}")


def _mk(y: int, mo: int, d: int, raw: str, fmt: str) -> DateParse:
    try:
        return DateParse(date(y, mo, d).isoformat(), raw, fmt=fmt)
    except ValueError:
        return DateParse("", raw, reason=f"invalid calendar date y={y} m={mo} d={d}")


# --------------------------------------------------------------------------- #
# total/subtotal-row detector (these are NOT transactions — counting them double-counts) #
# --------------------------------------------------------------------------- #
_TOTAL_WORDS = re.compile(
    r"\b(sub\s*total|subtotal|total|balance\s+(carried|brought)\s+forward|"
    r"carried\s+forward|brought\s+forward|closing\s+balance|opening\s+balance|"
    r"grand\s+total|c/?f|b/?f|ending\s+balance|beginning\s+balance)\b", re.I)

def looks_like_total_row(cells: list[str]) -> bool:
    """True if a row is a subtotal/running-total/balance line rather than a transaction.
    [failure modes 1.5, 1.6, 1.13 — the highest-impact double-count risks]"""
    joined = clean_unicode(" ".join(str(c) for c in cells)).lower()
    return bool(_TOTAL_WORDS.search(joined))


if __name__ == "__main__":
    # adversarial self-test — same battery the current code failed 8/15 + 8/10 on.
    money = [("1,234.56", "1234.56"), ("$1,234.56", "1234.56"), ("(1,234.56)", "-1234.56"),
             ("-1234.56", "-1234.56"), ("1.234,56", "1234.56"), ("1 234,56", "1234.56"),
             ("1 234.56", "1234.56"), ("1234.56-", "-1234.56"), ("1234.56 CR", "1234.56"),
             ("1234.56 DR", "-1234.56"), ("1,234.56 OD", "-1234.56"), ("1'234.56", "1234.56"),
             ("1234.5", "1234.50"), ("1234", "1234.00"), ("12,34,567.89", "1234567.89")]
    okm = 0
    for raw, want in money:
        got = parse_amount(raw, decimal_hint=".")
        gv = str(got.value) if got.value is not None else "None"
        flag = " [AMBIG]" if got.ambiguous else ""
        ok = gv == want
        okm += ok
        print(f"  [{'PASS' if ok else 'FAIL'}] {raw!r:<16} -> {gv:<12} want {want}{flag}")
    print(f"MONEY: {okm}/{len(money)}\n")
    dates = [("01Jan2024", "2024-01-01"), ("1-Jan-24", "2024-01-01"), ("2024-01-15", "2024-01-15"),
             ("2024-01-15 00:00:00", "2024-01-15"), ("01/15/2024", "2024-01-15"),
             ("15/01/2024", "2024-01-15"), ("2024/01/15", "2024-01-15"), ("15 Jan 2024", "2024-01-15"),
             ("Jan 15, 2024", "2024-01-15"), ("45306", "2024-01-15")]
    okd = 0
    for raw, want in dates:
        got = parse_date(raw)
        ok = got.iso == want
        okd += ok
        flag = " [AMBIG]" if got.ambiguous else ""
        print(f"  [{'PASS' if ok else 'FAIL'}] {raw!r:<22} -> {got.iso or 'None':<12} want {want}{flag}")
    print(f"DATES: {okd}/{len(dates)}")
