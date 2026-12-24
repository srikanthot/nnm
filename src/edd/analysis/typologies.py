"""B1–B9 transaction-typology screening (Part B) — DETERMINISTIC, config-driven.

These turn "we parsed it" into "we screened it." Each detector maps a FINTRAC indicator
category or a named AML typology to a concrete rule on the columns we actually have
(date, type, direction, amount, counterparty, balance, account, month) plus the KYC party
list and the name-screening findings.

THE GOVERNING RULE (the Acme-Cannabis over-escalation finding):
these are **review context, not verdicts**. They surface candidates; they do NOT raise the
recommendation floor — only screening findings do (decision_gate). Each indicator is run
through an **explain-away gate**: if it fits the member's business profile AND screening is
clean, it is marked `explained` (context only, do not escalate); otherwise `review`. The LLM
layer later does the richer explain-away judgment and the narrative; this module gives the
deterministic, reproducible spine.

The LLM never computes any number here. Everything is exact Decimal arithmetic and the same
inputs always produce the same indicators.
"""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import date as _date
from decimal import Decimal

from ..intake.excel_cleaner import CleanTxn, canonical_counterparty, counterparty_rollup
from ..models import TypologyIndicator, TxnFlag

_FLAG_CAP = 100          # representative rows emitted per typology (true count kept in the indicator)


# --------------------------------------------------------------------------- #
# helpers                                                                     #
# --------------------------------------------------------------------------- #
def _d(iso: str):
    try:
        y, m, d = iso.split("-")
        return _date(int(y), int(m), int(d))
    except Exception:
        return None


def _active(txns: list[CleanTxn]) -> list[CleanTxn]:
    """Real transactions: not the opening-balance anchor, and with a parsed amount."""
    return [t for t in txns if t.type != "bf" and t.amount is not None]


# 'da' books a cash OR a cheque deposit (the description says which); 'fd' is always cash. The cash-
# specific typology (B1 structuring) must count CASH deposits only — a cheque deposit is not cash —
# mirroring the cash LCTR rule `large_cash_month`, which desc-excludes [cheque, chq, check]. Without
# this, a cheque deposit (resolved to 'da') would be swept into cash structuring.
_CHEQUE_DESC = re.compile(r"\b(cheque|cheq|chq|check)\b", re.I)


def _is_cash_deposit(t: CleanTxn, cash: set) -> bool:
    return (t.type in cash and t.direction == "C" and t.amount is not None
            and not _CHEQUE_DESC.search(t.desc or ""))


_FEE_TYPES = {"sys", "ri", "nf", "ub"}      # service-charge / fee rows carry no counterparty by nature

def extraction_coverage(txns: list[CleanTxn]) -> float:
    """Fraction of non-fee transactions for which a counterparty was extracted. B3/B8/B9 ride
    on this, so it is MEASURED and surfaced; a low value must fail-closed ('can't assess'),
    never pass as clean. Fee/charge rows are excluded — they legitimately have no counterparty."""
    elig = [t for t in _active(txns) if t.type not in _FEE_TYPES]
    if not elig:
        return 1.0
    got = sum(1 for t in elig if (t.counterparty or "").strip())
    return round(got / len(elig), 4)


def _flagged_names(findings) -> list[str]:
    """Lowercased names that screening flagged (sanctions/PEP/true adverse) — for B9 and the gate."""
    out = []
    for f in findings or []:
        hit = getattr(f, "sanctions_hit", False) or getattr(f, "pep_hit", False)
        dec = getattr(getattr(f, "decision", None), "value", getattr(f, "decision", ""))
        if hit or dec == "true_match":
            out.append((f.name or "").lower())
    return [n for n in out if n]


def _is_known(raw: str, party_names: list[str], entity_name: str, resolutions=None) -> bool:
    """True if a counterparty is inside the network (self / related party / named institution) OR has
    been confidently resolved as an EXPECTED part of the member's stated business (POS processor,
    payroll, wholesaler, utility, …). Fail-closed: an unknown / low-confidence / out-of-profile party
    is NOT known → the typology stays 'review'."""
    _, hint = canonical_counterparty(raw, party_names, entity_name)
    if hint in ("self", "related_party", "institution"):
        return True
    if resolutions:
        from ..agents.counterparty_resolver import is_expected
        return is_expected(raw, resolutions)
    return False


def _touches_flagged(cps: list[str], flagged: list[str]) -> bool:
    low = " ".join(cps).lower()
    return any(fn and fn in low for fn in flagged)


def _mk_flag(code: str, title: str, t: CleanTxn) -> TxnFlag:
    return TxnFlag(rule_id=code, description=title, account=t.sheet,
                   amount=abs(t.amount or Decimal("0")), date=t.date,
                   counterparty=t.counterparty, memo=(t.desc or "")[:48])


# --------------------------------------------------------------------------- #
# B1 — structuring / threshold avoidance                                      #
# --------------------------------------------------------------------------- #
def _b1(txns, cfg):
    lo = Decimal(str(cfg.get("near_threshold_low", 9000)))
    hi = Decimal(str(cfg.get("near_threshold_high", 9999.99)))
    cash = set(cfg.get("cash_types", ["da", "fd"]))
    day_agg = Decimal(str(cfg.get("daily_cash_aggregate_gte", 10000)))
    mon_agg = Decimal(str(cfg.get("monthly_cash_aggregate_gte", 50000)))
    rows, cps = [], []

    # (a) single CASH DEPOSITS sitting just under the $10k magic number. Structuring is a
    #     cash-deposit pattern (SME + config cash_types [da, fd]); the same guard part (b) uses must
    #     apply here — without it, every $9,000–$9,999.99 row was flagged regardless of type/direction
    #     (outgoing payroll, PAC/merchant settlements), a scope bug, not a threshold one. The
    #     $9,000–$9,999.99 band itself is the client's number and is unchanged.
    for t in _active(txns):
        if _is_cash_deposit(t, cash) and lo <= abs(t.amount) <= hi:
            rows.append(t); cps.append(t.counterparty)

    # (b) FINTRAC 24-hour cash aggregation: several sub-$10k cash deposits in a day that sum over
    #     the threshold (the classic smurfing pattern the single-txn rule cannot see)
    byday = defaultdict(list)
    for t in _active(txns):
        if _is_cash_deposit(t, cash) and abs(t.amount) < day_agg and t.date:
            byday[(t.sheet, t.date)].append(t)
    agg_days = 0
    for _, group in byday.items():
        if len(group) >= 2 and sum(abs(x.amount) for x in group) >= day_agg:
            agg_days += 1
            rows.extend(group); cps.extend(x.counterparty for x in group)

    # Anti-avoidance signal: cash deposits AT/OVER the $10k line. A member that deposits cash over the
    # LCTR threshold is plainly NOT avoiding it, so near-threshold deposits read as batched daily sales,
    # not structuring. The explain-away gate uses this to tell a benign cash-retailer apart from a
    # genuine just-under-the-line avoider (who would never go over). 0 over-threshold = keep as review.
    over_threshold_cash = sum(1 for t in _active(txns)
                              if _is_cash_deposit(t, cash) and abs(t.amount) >= day_agg)

    if not rows:
        return None, [], {"over_threshold_cash": over_threshold_cash}
    vol = sum(abs(t.amount) for t in rows)
    detail = (f"{len(rows)} transaction(s) consistent with threshold avoidance"
              + (f"; {agg_days} day(s) of multiple sub-${int(day_agg):,} cash deposits summing over "
                 f"the aggregation threshold" if agg_days else ""))
    ind = TypologyIndicator(code="B1", title="Structuring / threshold avoidance",
                            fintrac_category="Transactions structured below reporting requirements",
                            count=len(rows), volume=vol, counterparties=_top(cps), detail=detail)
    return (ind,
            [_mk_flag("B1_structuring", "Near-threshold / sub-threshold clustering", t)
             for t in rows[:_FLAG_CAP]],
            {"over_threshold_cash": over_threshold_cash})


# --------------------------------------------------------------------------- #
# B2 — rapid movement / pass-through (layering)                               #
# --------------------------------------------------------------------------- #
def _b2(txns, cfg):
    win = int(cfg.get("window_days", 3))
    sim = Decimal(str(cfg.get("similarity_pct", 10))) / 100
    floor = Decimal(str(cfg.get("min_amount", 1000)))
    rows, cps, pairs = [], [], 0
    by_acct = defaultdict(list)
    for t in _active(txns):
        by_acct[t.sheet].append(t)
    for acct, ts in by_acct.items():
        ts = sorted(ts, key=lambda x: (x.date or "", x.seq))
        credits = [t for t in ts if t.direction == "C" and abs(t.amount) >= floor]
        debits = [t for t in ts if t.direction == "D" and abs(t.amount) >= floor]
        used = set()
        for c in credits:
            cd = _d(c.date)
            for di, deb in enumerate(debits):
                if di in used:
                    continue
                dd = _d(deb.date)
                if cd and dd and 0 <= (dd - cd).days <= win:
                    if abs(abs(deb.amount) - abs(c.amount)) <= sim * abs(c.amount):
                        pairs += 1; used.add(di)
                        rows += [c, deb]; cps += [c.counterparty, deb.counterparty]
                        break
    if not rows:
        return None, []
    vol = sum(abs(t.amount) for t in rows)
    ind = TypologyIndicator(code="B2", title="Rapid pass-through (in then out)",
                            fintrac_category="Atypical activity / layering",
                            count=pairs, volume=vol, counterparties=_top(cps),
                            detail=f"{pairs} credit→debit pair(s) of similar size within {win} day(s) "
                                   f"— funds arriving and leaving with little retention")
    return ind, [_mk_flag("B2_passthrough", "Rapid pass-through pair", t) for t in rows[:_FLAG_CAP]]


# --------------------------------------------------------------------------- #
# B3 — related-party / inter-company flows (the highest-value typology here)   #
# --------------------------------------------------------------------------- #
def _b3(txns, cfg, party_names, entity_name):
    win = int(cfg.get("roundtrip_window_days", 14))
    rows, cps = [], []
    intra_vol = Decimal("0")
    # tag intra-network transactions (to/from an owner, a related entity, or the member itself)
    for t in _active(txns):
        if not t.counterparty:
            continue
        canon, hint = canonical_counterparty(t.counterparty, party_names, entity_name)
        if hint in ("related_party", "self"):
            rows.append(t); cps.append(canon); intra_vol += abs(t.amount)
    # round-trip / circular detection: same counterparty appears as both a credit and a debit
    # source within the window (A→B then B→A)
    roundtrips = 0
    bycp = defaultdict(list)
    for t in rows:
        canon, _ = canonical_counterparty(t.counterparty, party_names, entity_name)
        bycp[canon.lower()].append(t)
    for canon, ts in bycp.items():
        dirs = {t.direction for t in ts}
        if "C" in dirs and "D" in dirs:
            ds = sorted([_d(t.date) for t in ts if _d(t.date)])
            if ds and (ds[-1] - ds[0]).days <= max(win, 1) * 6:   # both directions, reasonably close
                roundtrips += 1
    if not rows:
        return None, []
    detail = (f"${intra_vol:,.0f} moved among the member's own related entities / owners across "
              f"{len(rows)} transaction(s)"
              + (f"; {roundtrips} counterpart(ies) show two-way (circular) flow" if roundtrips else ""))
    ind = TypologyIndicator(code="B3", title="Related-party / inter-company flows",
                            fintrac_category="Layering through related/commonly-owned entities",
                            count=len(rows), volume=intra_vol, counterparties=_top(cps), detail=detail)
    return (ind, [_mk_flag("B3_related_party", "Intra-network / related-party transfer", t)
                  for t in rows[:_FLAG_CAP]], {"roundtrips": roundtrips})


# --------------------------------------------------------------------------- #
# B4 — round-amount transactions (client-relative, not a blanket rule)        #
# --------------------------------------------------------------------------- #
def _b4(txns, cfg):
    floor = Decimal(str(cfg.get("min_amount", 1000)))
    step = Decimal(str(cfg.get("round_to", 1000)))
    share_gate = float(cfg.get("atypical_share_below", 0.60))
    act = _active(txns)
    rows = [t for t in act if abs(t.amount) >= floor and (abs(t.amount) % step == 0)]
    if not rows:
        return None, []
    share = len(rows) / max(len(act), 1)
    vol = sum(abs(t.amount) for t in rows)
    # client-relative: if round amounts are already this client's norm (e.g. rent/transfers), that's
    # expected, not a red flag — note it as context. Only atypically-round books are a review item.
    atypical = share < share_gate
    ind = TypologyIndicator(code="B4", title="Round-amount transactions",
                            fintrac_category="Round-number amounts atypical of genuine trade",
                            count=len(rows), volume=vol,
                            counterparties=_top([t.counterparty for t in rows]),
                            detail=f"{len(rows)} whole-${int(step):,} transaction(s) "
                                   f"({share:.0%} of activity) — "
                                   + ("atypically round" if atypical else "round amounts are normal for "
                                      "this client (rent/transfers); shown as context"))
    return (ind, [_mk_flag("B4_round_amount", "Round-amount transaction", t)
                  for t in rows[:_FLAG_CAP]], {"atypical": atypical})


# --------------------------------------------------------------------------- #
# B5 — velocity / dormant-reactivation vs the account's own baseline          #
# --------------------------------------------------------------------------- #
def _b5(txns, cfg):
    spike = Decimal(str(cfg.get("spike_multiple", 3.0)))
    dormant = int(cfg.get("dormant_days", 90))
    rows, notes, cps = [], [], []
    by_acct = defaultdict(list)
    for t in _active(txns):
        by_acct[t.sheet].append(t)
    for acct, ts in by_acct.items():
        bymonth = defaultdict(Decimal)
        for t in ts:
            if t.date:
                bymonth[t.date[:7]] += abs(t.amount)
        vals = sorted(bymonth.values())
        if len(vals) >= 3:
            median = vals[len(vals) // 2]
            if median > 0:
                for mo, v in bymonth.items():
                    if v >= spike * median:
                        notes.append(f"{acct} {mo}: ${v:,.0f} (≥{spike}× median ${median:,.0f})")
                        spike_rows = [t for t in ts if (t.date or "")[:7] == mo][:5]
                        rows += spike_rows
                        cps += [t.counterparty for t in spike_rows if t.counterparty]   # feed the gate
        # dormant-reactivation
        ds = sorted([_d(t.date) for t in ts if _d(t.date)])
        for a, b in zip(ds, ds[1:]):
            if (b - a).days >= dormant:
                notes.append(f"{acct}: dormant {(b - a).days} days to {b.isoformat()}")
                break
    if not notes:
        return None, []
    ind = TypologyIndicator(code="B5", title="Velocity / dormant-reactivation",
                            fintrac_category="Atypical activity vs the account's own baseline",
                            count=len(rows), volume=sum((abs(t.amount) for t in rows), Decimal("0")),
                            counterparties=_top(cps), detail="; ".join(notes[:6]))
    return ind, [_mk_flag("B5_velocity", "Velocity / dormant-reactivation", t) for t in rows[:_FLAG_CAP]]


# --------------------------------------------------------------------------- #
# B6 — inconsistent with the business profile (the incongruence lens)         #
# --------------------------------------------------------------------------- #
def _b6(txns, cfg, business_type):
    cash_hi = float(cfg.get("cash_share_high", 0.30))
    retail = {s.lower() for s in cfg.get("retail_types", [])}
    bt = (business_type or "").lower()
    is_retail = any(r in bt for r in retail) if bt else False
    act = _active(txns)
    credits = [t for t in act if t.direction == "C"]
    tot_in = sum((abs(t.amount) for t in credits), Decimal("0"))
    cash_in = sum((abs(t.amount) for t in credits if t.type in ("da", "fd")), Decimal("0"))
    if tot_in <= 0:
        return None, []
    cash_share = float(cash_in / tot_in)
    # a heavy-cash profile on a NON-retail business (consulting / holding) is the classic mismatch
    if bt and not is_retail and cash_share > cash_hi:
        ind = TypologyIndicator(code="B6", title="Inconsistent with business profile",
                                fintrac_category="Activity inconsistent with the entity's profile",
                                count=len(credits),
                                volume=cash_in, counterparties=[],
                                detail=f"cash is {cash_share:.0%} of inflow for a '{business_type}' "
                                       f"business (> {cash_hi:.0%}) — review against stated nature of business")
        return ind, []
    return None, []


# --------------------------------------------------------------------------- #
# B7 — recurring series (rent / utilities / payroll) aggregation              #
# --------------------------------------------------------------------------- #
def _as_date(s):
    """Parse a CleanTxn date string ('YYYY-MM-DD', possibly partial) to a date, else None."""
    try:
        parts = str(s)[:10].split("-")
        return _date(int(parts[0]), int(parts[1]), int(parts[2]))
    except Exception:
        return None


def _is_regular(ts, cadence_days, tol) -> bool:
    """True when the series recurs at a REGULAR interval (weekly/bi-weekly/semi-monthly/monthly),
    not just 'several similar amounts'. A majority of the gaps between dated occurrences must land
    within `tol` days of one of the configured cadences. Without dates we cannot assert a cadence."""
    dates = sorted(d for d in (_as_date(t.date) for t in ts) if d)
    if len(dates) < 2:
        return False
    gaps = [(dates[i] - dates[i - 1]).days for i in range(1, len(dates))]
    gaps = [g for g in gaps if g > 0]
    if not gaps:
        return False
    near = lambda g: any(abs(g - c) <= tol for c in cadence_days)
    return sum(1 for g in gaps if near(g)) >= (len(gaps) + 1) // 2


def _b7(txns, cfg, party_names, entity_name):
    min_occ = int(cfg.get("min_occurrences", 3))
    jitter = Decimal(str(cfg.get("amount_jitter_pct", 5))) / 100
    cadence = [int(d) for d in cfg.get("cadence_days", [7, 14, 15, 30, 31])]
    cad_tol = int(cfg.get("cadence_tolerance_days", 4))
    series = defaultdict(list)
    for t in _active(txns):
        # B7 is the rent/utilities/payroll aggregation requirement — a recurring OBLIGATION, i.e.
        # money leaving at a regular interval. Recurring INBOUND revenue (daily till/ATM/POS
        # settlements) is the member's ordinary business; it is already described by the Source-of-
        # Funds composition and by B8 concentration, and must not be relabelled a rent/payroll
        # obligation. So B7 looks at debits only.
        if t.direction != "D" or not t.counterparty:
            continue
        canon, _ = canonical_counterparty(t.counterparty, party_names, entity_name)
        bucket = (t.sheet, canon.lower(), int(abs(t.amount) / 100))   # ~amount bucket
        series[bucket].append(t)
    found, flag_rows, notes, cps, vol = 0, [], [], [], Decimal("0")
    for (acct, canon, _), ts in series.items():
        if len(ts) < min_occ:
            continue
        amts = [abs(t.amount) for t in ts]
        base = sorted(amts)[len(amts) // 2]
        if base == 0:
            continue
        if not all(abs(a - base) <= jitter * base for a in amts):   # stable amount
            continue
        if not _is_regular(ts, cadence, cad_tol):                   # AND a regular cadence
            continue
        found += 1
        flag_rows += ts[:5]                                         # cap representative rows per series
        vol += sum(amts, Decimal("0"))                             # volume = FULL series, not the cap
        cps.append(ts[0].counterparty or canon)                    # feed the explain-away gate the
        notes.append(f"{ts[0].counterparty or canon}: {len(ts)}× ~${base:,.0f} = ${sum(amts):,.0f}")
    if not found:
        return None, []
    # counterparties MUST be populated (was []): without it the gate can never mark a recurring
    # series to known/intra-network parties as "explained" and defaults everything to review.
    ind = TypologyIndicator(code="B7", title="Recurring outgoing obligations (aggregated)",
                            fintrac_category="Recurring obligations — rent/utilities/payroll completeness",
                            count=found, volume=vol,
                            counterparties=_top(cps), detail="; ".join(notes[:8]))
    return ind, [_mk_flag("B7_recurring", "Recurring outgoing obligation", t)
                 for t in flag_rows[:_FLAG_CAP]]


# --------------------------------------------------------------------------- #
# B8 — counterparty concentration                                             #
# --------------------------------------------------------------------------- #
def _b8(txns, cfg, party_names, entity_name):
    pct = Decimal(str(cfg.get("pct_of_flow", 0.30)))
    min_txns = int(cfg.get("min_txns", 3))
    # Concentration is an EXTERNAL-flow concept: the member's own inter-account transfers and system
    # postings are not a counterparty concentration risk and must not inflate the denominator or
    # appear as a hit. Measure on external flows only.
    from .economic_roles import classify
    roles = classify(txns, party_names, entity_name)
    ext = [t for t, r in zip(txns, roles) if r in ("external_in", "external_out")]
    roll = counterparty_rollup(ext, party_names, entity_name)
    tot_in = sum((v["credit"] for v in roll.values()), Decimal("0"))
    tot_out = sum((v["debit"] for v in roll.values()), Decimal("0"))
    hits = []
    for name, v in roll.items():
        if v["n"] < min_txns:
            continue
        si = (v["credit"] / tot_in) if tot_in else Decimal("0")
        so = (v["debit"] / tot_out) if tot_out else Decimal("0")
        if si >= pct or so >= pct:
            hits.append((name, v, max(si, so)))
    if not hits:
        return None, []
    hits.sort(key=lambda x: -x[2])
    top = hits[0]
    vol = sum((h[1]["credit"] + h[1]["debit"] for h in hits), Decimal("0"))
    ind = TypologyIndicator(code="B8", title="Counterparty concentration",
                            fintrac_category="Concentration of flow in a single counterparty",
                            count=len(hits), volume=vol,
                            counterparties=[h[0] for h in hits[:8]],
                            detail=f"{top[0]} is {float(top[2]):.0%} of flow on one side "
                                   f"({top[1]['n']} txns); {len(hits)} counterpart(ies) over "
                                   f"{float(pct):.0%}")
    return ind, []


# --------------------------------------------------------------------------- #
# B9 — tie transactions to the name screening                                 #
# --------------------------------------------------------------------------- #
def _b9(txns, flagged):
    if not flagged:
        return None, []
    rows, cps = [], []
    for t in _active(txns):
        cp = (t.counterparty or "").lower()
        if cp and any(fn in cp for fn in flagged):
            rows.append(t); cps.append(t.counterparty)
    if not rows:
        return None, []
    ind = TypologyIndicator(code="B9", title="Counterparty matches a screening hit",
                            fintrac_category="Transaction with a sanctions / PEP / adverse-media party",
                            count=len(rows), volume=sum((abs(t.amount) for t in rows), Decimal("0")),
                            counterparties=_top(cps), detail="transactions to/from a screened-hit party")
    return ind, [_mk_flag("B9_screening_tiein", "Counterparty matches a screening hit", t)
                 for t in rows[:_FLAG_CAP]]


# --------------------------------------------------------------------------- #
# B10 — round-trip / circular flow (out then near-equal back, ANY counterparty) #
# --------------------------------------------------------------------------- #
def _b10(txns, cfg, party_names, entity_name):
    """Ownership-agnostic round-trip. For the SAME counterparty, pair a credit with a near-equal
    debit within the window: money sent out and (roughly) the same amount coming back — a near-closed
    loop with little legitimate purpose. This catches the hidden-affiliate circular flow that B3 misses
    (B3 only sees *known* family; this needs no ownership link). The member's own accounts ('self')
    are excluded — moving money between your own chequing/savings is not a round-trip signal. Review
    context like the rest; it does NOT raise the decision floor."""
    win = int(cfg.get("window_days", 30))
    sim = Decimal(str(cfg.get("similarity_pct", 15))) / 100
    floor = Decimal(str(cfg.get("min_amount", 1000)))
    bycp: dict[str, dict[str, list]] = defaultdict(lambda: {"C": [], "D": []})
    for t in _active(txns):
        if not t.counterparty or t.amount is None or abs(t.amount) < floor:
            continue
        if t.direction not in ("C", "D"):
            continue
        canon, hint = canonical_counterparty(t.counterparty, party_names, entity_name)
        if hint == "self":                       # own-account shuffling is not a round-trip
            continue
        bycp[canon][t.direction].append(t)
    rows, cps, loops = [], [], 0
    for canon, sides in bycp.items():
        used = set()
        for c in sides["C"]:
            dc = _d(c.date)
            for di, deb in enumerate(sides["D"]):
                if di in used:
                    continue
                dd = _d(deb.date)
                if dc and dd and abs((dd - dc).days) <= win \
                        and abs(abs(deb.amount) - abs(c.amount)) <= sim * abs(c.amount):
                    loops += 1
                    used.add(di)
                    rows += [c, deb]
                    cps.append(canon)
                    break
    if not rows:
        return None, []
    vol = sum(abs(t.amount) for t in rows)
    ind = TypologyIndicator(code="B10", title="Round-trip (out and back with the same party)",
                            fintrac_category="Circular fund flow / round-tripping (no apparent economic purpose)",
                            count=loops, volume=vol, counterparties=_top(cps),
                            detail=f"{loops} out-and-back loop(s): a credit and a near-equal debit "
                                   f"(within {int(sim * 100)}%) with the same counterparty inside "
                                   f"{win} days — funds leaving and returning with little retention")
    return ind, [_mk_flag("B10_roundtrip", "Round-trip (out and back, same party)", t)
                 for t in rows[:_FLAG_CAP]]


def _top(names: list[str], n: int = 8) -> list[str]:
    seen, out = set(), []
    for x in names:
        x = (x or "").strip()
        if x and x.lower() not in seen:
            seen.add(x.lower()); out.append(x)
        if len(out) >= n:
            break
    return out


# --------------------------------------------------------------------------- #
# explain-away gate + top-level                                               #
# --------------------------------------------------------------------------- #
def _gate(ind: TypologyIndicator, party_names, entity_name, flagged, client_type, meta=None,
          resolutions=None, profile_explains=False) -> None:
    """Set ind.status in-place. 'explained' = fits profile + screening clean (do NOT escalate);
    'review' = surface to a human. The over-escalation guard: ordinary intra-network / known-party
    activity on a clean screen is context, not a verdict driver.

    `profile_explains` is True only for a cash-intensive RETAIL profile with clean screening (set by
    screen() from the client/business type + the SME config flag). For that profile the behavioural
    patterns that are the NORMAL operating cycle of a cash retailer — near-threshold batched cash
    sales (B1, absent an avoidance signature), settlement-in/expenses-out pass-through (B2), and small
    deposit reversals (B10) — are context, matching the SME's own read ("no evidence of cash
    structuring; within the expected range for a cannabis retailer"). Nothing is hidden: the flags,
    amounts and CSV are unchanged; only the status label moves from 'review' to 'explained', and the
    recommendation floor is unaffected (typologies never set the verdict)."""
    meta = meta or {}
    # B6 (incongruence) and B9 (screening hit) are never auto-explained.
    if ind.code in ("B6", "B9"):
        ind.status = "review"
        ind.explain_reason = "incongruence / screening hit — always surfaced"
        return
    # a counterparty that screening flagged → always review
    if _touches_flagged(ind.counterparties, flagged):
        ind.status = "review"
        ind.explain_reason = "involves a counterparty matched by name screening"
        return
    # B1 structuring: for a clean-screening cash-intensive retailer WITHOUT a threshold-avoidance
    # signature (the member also deposits cash over the $10k line — see _b1 meta), near-$10k deposits
    # are batched daily sales, context not structuring. Absent that profile, or when every cash deposit
    # sits just under the line (a real avoidance signature), it stays a review item.
    if ind.code == "B1":
        if profile_explains and meta.get("over_threshold_cash", 0) > 0:
            ind.status = "explained"
            ind.explain_reason = ("near-threshold cash deposits consistent with daily retail sales; the "
                                  "member also deposits cash over the $10k line (no avoidance signature) "
                                  "and screening is clean — context, confirm against sales/Z-reports")
        else:
            ind.status = "review"
            ind.explain_reason = "threshold-avoidance pattern — reviewed regardless of counterparty"
        return
    # B10 round-trip: for a clean-screening retailer, small out-and-back amounts are deposit
    # reversals/adjustments, context. Otherwise a near-closed loop is worth a human look whenever it
    # fires — even among known parties (that IS the related-party circular case).
    if ind.code == "B10":
        if profile_explains:
            ind.status = "explained"
            ind.explain_reason = ("small out-and-back amounts consistent with deposit reversals/"
                                  "adjustments for a cash-intensive retailer; screening clean — context")
        else:
            ind.status = "review"
            ind.explain_reason = "out-and-back loop with the same party — round-trip reviewed regardless of ownership"
        return
    # B2 rapid pass-through: for a clean-screening cash-intensive retailer this is the normal operating
    # cycle (POS settlement in → operating expenses out, thin retention), not layering — context.
    if ind.code == "B2" and profile_explains:
        ind.status = "explained"
        ind.explain_reason = ("in→out operating cycle expected for a cash-intensive retailer (settlement "
                              "in, operating expenses out); screening clean — context")
        return
    # B3 with circular/round-trip flow → review; plain related-party movement → context
    if ind.code == "B3":
        if meta.get("roundtrips", 0):
            ind.status = "review"
            ind.explain_reason = "two-way (circular) related-party flow"
        else:
            ind.status = "explained"
            ind.explain_reason = "ordinary flow among the member's own entities/owners; screening clean"
        return
    # B4 only elevates when round amounts are atypical for this client
    if ind.code == "B4":
        ind.status = "review" if meta.get("atypical", False) else "explained"
        ind.explain_reason = ("round amounts atypical for this client" if ind.status == "review"
                              else "round amounts are this client's norm (rent/transfers)")
        return
    # B2/B5/B7/B8 — explained when every involved counterparty is inside the network/known
    all_known = ind.counterparties and all(
        _is_known(c, party_names, entity_name, resolutions) for c in ind.counterparties)
    if all_known:
        ind.status = "explained"
        ind.explain_reason = ("all counterparties are known/intra-network or resolved as expected for "
                              "the business; screening clean")
    else:
        ind.status = "review"
        ind.explain_reason = "involves an external/unknown counterparty"


def screen(txns, parties=None, findings=None, rules=None, *,
           client_type: str = "", business_type: str = "", entity_name: str = "",
           resolutions=None) -> dict:
    """Run B1–B9 over the transactions. Returns:
        indicators: list[TypologyIndicator]  (review context, with explain-away status set)
        flags:      list[TxnFlag]            (per-row, for the flags table + CSV; rule_id = Bn_*)
        coverage:   float                    (counterparty-extraction coverage)
    The caller feeds `indicators` into the dossier (context for the chain + output) and appends
    `flags` to the deterministic flags. No number here depends on an LLM."""
    rules = rules or {}
    cfg = rules.get("typologies", {}) or {}
    parties = parties or []
    party_names = [p.name for p in parties if getattr(getattr(p, "role", None), "value", "") != "entity"]
    flagged = _flagged_names(findings)

    # A cash-intensive RETAIL profile: for a clean screen, the behavioural typologies that are a
    # retailer's normal operating cycle are context, not review (B1/B2/B10 in _gate). SME-owned via
    # `retail_profile_explains_behavioural` (default on; matches the analyst's read). Any screening-flagged
    # counterparty still forces that indicator to review inside _gate, and the verdict is unaffected.
    _retail_kw = {s.lower() for s in cfg.get("b6_profile_mismatch", {}).get("retail_types", [])} or \
                 {"retail", "retailer", "cannabis", "cannabis_retail", "store", "dispensary"}
    _prof = f"{client_type} {business_type}".lower()
    profile_explains = (bool(cfg.get("retail_profile_explains_behavioural", True))
                        and any(k in _prof for k in _retail_kw))

    detectors = [
        _b1(txns, cfg.get("b1_structuring", {})),
        _b2(txns, cfg.get("b2_passthrough", {})),
        _b3(txns, cfg.get("b3_related_party", {}), party_names, entity_name),
        _b4(txns, cfg.get("b4_round_amount", {})),
        _b5(txns, cfg.get("b5_velocity", {})),
        _b6(txns, cfg.get("b6_profile_mismatch", {}), business_type),
        _b7(txns, cfg.get("b7_recurring", {}), party_names, entity_name),
        _b8(txns, cfg.get("b8_concentration", {}), party_names, entity_name),
        _b9(txns, flagged),
        _b10(txns, cfg.get("b10_roundtrip", {}), party_names, entity_name),
    ]
    indicators, flags = [], []
    for item in detectors:
        ind, fl = item[0], item[1]
        meta = item[2] if len(item) > 2 else {}
        if ind is None:
            continue
        _gate(ind, party_names, entity_name, flagged, client_type, meta, resolutions, profile_explains)
        indicators.append(ind)
        flags.extend(fl)
    return {"indicators": indicators, "flags": flags,
            "coverage": extraction_coverage(txns)}
