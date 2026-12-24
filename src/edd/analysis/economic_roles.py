"""Economic-role classification — separate the member's EXTERNAL money flows from its own
inter-account transfers, system/bookkeeping postings, and returns/reversals.

Why: member credit/debit totals, the Source-of-Funds composition, the "consistent" read and B8
concentration must be computed on EXTERNAL flows only — a human analyst's Source of Funds is
external inflow (merchant/POS + cash), never an inter-account transfer of the member's own money,
never a system posting, never money coming back as a return. Those are RETAINED on their own lines
(for row-conservation and the B3 / round-trip picture) but never summed into inflow.

Two ORTHOGONAL axes (peer-review refinement) — do not conflate them:
  * Reconcile-inclusion = "did this row move the running balance?" — decided structurally in the
    readers (balance delta), NOT here and NOT by a type code.
  * Economic role (THIS module) = external vs internal/system/return — decides inflow/SoF inclusion.

Role is derived from STRUCTURAL signals where they exist; where a signal is still the bank's own
posting code, the structural upgrade is named so we don't pretend otherwise:
  - internal_transfer : counterparty resolves to the member's OWN/related account (the 'self' hint
                        from canonical_counterparty) — structural, NOT the ti/to type code.
  - system            : a bank system/bookkeeping posting. v1 uses the bank's own 'sys' posting code;
                        structural upgrade = no economic counterparty AND an unreliable balance token.
  - reversal          : money given back. v1 uses the bank's return/cancel codes; structural upgrade
                        = a credit that nets a prior same-counterparty debit.
  - external_in/out   : genuine money in/out with an external party, by direction.
  - opening           : the brought-forward balance anchor (no amount).
"""
from __future__ import annotations
from datetime import date as _date
from decimal import Decimal

from ..intake.excel_cleaner import canonical_counterparty

ROLES = ("external_in", "external_out", "internal_transfer", "system", "reversal", "other", "opening")

# bank posting codes used as the v1 signal (see docstring for the structural upgrade for each).
_SYSTEM_CODES = {"sys"}
_REVERSAL_CODES = {"emtr", "ri", "rs", "nsf", "rtn", "ckr", "tonc"}
# the bank's inter-account transfer codes. These are only treated as INTERNAL when there is no named
# EXTERNAL counterparty to contradict it (empty or self) — a transfer to a named outside party stays
# external. (Observed: many 'ti' rows can carry an EMPTY counterparty — the type code is the
# only evidence they're own-account sweeps; the fully-structural upgrade is to match the transfer to
# another of the member's own account balances.)
_TRANSFER_CODES = {"ti", "to"}


def classify(txns, party_names=None, entity_name: str = "") -> list[str]:
    """Return a role (one of ROLES) per transaction, in order. Pure + deterministic."""
    party_names = party_names or []
    out: list[str] = []
    for t in txns:
        code = (t.type or "").strip().lower()
        if code == "bf":
            out.append("opening"); continue
        if code in _SYSTEM_CODES:          # bank system/bookkeeping posting — not member money
            out.append("system"); continue
        if code in _REVERSAL_CODES:        # money coming back — not new inflow
            out.append("reversal"); continue
        _, hint = canonical_counterparty(t.counterparty or "", party_names, entity_name)
        cp_named = bool((t.counterparty or "").strip()) and hint != "self"
        if hint == "self":                 # STRUCTURAL: own/related account -> internal transfer
            out.append("internal_transfer"); continue
        if code in _TRANSFER_CODES and not cp_named:   # bank transfer code + no external party named
            out.append("internal_transfer"); continue
        if t.direction == "C":
            out.append("external_in")
        elif t.direction == "D":
            out.append("external_out")
        else:                              # unknown direction -> its OWN bucket (visible, not folded
            out.append("other")            # into internal — an unknown-direction external row must
    return out                             # not hide; still kept out of external_in).


def _parse_date(s):
    try:
        return _date.fromisoformat((s or "")[:10])
    except (ValueError, TypeError):
        return None


def leg_proven_indices(txns, roles, days: int = 5) -> set:
    """Indices of BLANK-counterparty internal transfers that are structurally PROVEN own-account
    because they pair with an opposite-direction leg of EQUAL amount on ANOTHER of the member's own
    sheets within `days` (an intra-workbook sweep: a 'to' out of CHQ lands as a 'ti' into SAV). This
    is the fully-structural upgrade over the ti/to type code — no counterparty name needed. Matching
    is one-to-one and greedy by date proximity. A leg with no sibling stays unproven (uncaptured)."""
    debits, credits = [], []   # (index, |amount|, sheet, date-or-None)
    for i, (t, r) in enumerate(zip(txns, roles)):
        if r != "internal_transfer" or t.amount is None or (t.counterparty or "").strip():
            continue
        row = (i, abs(t.amount), (t.sheet or ""), _parse_date(t.date))
        (debits if t.direction == "D" else credits).append(row)
    proven, used_cr = set(), set()
    for di, d_amt, d_sheet, d_dt in debits:
        best, best_gap = None, None
        for ci, c_amt, c_sheet, c_dt in credits:
            if ci in used_cr or c_amt != d_amt or c_sheet == d_sheet:
                continue                       # must be equal amount on a DIFFERENT own sheet
            if not (d_dt and c_dt):
                continue                       # proof REQUIRES date proximity; no date -> stay flagged
            gap = abs((c_dt - d_dt).days)
            if gap > days:
                continue
            if best_gap is None or gap < best_gap:
                best, best_gap = ci, gap
        if best is not None:
            proven.add(di); proven.add(best); used_cr.add(best)
    return proven


def transfer_breakdown(txns, roles=None, party_names=None, entity_name: str = "") -> dict:
    """Within internal_transfer, split three ways:
      * self        — a counterparty was captured and resolved to the member's own/related account;
      * leg_proven  — BLANK counterparty, but a matching opposite leg on a sibling sheet proves it
                      own-account (structural, via leg_proven_indices);
      * uncaptured  — BLANK counterparty AND no sibling leg: classified by the bank's transfer code
                      alone. This residual is the real data-quality flag the analyst must confirm."""
    if roles is None:
        roles = classify(txns, party_names, entity_name)
    proven = leg_proven_indices(txns, roles)
    out = {"self_n": 0, "self_amt": Decimal("0"), "leg_proven_n": 0, "leg_proven_amt": Decimal("0"),
           "uncaptured_n": 0, "uncaptured_amt": Decimal("0")}
    for i, (t, r) in enumerate(zip(txns, roles)):
        if r != "internal_transfer" or t.amount is None:
            continue
        if (t.counterparty or "").strip():
            out["self_n"] += 1; out["self_amt"] += abs(t.amount)
        elif i in proven:
            out["leg_proven_n"] += 1; out["leg_proven_amt"] += abs(t.amount)
        else:
            out["uncaptured_n"] += 1; out["uncaptured_amt"] += abs(t.amount)
    return out


def member_totals(txns, roles=None, party_names=None, entity_name: str = "") -> dict:
    """Σ|amount| per economic role. SoF / member totals use external_in / external_out; the rest are
    reported separately (retained, never summed into inflow). Conserves: Σ buckets == Σ|amount|."""
    if roles is None:
        roles = classify(txns, party_names, entity_name)
    tot = {"external_in": Decimal("0"), "external_out": Decimal("0"),
           "internal_transfer": Decimal("0"), "system": Decimal("0"), "reversal": Decimal("0"),
           "other": Decimal("0")}
    for t, r in zip(txns, roles):
        if r == "opening" or t.amount is None:
            continue
        tot[r] += abs(t.amount)
    return tot
