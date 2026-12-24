"""Source of Funds / Source of Wealth / Beneficial Ownership — DETERMINISTIC review context.

All three EDD elements are computed in pure Python over the extracted parties, the clean
transactions and the counterparty rollup. They are REVIEW CONTEXT, exactly like the B1–B9
typologies: they feed the Reasoner/Critic/Reviewer chain and the Word report, and they emit RFI
items, but they do NOT raise the decision-gate floor — only screening findings + the data-quality
gates do (fail-closed stays screening-only, over-escalation guard intact). The LLM computes nothing.

- Beneficial Ownership (BO): structure the declared owners/controllers, their screening result, and
  whether they also transact with the entity (ties to the B3 related-party typology).
- Source of Funds (SoF): the inflow composition for THIS review period by channel + top inbound
  counterparties + a business-type consistency check. Uses the FULL channel set the analyst scrutinises
  (cash, cheque, POS/merchant, e-transfer, wire, inter-account) — not just cash/e-transfer/wire.
- Source of Wealth (SoW): surfaced from the KYC (declared capitalization) or flagged as an RFI.
  NOT derivable from 6 months of transactions, so never fabricated.
"""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal

from ..intake.excel_cleaner import CleanTxn, canonical_counterparty
from ..models import BeneficialOwner, SourceOfFunds, Party, NameFinding

# BO = the owners / controllers the KYC lists. Every Direct Related Party is screened, so the BO
# set is all non-entity parties (owners, directors, officers, signing officers, POAs).
_OWNER_ROLES = {"owner", "director", "officer", "signing_officer", "other"}

# Inflow channel map (credit side), by the type codes in rules/transaction_rules.yaml. da = deposit
# (cash OR cheque — the description says which); fd = pure cash/ATM; paci = merchant/POS pre-auth
# credit; emtc = e-transfer in; mtsc = wire in; ti = inter-account in.
_CHEQUE_DESC = ("cheque", "chq", "check")


def _channel(t: CleanTxn) -> str:
    ty = (t.type or "").lower()
    desc = (t.desc or "").lower()
    if ty in ("da", "fd"):
        if ty == "da" and any(c in desc for c in _CHEQUE_DESC):
            return "Cheque deposits"
        return "Cash deposits"
    if ty == "paci":
        return "Merchant / POS settlement (PAC)"
    if ty == "emtc":
        return "Incoming e-transfers"
    if ty == "mtsc":
        return "Incoming wires"
    if ty == "ti":
        return "Inter-account transfers in"
    return "Other credits"


def _is_retail(business_type: str, client_type: str) -> bool:
    bt = f"{business_type} {client_type}".lower()
    return any(k in bt for k in ("retail", "store", "dispensary", "shop"))


def _is_processor(business_type: str) -> bool:
    bt = (business_type or "").lower()
    return any(k in bt for k in ("process", "cultivat", "grow", "micro", "nursery", "producer"))


def source_of_funds(txns: list[CleanTxn], roll: dict, party_names: list[str], entity_name: str,
                    business_type: str = "", client_type: str = "") -> SourceOfFunds:
    """Inflow composition for the review period + a business-type consistency check. Review context.
    Source of Funds is EXTERNAL inflow only — the member's own inter-account transfers, system/
    bookkeeping postings and returns/reversals are NOT sources of funds (they inflated the naive
    all-credit sum several-fold on real cases). They are RETAINED and shown on their own lines."""
    from .economic_roles import classify, member_totals, transfer_breakdown
    roles = classify(txns, party_names, entity_name)
    mt = member_totals(txns, roles)
    tb = transfer_breakdown(txns, roles)
    credits = [t for t, r in zip(txns, roles) if r == "external_in" and t.amount is not None]
    total = sum((abs(t.amount) for t in credits), Decimal("0"))
    by_ch_val: dict[str, Decimal] = defaultdict(Decimal)
    by_ch_cnt: dict[str, int] = defaultdict(int)
    for t in credits:
        ch = _channel(t)
        by_ch_val[ch] += abs(t.amount)
        by_ch_cnt[ch] += 1

    channels = []
    for ch, v in sorted(by_ch_val.items(), key=lambda kv: -kv[1]):
        pct = (float(v / total) * 100) if total else 0.0
        channels.append(f"{ch} — {pct:.0f}% (${v:,.0f}, {by_ch_cnt[ch]} txns)")

    # inter-account transfers / system postings / returns are RETAINED but shown separately — never
    # part of the inflow composition above. (Clearly labelled so N/A readers don't mistake them.)
    seg = []
    if mt["internal_transfer"]:
        line = (f"Inter-account transfers among the member's own accounts (NOT a source of funds): "
                f"${mt['internal_transfer']:,.0f}")
        # blank-counterparty rows PROVEN own-account by a matching opposite leg on a sibling sheet —
        # structural, not just the transfer type code (surface so the analyst sees the proof basis).
        if tb.get("leg_proven_amt"):
            line += (f" — including ${tb['leg_proven_amt']:,.0f} across {tb['leg_proven_n']} row(s) with "
                     f"no counterparty named but matched to an opposite leg on a sibling account (own-account sweep)")
        # the RESIDUAL blank-counterparty subset — classified by transfer type code alone, no leg or
        # name match: the real data-quality flag the analyst must confirm are own-account.
        if tb["uncaptured_amt"]:
            line += (f" — and ${tb['uncaptured_amt']:,.0f} across {tb['uncaptured_n']} row(s) with NO "
                     f"counterparty captured and no matching leg (classified by transfer type only; confirm these are own-account)")
        seg.append(line)
    if mt["system"]:
        seg.append(f"System / bookkeeping postings (NOT member money): ${mt['system']:,.0f}")
    if mt["reversal"]:
        seg.append(f"Returns / reversals (money returned — NOT new inflow): ${mt['reversal']:,.0f}")
    if mt["other"]:
        seg.append(f"Unresolved-direction entries (review): ${mt['other']:,.0f}")
    channels = channels + seg

    # top inbound counterparties by EXTERNAL credit value — exclude the member's own accounts (self)
    top = sorted(((n, e) for n, e in roll.items()
                  if e.get("credit", 0) > 0 and e.get("kind_hint") != "self"),
                 key=lambda kv: -kv[1]["credit"])[:5]
    # label only carries a kind when it is informative (cash / related-party / institution); a bare
    # external counterparty needs no "(counterparty)" suffix — that was noise on every line.
    _KIND_LABEL = {"cash": "cash deposits", "related_party": "related party",
                   "institution": "institution", "self": "own account"}
    top_inbound = [f"{n} — ${e['credit']:,.0f}"
                   + (f" ({_KIND_LABEL[e['kind_hint']]})" if e.get("kind_hint") in _KIND_LABEL else "")
                   for n, e in top]

    # ---- business-type consistency (deliberately CONSERVATIVE — over-flagging is the risk) -------
    # We flag ONLY the retail-specific signals that B1–B9 do not already cover. Counterparty
    # CONCENTRATION (incl. a large inflow from one external party) is deliberately NOT re-checked
    # here: that is B8, which already runs through the explain-away gate, so a legitimate merchant/
    # a POS processor providing most of a retailer's inflow is not double-flagged.
    reasons: list[str] = []
    retail = _is_retail(business_type, client_type)
    proc = _is_processor(business_type)
    wire_val = by_ch_val.get("Incoming wires", Decimal("0"))
    wire_share = float(wire_val / total) if total else 0.0
    # retailers are cash/POS/e-transfer businesses; material inbound wires are atypical for them
    if retail and not proc and wire_share > 0.10:
        reasons.append(f"inbound wires are {wire_share:.0%} of inflow (${wire_val:,.0f}) — atypical for a "
                       f"cannabis retailer (expected: cash + POS/debit + customer e-transfers); confirm "
                       f"the remitter(s) and purpose")
    # round-sum injection: a large, whole-$10k credit arriving OUTSIDE the normal sales channels
    # (POS/e-transfer/cash) and outside internal transfers looks like a capital injection, not
    # revenue. Round POS settlements / cash deposits are NOT flagged here (they're sales / B1's job).
    _SALES_OR_INTERNAL = {"paci", "emtc", "da", "fd", "ti"}
    for t in credits:
        a = abs(t.amount)
        if (t.type or "").lower() not in _SALES_OR_INTERNAL and a >= 50000 and a % Decimal("10000") == 0:
            reasons.append(f"round-sum inflow ${a:,.0f} on {t.date or '?'} via '{t.type}' "
                           f"({t.counterparty or t.desc or 'counterparty unknown'}) — confirm it is "
                           f"business revenue, not an undisclosed capital injection")
            break

    return SourceOfFunds(
        business_type=business_type or client_type, inflow_total=total,
        channels=channels, top_inbound=top_inbound,
        status="review" if reasons else "consistent", reasons=reasons)


def _screening_label(nf: NameFinding | None) -> str:
    if nf is None:
        return "not-screened"
    if not getattr(nf, "sanctions_screened", True) or not getattr(nf, "pep_screened", True) \
            or not getattr(nf, "search_ran", True):
        return "screening-incomplete"
    if getattr(nf, "sanctions_hit", False):
        return "sanctions"
    if getattr(nf, "pep_hit", False):
        return "pep"
    dec = getattr(getattr(nf, "decision", None), "value", getattr(nf, "decision", ""))
    if dec == "true_match":
        return "adverse(true)"
    return "clear"


def _pct(ownership: str) -> float | None:
    s = (ownership or "").strip().replace("%", "")
    try:
        return float(s)
    except Exception:
        return None


def beneficial_ownership(parties: list[Party], findings: list[NameFinding], roll: dict,
                         party_names: list[str], entity_name: str) -> tuple[list[BeneficialOwner], list[str]]:
    """Structure the declared owners/controllers. Returns (owners, rfi_items). Review context: a BO
    screening hit already floors through that party's NameFinding; here we only surface + RFI."""
    find_by_name = {(f.name or "").lower(): f for f in (findings or [])}
    roll_lower = {k.lower(): v for k, v in roll.items()}
    owners: list[BeneficialOwner] = []
    for p in parties:
        role = getattr(getattr(p, "role", None), "value", "")
        if role == "entity":
            continue
        nf = find_by_name.get((p.name or "").lower())
        screening = _screening_label(nf)
        # does this owner also appear as a transaction counterparty? (ties to B3 related-party)
        canon, _ = canonical_counterparty(p.name, party_names, entity_name)
        is_cp = (p.name.lower() in roll_lower) or (canon.lower() in roll_lower)
        flags = []
        if screening in ("sanctions", "pep", "adverse(true)"):
            flags.append(f"screening {screening} — see party screening")
        if screening in ("screening-incomplete", "not-screened"):
            flags.append("screening did not complete for this owner")
        if is_cp:
            flags.append("also transacts with the entity (related-party — see B3)")
        owners.append(BeneficialOwner(name=p.name, role=p.title or role, ownership=p.ownership,
                                      screening=screening, is_counterparty=is_cp, flags=flags))

    # ---- entity-level BO opacity flags -> RFI items (NOT a floor; floor stays screening-only) ---
    rfi: list[str] = []
    if not owners:
        rfi.append("No beneficial owners / controllers are identified in the KYC — obtain the "
                   "ownership & control structure (natural persons ≥25% or with effective control).")
    else:
        stated = [(_pct(o.ownership)) for o in owners]
        pcts = [x for x in stated if x is not None]
        if not pcts:
            rfi.append("Beneficial-ownership percentages are not stated — confirm each owner's % "
                       "and that the declared owners account for ≥75% / full control of the entity.")
        elif not (90.0 <= sum(pcts) <= 110.0):
            rfi.append(f"Declared ownership sums to {sum(pcts):.0f}% (not ~100%) — confirm the full "
                       f"ownership structure; an unaccounted remainder may hide a beneficial owner.")
    return owners, rfi


# SoW keyword surfaces (what the KYC might state about how capital was accumulated)
_SOW_KEYS = ("source of wealth", "source of funds", "capitalization", "capitalisation",
             "funding", "equity", "investor", "net worth", "annual sales", "revenue projection")


def source_of_wealth_note(kv: dict[str, str]) -> tuple[str, list[str]]:
    """Surface declared capitalization from the KYC key/value fields, or flag an RFI. Returns
    (note, rfi_items). SoW is NOT derivable from 6 months of transactions — never computed."""
    for k, v in (kv or {}).items():
        kl = k.lower()
        if any(key in kl for key in _SOW_KEYS) and v.strip() and v.strip().lower() not in ("n/a", "none", "-"):
            return (f"Declared on the KYC — {k.strip()}: {v.strip()}", [])
    return ("", ["Source of Wealth is not documented in the KYC — obtain the entity's/owners' "
                 "declared source of wealth (equity, investors, prior business, loans) as an RFI; "
                 "it cannot be derived from the transaction data alone."])
