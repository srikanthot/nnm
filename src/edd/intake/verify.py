"""UNIVERSAL VERIFICATION — prove an extraction with math that needs no human, OR report the precise
source gap. Deterministic only: arithmetic over already-extracted rows + reading AGGREGATE totals
from the source text. No model, no new data exposure, byte-reproducible.

Three independent checks, tried in order of strength (see `verify_sheet`):
  1. running balance (today's path, decided upstream — we consume the sheet's reconcile status);
  2. printed statement total  — tie Σ credits / Σ debits to a "Total deposits/withdrawals" line;
  3. printed per-day/per-type subtotals — tie each group's Σ to its printed subtotal.
Plus a CUMULATIVE-COLUMN GUARD: if the amount column is actually a running total (not per-row
amounts), summing it N-fold overcounts — so we reconstruct per-row deltas and, unless a printed total
confirms them, WITHHOLD the total and fail closed (never publish the overcount).

A figure is `verified` only if one of these passed; otherwise it carries the precise, source-stated
reason and a `fail_class` the decision gate reads (never prose-parsing)."""
from __future__ import annotations
import re
from decimal import Decimal
from dataclasses import dataclass

from .parsers import parse_amount, clean_unicode
from ..models import FigureVerification

_TOL = Decimal("0.02")

# label -> the extraction direction a printed total should tie to. Credit = money in, Debit = money out.
_CREDIT_LBL = re.compile(r"\b(deposit|credit|paid\s*in|fund(s)?\s+in|inflow|received|receipt)\w*", re.I)
_DEBIT_LBL = re.compile(r"\b(withdrawal|debit|paid\s*out|fund(s)?\s+out|outflow|cheque|payment|disburse)\w*", re.I)
_TOTAL_WORD = re.compile(r"\b(sub\s*-?\s*total|total|grand\s+total)\b", re.I)
_SUBTOTAL_WORD = re.compile(r"\b(sub\s*-?\s*total)\b", re.I)
_MONEY = re.compile(r"-?\(?\$?\s?[\d,]+\.\d{2}\)?")


@dataclass
class PrintedAggregate:
    scope: str            # "total" (statement-level) | "subtotal" (per-group)
    direction: str        # "C" | "D" | ""  ("" = not labelled by direction)
    value: Decimal        # absolute money value as printed
    label: str            # the raw line (trimmed) — for the audit, never the report


def _money(tok: str) -> Decimal | None:
    try:
        v = parse_amount(tok, decimal_hint=".").value
        return abs(v) if v is not None else None
    except Exception:       # noqa: BLE001
        return None


def find_printed_aggregates(grid: list[list]) -> list[PrintedAggregate]:
    """Scan a raw sheet grid for printed total / subtotal lines (a 'total/subtotal' word AND a money
    token). Direction is read from a deposit/withdrawal-type label on the SAME line; absent one, the
    aggregate is kept with direction '' (ambiguous — used only when a single direction is present)."""
    out: list[PrintedAggregate] = []
    for row in grid or []:
        cells = [c for c in row if c is not None and str(c).strip() != ""]
        if not cells:
            continue
        joined = clean_unicode(" ".join(str(c) for c in cells)).strip()
        if not _TOTAL_WORD.search(joined):
            continue
        toks = _MONEY.findall(joined)
        if not toks:
            continue
        val = _money(toks[-1])              # the stated aggregate is the trailing money token
        if val is None:
            continue
        direction = "C" if _CREDIT_LBL.search(joined) else ("D" if _DEBIT_LBL.search(joined) else "")
        scope = "subtotal" if _SUBTOTAL_WORD.search(joined) else "total"
        out.append(PrintedAggregate(scope, direction, val, joined[:120]))
    return out


def detect_cumulative_column(amounts: list, opening: Decimal = Decimal("0")):
    """Is the signed amount series actually a RUNNING/cumulative total rather than per-row amounts?
    Real per-row amounts oscillate; a running total trends monotonically. Returns
    (is_cumulative, reconstructed_per_row_amounts | None). Reconstruction = consecutive deltas
    (amount[i] - amount[i-1]), with the first row measured from `opening`."""
    vals = [a for a in amounts if a is not None]
    if len(vals) < 8:                       # too short to tell a trend from noise
        return False, None
    pairs = list(zip(vals, vals[1:]))
    non_dec = sum(1 for a, b in pairs if b >= a)
    non_inc = sum(1 for a, b in pairs if b <= a)
    monotonic = max(non_dec, non_inc) / len(pairs)
    if monotonic < 0.95:                    # not a clean trend -> ordinary oscillating amounts
        return False, None
    span = abs(vals[-1] - vals[0])
    deltas = [abs(b - a) for a, b in pairs]
    typical = sorted(deltas)[len(deltas) // 2] or Decimal("1")   # median step
    if span < typical * 4:                  # barely grows -> not an accumulation
        return False, None
    recon = [vals[0] - opening] + [vals[i] - vals[i - 1] for i in range(1, len(vals))]
    return True, recon


def align_reconstruction(amounts: list, recon: list) -> list:
    """Map the per-row deltas in `recon` back onto the ORIGINAL positions. detect_cumulative_column
    drops None before differencing, so `recon` carries exactly one delta per non-None amount, in
    order; this re-expands it to the full length, leaving None slots as None. A plain zip() against
    the rows would misalign (and leave trailing rows holding raw cumulative values) whenever any row
    has no amount."""
    it = iter(recon)
    return [None if a is None else next(it) for a in amounts]


def _totals(txns):
    credit = sum((abs(t.amount) for t in txns if t.direction == "C" and t.amount is not None), Decimal("0"))
    debit = sum((abs(t.amount) for t in txns if t.direction == "D" and t.amount is not None), Decimal("0"))
    return credit, debit


def _match(printed: Decimal, extracted: Decimal) -> bool:
    if abs(printed - extracted) <= _TOL:
        return True
    # statements that print whole dollars: tie to the rounded extraction
    if printed == printed.to_integral_value() and abs(printed - extracted) < Decimal("1"):
        return True
    return False


def _tie_to_printed(aggs: list[PrintedAggregate], credit: Decimal, debit: Decimal, scope: str):
    """Return 'ok' if every printed aggregate of this scope that we can map ties to the extraction,
    'mismatch' if one is present but does NOT tie, or None if none of this scope is usable."""
    usable = [a for a in aggs if a.scope == scope]
    if not usable:
        return None
    saw = False
    for a in usable:
        target = {"C": credit, "D": debit}.get(a.direction)
        if target is None:                  # undirected total -> only usable if one side is zero
            if credit == 0 and debit > 0:
                target = debit
            elif debit == 0 and credit > 0:
                target = credit
            else:
                continue
        saw = True
        if not _match(a.value, target):
            return "mismatch"
    return "ok" if saw else None


def verify_sheet(txns, status: str, printed_aggs: list[PrintedAggregate],
                 cumulative: bool = False) -> FigureVerification:
    """Decide the verification verdict for one sheet's extracted figures. `status` is the sheet's
    reconcile band (reconciled | mostly_reconciled | unverified | not_checkable)."""
    checks: list[str] = []
    credit, debit = _totals(txns)

    # 1) CUMULATIVE GUARD — the catastrophic-overcount case. The caller has already reconstructed
    #    per-row deltas; we only publish/verify if a printed total independently confirms them.
    if cumulative:
        checks.append("cumulative_guard")
        res = _tie_to_printed(printed_aggs, credit, debit, "total")
        if res == "ok":
            return FigureVerification(verified=True, method="printed_total", checks=checks,
                reason="Reconstructed from a cumulative column and confirmed against the statement's printed total.")
        return FigureVerification(verified=False, method="none", fail_class="cumulative", checks=checks,
            reason="The amount column appears to be a running/cumulative total rather than per-row "
                   "amounts; the account total is withheld pending a per-row statement.")

    # 2) RUNNING BALANCE — the strongest check, decided upstream.
    if status in ("reconciled", "mostly_reconciled"):
        checks.append("running_balance")
        extra = ("" if status == "reconciled"
                 else " Most rows tied; returns/fees/exceptions surfaced separately.")
        return FigureVerification(verified=True, method="balance", checks=checks,
            reason="Independently verified against the statement's running balance." + extra)

    if status == "unverified":              # a balance was present but the rows did not tie
        checks.append("running_balance")
        return FigureVerification(verified=False, method="none", fail_class="balance_broke", checks=checks,
            reason="A running balance is present but the rows did not tie to it — the figures may "
                   "contain an extraction or sign error; confirm before sign-off.")

    # 3) NO BALANCE -> printed total, then printed subtotals.
    checks.append("printed_total")
    for scope, method in (("total", "printed_total"), ("subtotal", "subtotal")):
        res = _tie_to_printed(printed_aggs, credit, debit, scope)
        if res == "ok":
            where = ("the statement's printed totals" if scope == "total"
                     else "the statement's per-day/per-type printed subtotals")
            return FigureVerification(verified=True, method=method, checks=checks,
                reason=f"Independently verified against {where}.")
        if res == "mismatch":
            return FigureVerification(verified=False, method="none", fail_class="balance_broke", checks=checks,
                reason="The extracted totals do not match a printed total in the statement — the "
                       "figures may contain an extraction error; confirm before sign-off.")

    # 4) nothing to tie against — a SOURCE gap, reported precisely, analysis still delivered.
    return FigureVerification(verified=False, method="none", fail_class="no_anchor", checks=checks,
        reason="No running balance or printed total in this statement to tie the figures against; "
               "the totals shown are the sum of the extracted rows and were not independently verified.")


def combine_verifications(verifs: list[FigureVerification]) -> FigureVerification:
    """Fail-closed roll-up across a file's sheets: the worst failure wins (cumulative > balance_broke
    > no_anchor), and the file is 'verified' only if every sheet was."""
    verifs = [v for v in verifs if v is not None]
    if not verifs:
        return FigureVerification()
    for fc in ("cumulative", "balance_broke", "no_anchor"):
        hit = next((v for v in verifs if v.fail_class == fc), None)
        if hit is not None:
            return FigureVerification(verified=False, method="none", fail_class=fc, reason=hit.reason,
                                      checks=["combined"])
    methods = {v.method for v in verifs}
    method = methods.pop() if len(methods) == 1 else "balance"
    return FigureVerification(verified=True, method=method, checks=["combined"],
        reason="Independently verified across all accounts.")
