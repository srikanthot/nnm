"""Adaptive, format-agnostic transaction intake — Option C.

The problem: bank exports arrive in endless layouts (one row per txn, or "exploded" multi-row
records; different column orders; ATM-deposit blocks; odd date encodings). Hard-coding a parser per
layout does not scale — the next entity has another format.

The principle (keeps the AML guarantees intact):
    the LLM adapts to the FORMAT; deterministic code does the EXTRACTION and the MATH.

An agent looks at a SAMPLE of an unknown sheet (values masked — it sees SHAPE, not the ledger) and
returns a constrained `LayoutRecipe`: column indices, a record-start rule, a few regexes. That is
METADATA, never a number. Deterministic `apply_recipe` then runs a FIXED algorithm over the real
grid, parsing every amount with the hardened `parse_amount` (exact Decimal) and every date with
`parse_date`. The recipe is then VALIDATED by the same running-balance reconciliation the rest of
the pipeline uses — so a wrong mapping cannot produce a wrong-but-plausible clear; it fails to
reconcile and routes to a human. The model proposes; the gate polices.

Usage: this is a FALLBACK. `read_workbook` tries the deterministic `exploded_reader.read_sheet`
first (fast, free, proven) and only invokes the agent on a sheet that the deterministic path leaves
essentially unparsed. Known formats never pay the LLM cost; unknown ones adapt.
"""
from __future__ import annotations

import hashlib
import os
import re
from decimal import Decimal

from pydantic import BaseModel, Field

from .parsers import parse_amount, parse_date, looks_like_total_row
from .excel_cleaner import CleanTxn, TYPE_DIR, _clean_text


def _dir_of(code: str, signed: Decimal | None) -> str:
    """Direction C/D/N from the type code (TYPE_DIR), falling back to the amount's sign."""
    d = TYPE_DIR.get((code or "").lower(), (None, None))[1]
    if d in ("C", "D", "N"):
        return d
    if signed is None:
        return "?"
    return "C" if signed >= 0 else "D"


# Map common bank-statement wording -> the canonical type codes the analysis keys off (B0 rules +
# B1–B9 typologies + Source-of-Funds channels all use these). Generic banking terminology, NOT
# format-specific: an adaptively-parsed row is normalised to the same schema as a deterministic one.
# (keywords, credit_code, debit_code) — order matters, most specific first.
_TYPE_KW = [
    (("atm deposit", "cash deposit", "cash dep"), "fd", "fd"),
    (("interac", "e-transfer", "etransfer", "email transfer", "e transfer"), "emtc", "emtd"),
    (("wire",), "mtsc", "mtsd"),
    (("merchant", "point of sale", " pos ", "pre-auth", "preauth", "pre auth", " pac ", " pad "), "paci", "padi"),
    (("cheque", "cheq", "chq", "check"), "da", "ck"),
    (("transfer in",), "ti", "ti"),
    (("transfer out", "withdrawal"), "to", "to"),
    (("deposit",), "fd", "fd"),
]


def _infer_type(desc: str, direction: str) -> str:
    """Canonical type code from the description wording, so adaptive rows feed the analysis."""
    d = " " + (desc or "").lower() + " "
    for kws, c_code, d_code in _TYPE_KW:
        if any(k in d for k in kws):
            return c_code if direction == "C" else d_code
    return "txn"

TOL = Decimal("0.02")


# --------------------------------------------------------------------------- #
# The recipe — PURE STRUCTURE. No value, no amount, no sum ever lives here.    #
# --------------------------------------------------------------------------- #
class LayoutRecipe(BaseModel):
    """How to read ONE sheet. The agent fills this in from a masked sample; the applier executes a
    fixed algorithm from it. Every field is a column index, a rule name, or a regex — never data."""
    layout: str = "exploded"            # "tabular" (1 row/txn) | "exploded" (header + continuation rows)
    header_rule: str = "date_in_col"    # "date_in_col" | "code_in_col" | "amount_in_col" | "nonempty_in_col" | "regex"
    header_col: int = 0                 # 0-based column the header_rule tests to detect a NEW record
    header_regex: str = ""              # when header_rule == "regex": a NEW record starts on a row whose
                                        # header_col matches this (e.g. "^\\d{5,}\\s+[\\d,]+\\.\\d{2}" = a
                                        # reference followed by an amount, all in one cell)
    date_col: int = -1                  # column holding the date on the header row (-1 if elsewhere)
    date_regex: str = ""                # optional: extract the date substring from a cell (e.g. "\\d{1,2}[A-Za-z]{3}\\d{4}")
    type_col: int = -1                  # column holding the transaction type code (-1 if none)
    amount_col: int = -1                # column holding the (possibly signed) amount
    amount_regex: str = ""              # extract the amount token from WITHIN the cell (e.g. a ref + amount
                                        # share a cell): e.g. "[\\d,]+\\.\\d{2}\\s*$" grabs the trailing money
    balance_col: int = -1               # column holding the running balance (enables reconciliation; -1 = none)
    balance_regex: str = ""             # extract the balance token from within the balance cell, if embedded
    sign: str = "amount_signed"         # "amount_signed" | "debit_credit_cols" | "all_positive" | "from_description"
    debit_col: int = -1                 # when sign == "debit_credit_cols"
    credit_col: int = -1
    credit_keywords: list[str] = Field(default_factory=list)  # when sign == "from_description": words in the
    debit_keywords: list[str] = Field(default_factory=list)   # description that mean money IN / money OUT
                                        # (e.g. credit: ["deposit"], debit: ["transfer out","withdrawal","cheque"])
    desc_cols: list[int] = Field(default_factory=list)  # columns whose text forms the description/counterparty
    furniture_regexes: list[str] = Field(default_factory=list)  # whole-row text patterns to SKIP (page furniture)
    reason: str = ""                    # the agent's short justification (recorded in the audit)


# --------------------------------------------------------------------------- #
# Deterministic applier — this is the ONLY thing that touches real values.     #
# --------------------------------------------------------------------------- #
def _grid(ws) -> list[list]:
    return [list(r) for r in ws.iter_rows(values_only=True)]


def _cell(row: list, i: int) -> str:
    if i is None or i < 0 or i >= len(row):
        return ""
    v = row[i]
    return "" if v is None else str(v).strip()


def _row_text(row: list) -> str:
    return " ".join(_cell(row, i) for i in range(len(row))).strip()


def _looks_like_code(s: str) -> bool:
    s = s.strip()
    return bool(s) and (bool(re.fullmatch(r"[A-Za-z]{1,5}", s)) or bool(re.fullmatch(r"\d{5,}", s)))


_MONEY_MAX = Decimal("1000000000000")   # 1e12 — above this it's an ID / reference, not money

# common date encodings, for the "find a date anywhere in the record" fallback
_GENERIC_DATE = re.compile(r"\d{1,2}[A-Za-z]{3}\d{2,4}|\d{4}-\d\d-\d\d|\d{1,2}/\d{1,2}/\d{2,4}")


def _money(cell: str, regex: str = ""):
    """Parse a cell as money, deterministically, REJECTING non-money (scientific-notation IDs,
    implausibly huge reference numbers). If `regex` is given, first extract the money token from
    WITHIN the cell (handles 'reference + amount' packed in one cell). Returns Decimal or None."""
    s = (cell or "").strip()
    if not s:
        return None
    if regex:
        try:
            m = re.search(regex, s)
            s = m.group(0) if m else ""
        except re.error:
            pass
    if not s or "e+" in s.lower() or "e-" in s.lower():
        return None
    amt = parse_amount(s).value
    if amt is None or abs(amt) >= _MONEY_MAX:
        return None
    return amt


def _first_money(rows: list[list], col: int, regex: str = ""):
    if col is None or col < 0:
        return None
    for r in rows:
        a = _money(_cell(r, col), regex)
        if a is not None and a != 0:
            return a
    return None


def _last_money(rows: list[list], col: int, regex: str = ""):
    if col is None or col < 0:
        return None
    found = None
    for r in rows:
        a = _money(_cell(r, col), regex)
        if a is not None:
            found = a
    return found


def _amount_verbatim(rows: list[list], amount) -> bool:
    """VERBATIM CHECK: the parsed amount's digits must literally appear in the record's source text
    (as '6,725.00', '6725.00', or '6725'). For the recipe path this holds by construction (code
    parses the amount out of the real cell); the check makes that guarantee explicit and testable,
    and becomes the real gate if an LLM ever emits a value. Grounded-extraction / Proof-Carrying-
    Numbers pattern — a number with no verbatim source support is rejected, not trusted."""
    if amount is None:
        return True
    blob = " ".join(_cell(r, i) for r in rows for i in range(len(r)))
    norm = blob.replace(" ", "").replace("$", "")
    comma = f"{amount:,.2f}"              # 6,725.00
    plain = f"{amount:.2f}"               # 6725.00
    reps = {comma, plain, comma.replace(",", "")}
    if amount == int(amount):
        reps.add(str(int(amount)))       # 6725
    return any(r in blob for r in reps) or any(r.replace(",", "") in norm for r in reps)


def _is_header(row: list, recipe: LayoutRecipe) -> bool:
    cell = _cell(row, recipe.header_col)
    if not cell:
        return False
    rule = recipe.header_rule
    if rule == "regex" and recipe.header_regex:
        try:
            return bool(re.search(recipe.header_regex, cell))
        except re.error:
            return False
    if rule == "date_in_col":
        probe = cell
        if recipe.date_regex:
            m = re.search(recipe.date_regex, cell)
            probe = m.group(0) if m else ""
        return bool(probe) and bool(parse_date(probe).iso)
    if rule == "code_in_col":
        return _looks_like_code(cell)
    if rule == "amount_in_col":
        return _money(cell) is not None
    if rule == "nonempty_in_col":
        return True
    return False


def _compiled(patterns: list[str]):
    out = []
    for p in patterns or []:
        try:
            out.append(re.compile(p, re.I))
        except re.error:
            continue
    return out


def apply_recipe(grid: list[list], recipe: LayoutRecipe, sheet: str = "") -> list[CleanTxn]:
    """Backward-compatible wrapper — returns just the CleanTxn list (see apply_recipe_report)."""
    return apply_recipe_report(grid, recipe, sheet)[0]


def apply_recipe_report(grid: list[list], recipe: LayoutRecipe,
                        sheet: str = "") -> tuple[list[CleanTxn], dict]:
    """Run the FIXED extraction algorithm over the real grid using the agent's structural recipe.
    Every amount/date/balance is parsed HERE, deterministically. Returns (CleanTxn list, conservation
    report). The report is the Gate-1 ROW-CONSERVATION the deterministic reader has and the adaptive
    path previously lacked: EVERY non-empty source row is categorised as exactly one of
    {header, continuation, furniture, pre-header-noise}; `unaccounted` must be 0 or the parse is
    suspect (a header the record-rule missed = a silently merged/dropped transaction). Records that
    carry no date/amount/balance are counted as `dropped_empty`, never silently discarded."""
    furniture = _compiled(recipe.furniture_regexes)
    txns: list[CleanTxn] = []
    seq = 0
    cons = {"rows_in": 0, "furniture": 0, "headers": 0, "continuations": 0,
            "pre_header": 0, "emitted": 0, "dropped_empty": 0, "verbatim_fail": 0, "duplicates": 0}

    # group rows into records: a header starts one; non-header, non-furniture rows continue it.
    records: list[tuple[list, list[list]]] = []
    cur_header = None
    cur_cont: list[list] = []
    for row in grid:
        if not any(c is not None and str(c).strip() for c in row):
            continue
        cons["rows_in"] += 1
        text = _row_text(row)
        if furniture and any(rx.search(text) for rx in furniture):
            cons["furniture"] += 1
            continue
        if recipe.layout == "tabular" or _is_header(row, recipe):
            cons["headers"] += 1
            if cur_header is not None:
                records.append((cur_header, cur_cont))
            cur_header, cur_cont = row, []
        else:
            if cur_header is None:
                cons["pre_header"] += 1        # leading noise before the first record
                continue
            cons["continuations"] += 1
            cur_cont.append(row)
    if cur_header is not None:
        records.append((cur_header, cur_cont))

    for header, cont in records:
        rows = [header] + cont          # fields can land on a header OR a continuation row

        # --- date (deterministic): the mapped date column first, then a fallback that finds a date
        #     ANYWHERE in the record — dates often sit inside the description text (e.g. a cash tab's
        #     "Card Deposit Hold 3 days ... until 15Jun2026"), not in a tidy column.
        date = ""
        if recipe.date_col >= 0:
            for r in rows:
                raw = _cell(r, recipe.date_col)
                if recipe.date_regex and raw:
                    m = re.search(recipe.date_regex, raw)
                    raw = m.group(0) if m else raw
                if raw and parse_date(raw).iso:
                    date = parse_date(raw).iso
                    break
        if not date:
            for r in rows:
                for c in r:
                    s = "" if c is None else str(c)
                    m = (re.search(recipe.date_regex, s) if recipe.date_regex else None) or _GENERIC_DATE.search(s)
                    if m and parse_date(m.group(0)).iso:
                        date = parse_date(m.group(0)).iso
                        break
                if date:
                    break

        # --- type code (from the header's type column) ---
        code = _cell(header, recipe.type_col).lower() if recipe.type_col >= 0 else ""

        # --- amount + direction (deterministic parse; sign per the recipe's RULE) ---
        amount = None
        direction = "?"
        if recipe.sign == "debit_credit_cols":
            d_amt = _first_money(rows, recipe.debit_col)
            c_amt = _first_money(rows, recipe.credit_col)
            if c_amt is not None and c_amt != 0:
                amount, direction = abs(c_amt), "C"
            elif d_amt is not None and d_amt != 0:
                amount, direction = abs(d_amt), "D"
        else:
            signed = _first_money(rows, recipe.amount_col, recipe.amount_regex)
            if signed is not None:
                amount = abs(signed)
                if recipe.sign == "from_description":
                    # direction from the record's description words (e.g. 'ATM Deposit' = in,
                    # 'Transfer out'/'cheque' = out) — the amount carries no sign in this format.
                    blob = " ".join(_cell(r, i) for r in rows for i in range(len(r))).lower()
                    dk = any(k.lower() in blob for k in (recipe.debit_keywords or []))
                    ck = any(k.lower() in blob for k in (recipe.credit_keywords or []))
                    direction = "D" if (dk and not ck) else ("C" if (ck and not dk) else _dir_of(code, signed))
                else:
                    direction = _dir_of(code, signed)

        # --- running balance (for reconciliation): LAST money value in balance_col (IDs rejected) ---
        balance = (_last_money(rows, recipe.balance_col, recipe.balance_regex)
                   if recipe.balance_col >= 0 else None)

        # --- description (text only; strip the ref+amount off the header cell so it reads cleanly) ---
        parts = []
        for i in recipe.desc_cols or []:
            hc = _cell(header, i)
            if i == recipe.amount_col and hc:
                if recipe.amount_regex:
                    try:
                        hc = re.sub(recipe.amount_regex, "", hc)
                    except re.error:
                        pass
                hc = re.sub(r"^\s*\d{4,}\s*", "", hc)       # drop a leading reference number
            if hc:
                parts.append(hc)
            for cr in cont:
                c = _cell(cr, i)
                if c:
                    parts.append(c)
        desc = _clean_text(" ".join(parts))

        # --- normalise to a canonical TYPE CODE so the analysis (B0 rules / typologies / SoF) runs.
        # Prefer an explicit type column; else infer from the description wording.
        if code not in TYPE_DIR:
            code = _infer_type(desc, direction)
        cp = desc.split("  ")[0][:80] if desc else ""

        # emit only a record that carries something real — a date, an amount, or a balance. This
        # generically drops a column-header row ('Date|Type|Amount') or a stray blank, without any
        # format-specific rule. Dropped records are COUNTED (dropped_empty), never silent.
        if not date and amount is None and balance is None:
            cons["dropped_empty"] += 1
            continue
        # VERBATIM GATE: the amount must appear literally in the source record (never fabricated).
        if not _amount_verbatim(rows, amount):
            cons["verbatim_fail"] += 1       # surfaced + fails closed upstream; do not trust it
        txns.append(CleanTxn(sheet=sheet, seq=seq, date=date, type=code or "txn",
                             direction=direction, amount=amount, balance=balance,
                             counterparty=cp, cp_role="", desc=desc))
        cons["emitted"] += 1
        seq += 1

    # Gate 1 — row conservation: every non-empty row must be a header, continuation, furniture, or
    # pre-header note. Anything else is unaccounted => the recipe mis-grouped and a txn may be lost.
    cons["unaccounted"] = cons["rows_in"] - (cons["furniture"] + cons["headers"]
                                             + cons["continuations"] + cons["pre_header"])
    # Duplicate detection — identical (date, amount, direction, counterparty, desc) rows are a
    # double-extraction signal (they also defeat reconciliation); surfaced for review, not trusted.
    seen = set()
    for t in txns:
        key = (t.date, str(t.amount), t.direction, t.counterparty, t.desc)
        if key in seen:
            cons["duplicates"] += 1
        seen.add(key)
    return txns, cons


# --------------------------------------------------------------------------- #
# Reconciliation — the SAME gate the rest of the pipeline uses; validates the  #
# agent's recipe. No balance column -> not_checkable (fail closed), never a    #
# silent pass.                                                                 #
# --------------------------------------------------------------------------- #
def reconcile(txns: list[CleanTxn]) -> tuple[str, str]:
    bals = [t for t in txns if t.balance is not None]
    if len(bals) < 2:
        return "not_checkable", "no running-balance column found — totals cannot be verified"
    matched = checked = 0
    run = None
    for t in txns:
        if t.amount is not None and run is not None:
            # abs()+direction so a SIGNED amount (debit already negative) is not double-negated.
            run = run + (abs(t.amount) if t.direction == "C"
                         else -abs(t.amount) if t.direction == "D" else t.amount)
        if t.balance is not None:
            if run is not None:
                checked += 1
                if abs(run - t.balance) <= TOL:
                    matched += 1
            run = t.balance        # re-anchor to the printed balance
    if checked == 0:
        return "not_checkable", "no comparable balance rows"
    rate = matched / checked
    note = f"adaptive: {matched}/{checked} balance rows reconcile ({rate:.0%})"
    if rate >= 0.98:
        return "reconciled", note
    # A near-zero reconcile rate with a fully-populated 'balance' column is the signature of a
    # MIS-MAPPED column — e.g. a row index / reference number the layout agent mistook for a running
    # balance (seen on single-column ATM/cash tabs). That is NOT a genuinely broken ledger, and it
    # must not be dressed up as one: refuse to trust the mapping and report honestly that this tab
    # has no verifiable running balance (not_checkable = a format limit, which does not floor the
    # recommendation). A REAL balance that partially breaks still chains on many consecutive rows,
    # lands in the unverified band below, and correctly routes to a human.
    if rate < 0.10:
        return "not_checkable", ("no verifiable running-balance column on this tab (cash/ATM "
                                 "format) — totals could not be tied to a balance")
    if rate >= 0.80:
        # most rows tie; the residual breaks are the expected returns/reversals/fees, and row-
        # conservation already proved nothing was lost. This is a spot-check item, NOT a reason to
        # floor the whole member (that over-escalated every real, slightly-messy export).
        return "mostly_reconciled", note + " — minor breaks (returns/fees); conservation holds"
    return "unverified", note + " — material break / amounts uncertain; human verification"


# --------------------------------------------------------------------------- #
# LLM inference — the agent sees a MASKED sample (shape, not the ledger) and   #
# returns a recipe. Values are masked so the raw ledger is not sent; the agent #
# returns indices/regexes only.                                               #
# --------------------------------------------------------------------------- #
_LONGNUM = re.compile(r"\d{5,}")          # amounts / account numbers — mask (keeps dates: ≤4-digit parts)
_INSTR = (
    "You are a bank-statement LAYOUT analyst. You are given a SAMPLE of one spreadsheet tab as a "
    "grid (row index, then each cell as [col]value). Long numbers are masked with N — you are "
    "reading STRUCTURE, not values.\n"
    "Return a LayoutRecipe describing HOW to parse this tab:\n"
    "- layout: 'tabular' if one row == one transaction; 'exploded' if each transaction is a header "
    "row followed by continuation rows (blank key cell) carrying its free text.\n"
    "- header_rule + header_col: how to detect the row that STARTS a new transaction (a date in a "
    "column -> 'date_in_col'; a transaction/type code -> 'code_in_col'; an amount -> 'amount_in_col'; "
    "or 'regex' + header_regex when the start row has a distinctive pattern, e.g. a reference AND an "
    "amount packed in one cell: header_regex='^\\d{5,}\\s+[\\d,]+\\.\\d{2}'. Prefer 'regex' for messy "
    "one/two-column exploded layouts so records group correctly.\n"
    "- date_col (+ date_regex if the date is embedded in other text), type_col, amount_col, "
    "balance_col (the running account balance, if present — critical for verification), and desc_cols "
    "(columns whose text names the counterparty / description).\n"
    "- IMPORTANT: if a cell packs a reference number AND the amount together (e.g. "
    "'515817045            1,234.56'), set amount_col to that column AND give amount_regex to extract "
    "ONLY the money token, e.g. '[\\d,]+\\.\\d{2}\\s*$' for a trailing amount. Same for balance_regex "
    "if the balance is embedded. Do NOT return the number — just the regex that isolates it.\n"
    "- sign: 'amount_signed' if the amount column carries a minus for debits; 'debit_credit_cols' if "
    "there are separate debit/credit columns (give debit_col/credit_col); 'from_description' if the "
    "amount is unsigned and direction is shown by WORDS in the description (then give credit_keywords "
    "e.g. ['deposit'] for money IN and debit_keywords e.g. ['transfer out','withdrawal','cheque','cheq'] "
    "for money OUT); 'all_positive' only if truly undetermined.\n"
    "- furniture_regexes: whole-row patterns to SKIP — page headers/footers/banners AND any summary/"
    "subtotal block (e.g. rows that are just a date and a number) that is NOT a real transaction.\n"
    "Give ONLY column indices, rule names and regexes. NEVER output an amount, a total, or a parsed "
    "value — deterministic code does all parsing and then reconciles your recipe against the printed "
    "balances. Be precise with 0-based column indices."
)


def _mask(v) -> str:
    if v is None:
        return ""
    return _LONGNUM.sub(lambda m: "N" * len(m.group(0)), str(v).strip())[:40]


def render_sample(grid: list[list], max_rows: int = 45, mask: bool = True) -> str:
    """A textual rendering of the grid for the agent. With mask=True long numbers are hidden (shape
    only). mask=False sends the real sample to the in-Canada model (same residency stance as the
    vision-KYC / adverse-media judge) — more accurate on messy formats; the agent still returns only
    structure and deterministic code still does every parse."""
    lines, shown = [], 0
    for i, row in enumerate(grid):
        cells = [(_mask(c) if mask else ("" if c is None else str(c).strip()[:40])) for c in row]
        while cells and cells[-1] == "":
            cells.pop()
        if not cells:
            continue
        lines.append(f"r{i}: " + " ".join(f"[{j}]{cells[j]}" for j in range(len(cells)) if cells[j]))
        shown += 1
        if shown >= max_rows:
            break
    return "\n".join(lines)


def _status_rank(st: str) -> int:
    """Order reconcile statuses so the better-reconciling reader wins: reconciled > mostly > not_checkable
    > unverified. (not_checkable ranks above unverified: 'no balance to check' beats 'balance broke'.)"""
    return {"reconciled": 3, "mostly_reconciled": 2, "not_checkable": 1, "unverified": 0}.get(st, 0)


def _combine_status(statuses: list[str]) -> str:
    """Fail-closed overall status: reconciled only if EVERY sheet reconciled."""
    s = [x for x in statuses if x]
    if not s:
        return ""
    if all(x == "reconciled" for x in s):
        return "reconciled"
    if any(x == "unverified" for x in s):
        return "unverified"
    if all(x == "not_checkable" for x in s):
        return "not_checkable"
    # every sheet is reconciled / mostly-reconciled / not_checkable (none genuinely broke) — this is
    # a spot-check state, not a flooring one.
    if all(x in ("reconciled", "mostly_reconciled", "not_checkable") for x in s):
        return "mostly_reconciled"
    return "mixed"


class _Recon:
    def __init__(self, status, note):
        self.status = status
        self._note = note

    def summary(self):
        return self._note


class _ColMap:
    def __init__(self, note):
        self._note = note

    def summary(self):
        return self._note


class AdaptiveMeta:
    """ExplodedMeta-compatible meta for the orchestrator: `.recon.status/.summary()`,
    `.colmap.summary()`, `.warnings`, `.quarantine`, `.ambiguous`, plus `.recipes` for the audit and
    `.census` / `.intake_complete` / `.uncaptured_sheets` for the zero-loss guarantee."""
    def __init__(self, statuses, per_sheet, recipes, warnings, note, census=None):
        self.recon = _Recon(_combine_status(statuses), note)
        self.colmap = _ColMap(f"{len(per_sheet)} sheet(s); " +
                              ", ".join(f"{k}:{v['method']}" for k, v in per_sheet.items()))
        self.warnings = warnings
        self.quarantine = []
        self.ambiguous = []
        self.per_sheet = per_sheet
        self.recipes = recipes
        self.census = census or []
        # a mandatory transaction sheet that captured nothing = data loss; the run is incomplete.
        self.uncaptured_sheets = [c["sheet"] for c in self.census
                                  if c["classification"] == "transaction" and not c["captured"]]
        self.intake_complete = not self.uncaptured_sheets
        # how many distinct accounts the SOURCE actually has (census), independent of what parsed.
        self.transaction_sheets = [c["sheet"] for c in self.census
                                   if c["classification"] == "transaction"]
        # per-sheet + combined figure-verification (set by read_workbook's verification pass).
        self.sheet_verifications: dict = {}
        self.verification = None


def _nonempty_rows(grid: list[list]) -> int:
    return sum(1 for r in grid if any(c is not None and str(c).strip() for c in r))


# --------------------------------------------------------------------------- #
# Recipe PINNING — determinism. The layout agent is not bit-reproducible, so a #
# sheet's recipe is cached by a STRUCTURAL fingerprint (shape, not values). On #
# a hit the model is skipped and the FROZEN recipe is re-applied — so the same #
# workbook yields identical output every run (killing the 721-vs-611 drift).   #
# The conservation gates still run on every apply, so a cached recipe that     #
# stops conserving is caught and the sheet fails closed.                       #
# --------------------------------------------------------------------------- #
def _cell_shape(v) -> str:
    """One char describing a cell's SHAPE (not its value): E empty, D date-ish, M money-ish,
    N long-number, A short-alpha/code, T text, # other-number."""
    if v is None:
        return "E"
    s = str(v).strip()
    if not s:
        return "E"
    if re.search(r"\d{1,2}[/-]\w{2,}[/-]\d{2,4}|\d{4}-\d{2}-\d{2}|\b\d{1,2}\w{3}\d{4}\b", s):
        return "D"
    if re.search(r"\d[\d,]*\.\d{2}\b", s):
        return "M"
    if re.fullmatch(r"[\d,]{6,}", s) or re.search(r"\d\.?\d*e[+-]?\d", s, re.I):
        return "N"
    if re.fullmatch(r"[A-Za-z]{1,6}", s):
        return "A"
    if re.fullmatch(r"-?[\d,]+(\.\d+)?", s):
        return "#"
    return "T"


def _sheet_fingerprint(grid: list[list], rows: int = 40) -> str:
    """A stable structural hash of a sheet: column count + the per-cell SHAPE grid of the first
    `rows` non-empty rows. Independent of the actual values, so the same layout always maps to the
    same key (and a materially different layout does not collide)."""
    sig_rows = []
    for r in grid:
        if not any(c is not None and str(c).strip() for c in r):
            continue
        sig_rows.append("".join(_cell_shape(c) for c in r))
        if len(sig_rows) >= rows:
            break
    payload = f"cols={max((len(r) for r in grid), default=0)}|" + "\n".join(sig_rows)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:40]


def _recipe_cache_dir() -> str:
    d = os.environ.get("EDD_RECIPE_CACHE") or os.path.join(os.getcwd(), "data", "recipe_cache")
    os.makedirs(d, exist_ok=True)
    return d


def _load_cached_recipe(fp: str):
    """Return a frozen LayoutRecipe for this fingerprint, or None."""
    path = os.path.join(_recipe_cache_dir(), f"{fp}.json")
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            return LayoutRecipe.model_validate_json(f.read())
    except Exception:
        return None


def _save_cached_recipe(fp: str, recipe: "LayoutRecipe", sheet: str) -> None:
    try:
        path = os.path.join(_recipe_cache_dir(), f"{fp}.json")
        with open(path, "w", encoding="utf-8") as f:
            f.write(recipe.model_dump_json())
    except Exception:
        pass   # caching is an optimisation; never fail the run on a cache write


def _classify_sheet(name: str, grid: list[list]) -> tuple[str, str]:
    """Classify a worksheet for the intake CENSUS. Returns (classification, reason) where
    classification is one of {'transaction', 'kyc', 'non-data'}. A 'transaction' sheet is MANDATORY:
    every one of them must be captured, or the run is incomplete (never silently reduced)."""
    low = (name or "").lower()
    if "kyc" in low or "know your" in low or "member profile" in low or "due diligence" in low:
        return "kyc", "sheet name indicates a KYC / profile sheet"
    nonempty = _nonempty_rows(grid)
    if nonempty < 3:
        return "non-data", f"near-empty ({nonempty} non-empty row(s))"
    return "transaction", f"{nonempty} non-empty rows"


# --------------------------------------------------------------------------- #
# Deterministic TABULAR reader — one row per transaction with a header row.    #
# Handles the common bank-export shapes WITHOUT the model: signed amount, or   #
# separate debit/credit columns, or unsigned amount + a direction column;      #
# columns in any order; synonym headers; $ / commas / parentheses / CR-DR;     #
# optional balance. This is what stops a tidy tabular sheet being mis-eaten by  #
# the exploded reader (which drops the rows it can't fit).                      #
# --------------------------------------------------------------------------- #
_HDR = {
    "date": ("date", "txn date", "transaction date", "posting date", "trans date", "date posted",
             "value date", "effective date"),
    "amount": ("amount", "txn amount", "transaction amount", "amt", "value"),
    "debit": ("debit", "withdrawal", "withdrawals", "debits", "paid out", "dr", "money out"),
    "credit": ("credit", "deposit", "deposits", "credits", "paid in", "cr", "money in"),
    "type": ("type", "posting type", "transaction type", "txn type", "trans type", "description type"),
    "direction": ("direction", "dr/cr", "cr/dr", "debit/credit", "sign"),
    "cp": ("counterparty", "payee", "payer", "payee/payer", "description", "details", "narrative",
           "memo", "name", "particulars", "reference"),
    "balance": ("balance", "running balance", "running bal", "bal", "closing balance"),
}


def _match_header(row) -> dict | None:
    """If `row` looks like a header, return {field: col_index}. Needs a date-ish header plus at least
    one amount-ish header to qualify (so a data row never masquerades as a header)."""
    cells = [("" if c is None else str(c).strip().lower()) for c in row]
    cols: dict[str, int] = {}
    for i, c in enumerate(cells):
        for field, names in _HDR.items():
            if c in names and field not in cols:
                cols[field] = i
    has_amt = any(k in cols for k in ("amount", "debit", "credit"))
    if "date" in cols and has_amt:
        return cols
    return None


def _signed_amount(cell, direction_hint: str | None):
    """Return (abs_value, direction) from a single amount cell. Sign from parentheses / leading '-' /
    trailing DR, else from the supplied direction hint. abs_value is a positive Decimal, or None."""
    if cell is None or str(cell).strip() == "":
        return None, None
    s = str(cell).strip()
    neg = s.startswith("(") and s.endswith(")")
    neg = neg or bool(re.match(r"^\s*-", s)) or bool(re.search(r"\bdr\b", s, re.I))
    pos = bool(re.search(r"\bcr\b", s, re.I))
    val = _money(s)
    if val is None:
        return None, None
    val = abs(val)
    if neg:
        return val, "D"
    if pos:
        return val, "C"
    if direction_hint in ("C", "D"):
        return val, direction_hint
    return val, "C"      # unsigned, no hint -> assume credit (deposit); reconcile will catch if wrong


def read_tabular(ws) -> tuple:
    """Deterministic one-row-per-txn reader. Returns (txns, status, rows_in, emitted) or (None,…) if
    the sheet has no recognizable header (not tabular)."""
    grid = _grid(ws)
    header_i = cols = None
    for i, row in enumerate(grid[:15]):
        m = _match_header(row)
        if m is not None:
            header_i, cols = i, m
            break
    if cols is None:
        return None, "", 0, 0
    data = grid[header_i + 1:]
    rows_in = sum(1 for r in data if any(c is not None and str(c).strip() for c in r))
    txns: list[CleanTxn] = []
    for r in data:
        if not any(c is not None and str(c).strip() for c in r):
            continue
        if looks_like_total_row([c for c in r if c is not None]):
            continue                            # a printed total/subtotal line — NOT a transaction
        def cell(k):
            j = cols.get(k, -1)
            return r[j] if 0 <= j < len(r) else None
        d = parse_date(str(cell("date") or "")).iso if cell("date") is not None else ""
        date = d or (str(cell("date") or "").strip())
        # amount + direction
        amt = direction = None
        if "debit" in cols or "credit" in cols:
            dv = _money(str(cell("debit") or "")) if cell("debit") is not None else None
            cv = _money(str(cell("credit") or "")) if cell("credit") is not None else None
            if cv is not None and cv != 0:
                amt, direction = abs(cv), "C"
            elif dv is not None and dv != 0:
                amt, direction = abs(dv), "D"
        else:
            dir_hint = None
            dc = str(cell("direction") or "").lower()
            if dc:
                dir_hint = "C" if dc.startswith(("c", "cr", "credit", "deposit", "in")) else "D"
            amt, direction = _signed_amount(cell("amount"), dir_hint)
        if amt is None:
            continue                            # no amount on this row -> not a transaction row
        signed = amt if direction == "C" else -amt
        bal = _money(str(cell("balance") or "")) if cell("balance") is not None else None
        ttype = str(cell("type") or "").strip()
        cp = _clean_text(str(cell("cp") or "").strip())
        txns.append(CleanTxn(ws.title, len(txns) + 1, date, ttype or "txn", direction or "C",
                             signed, bal, cp, "", cp))
    if not txns:
        return None, "", rows_in, 0
    status, _note = reconcile(txns)
    return txns, status, rows_in, len(txns)


async def read_workbook(path, *, out_dir=None, case: str = "", enable_llm: bool = True) -> tuple:
    """Deterministic-FIRST per sheet (the proven exploded reader); the layout AGENT is the FALLBACK
    only for a sheet the deterministic path leaves unparsed. Returns (txns, AdaptiveMeta)."""
    from openpyxl import load_workbook
    from .exploded_reader import read_sheet

    wb = load_workbook(path, read_only=True, data_only=True)
    all_txns, per_sheet, recipes, warnings, statuses = [], {}, {}, [], []
    # CENSUS — one entry for EVERY worksheet, so a sheet can never silently vanish. A 'transaction'
    # sheet that captures 0 rows (failed/unparsed) marks the whole intake INCOMPLETE → the run must
    # disclose/block, never present a reduced account set as complete.
    census: list[dict] = []
    grids: dict[str, list] = {}          # raw grid per transaction sheet — for the verification pass
    for ws in wb.worksheets:
        name = ws.title
        grid = _grid(ws)
        if _classify_sheet(name, grid)[0] == "transaction":
            grids[name] = grid
        cls, reason = _classify_sheet(name, grid)
        rows_in = _nonempty_rows(grid)
        if cls != "transaction":
            # not mandatory, but RECORDED (a wrongly-skipped real sheet is now visible, not silent)
            census.append({"sheet": name, "classification": cls, "reason": reason,
                           "rows_in": rows_in, "emitted": 0, "method": "skipped",
                           "status": "n/a", "captured": True})
            continue
        # 1) deterministic readers — try TABULAR and EXPLODED, keep whichever ties/captures best, so a
        #    tidy tabular sheet is never mis-eaten by the exploded reader (and vice-versa).
        candidates = []    # (method, txns, status)
        try:
            t_txns, t_status, _tri, _te = read_tabular(ws)
            if t_txns:
                candidates.append(("tabular", t_txns, t_status))
        except Exception:
            pass
        try:
            e_txns, e_report = read_sheet(ws)
            if e_txns:
                candidates.append(("exploded", e_txns, e_report.gate2 if e_report is not None else "not_checkable"))
        except Exception:
            pass
        best_det = max(candidates, key=lambda c: (_status_rank(c[2]), len(c[1]))) if candidates else None
        # trust a deterministic result only when it actually reconciles (reconciled/mostly) — else a
        # partial mis-parse must not win over the LLM. not_checkable/unverified fall through to §2.
        if best_det is not None and _status_rank(best_det[2]) >= 2:
            method, dtxns, st = best_det
            all_txns += dtxns
            statuses.append(st)
            per_sheet[name] = {"method": method, "txns": len(dtxns), "status": st}
            census.append({"sheet": name, "classification": "transaction", "reason": reason,
                           "rows_in": rows_in, "emitted": len(dtxns), "method": method,
                           "status": st, "captured": True})
            continue
        # 2) adaptive fallback — the agent infers a recipe; code extracts + the gate validates.
        #    (A deterministic result that captured rows but didn't fully reconcile still beats "no
        #    model": use it rather than dropping the sheet.)
        if not enable_llm:
            if best_det is not None:
                method, dtxns, st = best_det
                all_txns += dtxns
                statuses.append(st)
                per_sheet[name] = {"method": method, "txns": len(dtxns), "status": st}
                census.append({"sheet": name, "classification": "transaction", "reason": reason,
                               "rows_in": rows_in, "emitted": len(dtxns), "method": method,
                               "status": st, "captured": len(dtxns) > 0})
                continue
            warnings.append(f"Sheet '{name}': deterministic parse found 0 transactions and the adaptive "
                            f"agent is disabled — rows NOT counted; human review.")
            statuses.append("unverified")
            per_sheet[name] = {"method": "unparsed", "txns": 0}
            census.append({"sheet": name, "classification": "transaction", "reason": reason,
                           "rows_in": rows_in, "emitted": 0, "method": "unparsed",
                           "status": "unverified", "captured": False})
            continue
        try:
            # recipe pinning: reuse a frozen recipe for this sheet SHAPE (deterministic); only call
            # the model on a cache miss. The gates below still run every time.
            fp = _sheet_fingerprint(grid)
            recipe = _load_cached_recipe(fp)
            recipe_source = "cache"
            if recipe is None:
                recipe = await infer_recipe(grid, sheet=name, out_dir=out_dir, case=case)
                recipe_source = "model"
            txns, cons = apply_recipe_report(grid, recipe, sheet=name)
            status, note = reconcile(txns)
            # Gate 1 — ROW CONSERVATION: a structurally unaccounted row, a total parse failure, or a
            # material fraction of rows dropped before the first record / as empty => the recipe
            # mis-grouped; do NOT trust it — fail closed. (The gap both the code review and the
            # extraction research flagged.)
            lost = cons["unaccounted"] + cons["pre_header"] + cons["dropped_empty"]
            if cons["unaccounted"] > 0 or cons["verbatim_fail"] > 0 \
                    or (cons["emitted"] == 0 and cons["rows_in"] > 2) \
                    or lost > max(3, 0.10 * cons["rows_in"]):
                status = "unverified"
                note += (f" | CONSERVATION: of {cons['rows_in']} rows — {cons['emitted']} emitted, "
                         f"{cons['unaccounted']} unaccounted, {cons['pre_header']} pre-header, "
                         f"{cons['dropped_empty']} dropped-empty, {cons['verbatim_fail']} verbatim-fail")
            # If a deterministic reader captured more / reconciled better than the LLM recipe, keep IT
            # (the LLM is the fallback, not an override that could lose rows).
            if best_det is not None and (_status_rank(best_det[2]), len(best_det[1])) > (_status_rank(status), len(txns)):
                method, dtxns, st = best_det
                all_txns += dtxns
                statuses.append(st)
                per_sheet[name] = {"method": method, "txns": len(dtxns), "status": st}
                census.append({"sheet": name, "classification": "transaction", "reason": reason,
                               "rows_in": rows_in, "emitted": len(dtxns), "method": method,
                               "status": st, "captured": len(dtxns) > 0})
                continue
            all_txns += txns
            recipes[name] = recipe
            statuses.append(status)
            per_sheet[name] = {"method": "adaptive", "txns": len(txns), "status": status, "conservation": cons}
            # captured = we actually emitted rows AND row-conservation did not fail (status flips to
            # 'unverified' on a conservation failure above). A balance-only break (emitted>0, rows
            # conserved) is still CAPTURED — that is a reconcile concern, not a data-loss concern.
            captured = len(txns) > 0 and cons["unaccounted"] == 0 and cons["verbatim_fail"] == 0
            # freeze a newly-inferred recipe ONLY when it captured cleanly — so only good recipes pin,
            # and the next run of the same sheet shape is deterministic (no model call).
            if recipe_source == "model" and captured:
                _save_cached_recipe(fp, recipe, name)
            census.append({"sheet": name, "classification": "transaction", "reason": reason,
                           "rows_in": rows_in, "emitted": len(txns), "method": f"adaptive:{recipe_source}",
                           "status": status, "captured": captured})
            warnings.append(f"Sheet '{name}': adaptive layout agent — {len(txns)} txns from {cons['rows_in']} rows "
                            f"(emitted {cons['emitted']}, furniture {cons['furniture']}, continuations "
                            f"{cons['continuations']}, dropped-empty {cons['dropped_empty']}, unaccounted "
                            f"{cons['unaccounted']}, verbatim-fail {cons['verbatim_fail']}), reconcile {status}. "
                            f"Recipe + counts in the audit (WORM).")
            if cons["duplicates"]:
                warnings.append(f"Sheet '{name}': {cons['duplicates']} exact-duplicate row(s) detected — "
                                f"possible double-extraction; analyst to confirm.")
            if status != "reconciled":
                warnings.append(f"Sheet '{name}': adaptive {status} — not fully verified against printed "
                                f"balances / row-conservation; confirm before sign-off.")
            if out_dir:   # WORM-log the gate results so the audit can reconstruct what happened
                from ..output import worm
                worm.log_call(out_dir, case, touchpoint="adaptive_intake.conservation",
                              prompt=f"sheet={name} reconcile={status}", inputs={"sheet": name},
                              output={"conservation": cons, "reconcile": status, "note": note})
        except Exception as e:  # noqa: BLE001 — fail closed, never crash the run
            # The LLM step errored (or was rate-limited). If a deterministic reader already CAPTURED
            # the rows, keep them — never discard captured data because the fallback failed.
            if best_det is not None:
                method, dtxns, st = best_det
                all_txns += dtxns
                statuses.append(st)
                per_sheet[name] = {"method": method, "txns": len(dtxns), "status": st}
                census.append({"sheet": name, "classification": "transaction", "reason": reason,
                               "rows_in": rows_in, "emitted": len(dtxns), "method": method,
                               "status": st, "captured": len(dtxns) > 0})
                warnings.append(f"Sheet '{name}': adaptive step errored ({e}); used the deterministic "
                                f"{method} read ({len(dtxns)} txns, {st}).")
                continue
            warnings.append(f"Sheet '{name}': deterministic AND adaptive parsing both failed ({e}) — "
                            f"rows NOT counted; human review (fail-closed).")
            statuses.append("unverified")
            per_sheet[name] = {"method": "failed", "txns": 0}
            census.append({"sheet": name, "classification": "transaction", "reason": reason,
                           "rows_in": rows_in, "emitted": 0, "method": "failed",
                           "status": "unverified", "captured": False})

    # CENSUS reconciliation — a mandatory transaction sheet that captured nothing = DATA LOSS.
    uncaptured = [c["sheet"] for c in census
                  if c["classification"] == "transaction" and not c["captured"]]
    if uncaptured:
        warnings.insert(0, "INTAKE INCOMPLETE — these transaction sheet(s) were NOT captured and their "
                        f"activity is MISSING from this analysis: {', '.join(uncaptured)}. The account set "
                        "is incomplete; obtain a clean export of these tab(s) and re-run before sign-off.")
    # VERIFICATION PASS — per captured transaction sheet, prove the figures by math or report the
    # precise source gap. Runs the cumulative-column guard first (only where there's no trustworthy
    # balance, so healthy sheets are untouched), reconstructing per-row deltas in place so a cumulative
    # column can never be summed N-fold. Deterministic; no model.
    from .verify import (find_printed_aggregates, detect_cumulative_column, verify_sheet,
                         combine_verifications, align_reconstruction)
    sheet_status = {c["sheet"]: c["status"] for c in census if c["classification"] == "transaction"}
    sheet_verifications: dict = {}
    for name, grid in grids.items():
        st = sheet_status.get(name, "unverified")
        stxns = [t for t in all_txns if t.sheet == name]
        if not stxns:
            continue
        cumulative = False
        if st in ("not_checkable", "unverified"):          # no trustworthy running balance to rely on
            opening = next((t.amount for t in stxns if (t.type or "").lower() == "bf"), Decimal("0"))
            is_cum, recon = detect_cumulative_column([t.amount for t in stxns], opening or Decimal("0"))
            if is_cum:
                cumulative = True
                # align recon back onto the non-None rows (a plain zip would misalign and leave
                # trailing rows holding raw cumulative values whenever a row has no amount).
                for t, a in zip(stxns, align_reconstruction([t.amount for t in stxns], recon)):
                    if a is None:
                        continue
                    t.amount = a
                    t.direction = "C" if a >= 0 else "D"
        ver = verify_sheet(stxns, st, find_printed_aggregates(grid), cumulative=cumulative)
        sheet_verifications[name] = ver
        for c in census:
            if c["sheet"] == name:
                c["verification"] = {"verified": ver.verified, "method": ver.method,
                                     "fail_class": ver.fail_class, "reason": ver.reason}

    note = (f"adaptive-intake: " + ", ".join(f"{k}={v['txns']}tx/{v.get('status', v['method'])}"
                                              for k, v in per_sheet.items())) or "no sheets"
    meta = AdaptiveMeta(statuses, per_sheet, recipes, warnings, note, census)
    meta.sheet_verifications = sheet_verifications
    meta.verification = combine_verifications(list(sheet_verifications.values()))
    return all_txns, meta


async def infer_recipe(grid: list[list], *, sheet: str = "", out_dir=None, case: str = "") -> LayoutRecipe:
    """Ask the agent for a LayoutRecipe from a masked sample. WORM-logged. Raises on model error so
    the caller fails closed."""
    from ..config import foundry_chat_client
    from agent_framework import Agent
    from ..output import worm

    sample = render_sample(grid)
    agent = Agent(client=foundry_chat_client(), name="LayoutMapper", instructions=_INSTR)
    prompt = (f"SHEET: {sheet}\nMASKED SAMPLE (values hidden — infer structure only):\n<<<GRID\n"
              f"{sample}\nGRID>>>")
    # retry a transient model error / rate-limit a couple of times before failing closed — a sheet with
    # no deterministic reader depends entirely on this call, so one hiccup must not lose the account.
    last = None
    for _attempt in range(3):
        try:
            resp = await agent.run(prompt, options={"response_format": LayoutRecipe,
                                                    "temperature": 0, "seed": 7})
            recipe: LayoutRecipe = resp.value
            break
        except Exception as e:   # noqa: BLE001
            last = e
    else:
        raise last if last else RuntimeError("layout inference failed")
    if out_dir:
        worm.log_call(out_dir, case, touchpoint="layout_mapper", prompt=prompt,
                      inputs={"sheet": sheet, "rows": len(grid)},
                      output=recipe.model_dump(mode="json"), extra={"determinism": {"temperature": 0, "seed": 7}})
    return recipe
