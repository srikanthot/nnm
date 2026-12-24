"""Deterministic transaction analysis: clean -> categorize -> flag.

NO LLM here (by design). Rules come from rules/transaction_rules.yaml so the business owner
can change/add thresholds without touching code.
"""
from __future__ import annotations
import os
import re
from collections import Counter, defaultdict
from decimal import Decimal
import yaml

from ..intake.excel_cleaner import CleanTxn, counterparty_rollup
from ..models import AccountActivity, TxnFlag

# strip bank boilerplate so the memo shows the useful part (payee / purpose), not plumbing
_MEMO_NOISE = re.compile(
    r"(post amount\s*\([^)]*\)|service charge\s*\([^)]*\)|- origin \w+|auth by:\s*\d+|"
    r"entered \d+\w*\d*|completed by[^.]*|member\s+\d+|ubtype\s+\S+|descr\w*\s*:?|"
    r"interac email transfer|pre-authorized|pre-auth|clearing|post amount|^\s*-\s*)", re.I)


def _memo_snippet(desc: str, limit: int = 48) -> str:
    """A short, human-readable memo for the flags table when no counterparty was parsed.
    Keeps the distinctive words (payee / purpose), drops the bank plumbing."""
    s = _MEMO_NOISE.sub(" ", desc or "")
    s = re.sub(r"\s+", " ", s).strip(" .:-")
    return s[:limit]

_RULES_PATH = os.path.join(os.path.dirname(__file__), "..", "..", "..", "rules", "transaction_rules.yaml")


def load_rules(path: str | None = None) -> dict:
    with open(path or _RULES_PATH, encoding="utf-8") as f:
        return yaml.safe_load(f)


def categorize(txns: list[CleanTxn], rules: dict,
               party_names: list[str] | None = None, entity_name: str = "") -> list[AccountActivity]:
    cat_credit = rules.get("categories", {}).get("credits", {})
    cat_debit = rules.get("categories", {}).get("debits", {})
    # Only EXTERNAL member money is credit/debit; own-account transfers, system postings, returns and
    # unresolved-direction rows go to `other_categories` (retained, never in the inflow/outflow total)
    # — so §6 cannot be inflated by them and agrees with §6b Source-of-Funds. party_names/entity_name
    # MUST be threaded through so the name-resolved own-account ('self') rows classify identically to
    # §6b; without them an own-name counterparty at another FI would land in §6 credit but §6b inflow
    # would exclude it, re-opening the §6-vs-§6b contradiction this routing exists to close.
    from .economic_roles import classify
    roles = classify(txns, party_names, entity_name)
    _OTHER_LABEL = {"internal_transfer": "Inter-account transfers (own accounts — not inflow/outflow)",
                    "system": "System / bookkeeping postings (not member money)",
                    "reversal": "Returns / reversals (money returned)",
                    "other": "Unresolved-direction entries (review)"}
    by_acct: dict[str, AccountActivity] = {}
    for t, role in zip(txns, roles):
        if role == "opening":
            continue
        aa = by_acct.setdefault(t.sheet, AccountActivity(account=t.sheet))
        # keep money Decimal-exact: a missing amount is Decimal("0"), never an int 0.
        amt = abs(t.amount) if t.amount is not None else Decimal("0")
        if role == "external_in":
            label = cat_credit.get(t.type, f"Other credits ({t.type})")
            aa.credit_categories[label] = round(aa.credit_categories.get(label, Decimal("0")) + amt, 2)
        elif role == "external_out":
            label = cat_debit.get(t.type, f"Other debits ({t.type})")
            aa.debit_categories[label] = round(aa.debit_categories.get(label, Decimal("0")) + amt, 2)
        else:
            label = _OTHER_LABEL.get(role, "Other (review)")
            aa.other_categories[label] = round(aa.other_categories.get(label, Decimal("0")) + amt, 2)
    return list(by_acct.values())


def _match(t: CleanTxn, types: set, desc_contains: list, desc_excludes: list) -> bool:
    """Type + description filter — lets a rule target e.g. cash deposits only (da, not cheque)."""
    if types and t.type not in types:
        return False
    d = (t.desc or "").lower()
    if desc_contains and not any(k in d for k in desc_contains):
        return False
    if desc_excludes and any(k in d for k in desc_excludes):
        return False
    return True


def flag(txns: list[CleanTxn], rules: dict) -> list[TxnFlag]:
    flags: list[TxnFlag] = []
    cp_counts = Counter(t.counterparty for t in txns if t.counterparty)
    for r in rules.get("flags", []):
        rid = r["id"]
        types = set(r.get("types", []))
        dcontains = [k.lower() for k in r.get("desc_contains", [])]
        dexcludes = [k.lower() for k in r.get("desc_excludes", [])]
        # flag_all: every transaction of these types (e.g. all wire transfers, all cheques)
        if r.get("flag_all"):
            for t in txns:
                if not _match(t, types, dcontains, dexcludes):
                    continue
                flags.append(TxnFlag(rule_id=rid, description=r["description"], account=t.sheet,
                                     amount=abs(t.amount or 0), date=t.date, counterparty=t.counterparty,
                                     memo=_memo_snippet(t.desc)))
            continue
        # per-transaction amount threshold
        if "amount_gte" in r and "amount_between" not in r:
            for t in txns:
                if not _match(t, types, dcontains, dexcludes):
                    continue
                if (t.amount or 0) and abs(t.amount) >= r["amount_gte"]:
                    flags.append(TxnFlag(rule_id=rid, description=r["description"], account=t.sheet,
                                         amount=abs(t.amount), date=t.date, counterparty=t.counterparty,
                                         memo=_memo_snippet(t.desc)))
        # monthly aggregate threshold, PER STORE (account) — the "single store" rule. Keying by
        # (account, month) not month-only, and stamping the account on the flag so it's auditable.
        if "monthly_sum_gte" in r:
            by_am: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
            for t in txns:
                if not _match(t, types, dcontains, dexcludes):
                    continue
                if not t.date:
                    continue
                by_am[(t.sheet, t.date[:7])] += abs(t.amount or 0)
            for (acct, month), total in sorted(by_am.items()):
                if total >= r["monthly_sum_gte"]:
                    flags.append(TxnFlag(rule_id=rid, account=acct,
                                         description=f"{r['description']}: {acct} {month} total ${total:,.0f}",
                                         amount=round(total, 2), date=month))
        if "amount_between" in r:
            lo, hi = r["amount_between"]
            hits = [t for t in txns if t.amount and lo <= abs(t.amount) <= hi]
            if len(hits) >= r.get("min_occurrences", 1):
                for t in hits:
                    flags.append(TxnFlag(rule_id=rid, description=r["description"],
                                         account=t.sheet, amount=abs(t.amount), date=t.date,
                                         counterparty=t.counterparty, memo=_memo_snippet(t.desc)))
        if "min_txn_per_counterparty" in r:
            for cp, n in cp_counts.items():
                if n >= r["min_txn_per_counterparty"]:
                    flags.append(TxnFlag(rule_id=rid,
                                         description=f"{r['description']}: {cp} ({n} txns)"))
    return flags


def analyze(txns: list[CleanTxn], rules: dict | None = None,
            party_names: list[str] | None = None, entity_name: str = ""):
    rules = rules or load_rules()
    return {
        "activity": categorize(txns, rules, party_names, entity_name),
        "flags": flag(txns, rules),
        "counterparties": counterparty_rollup(txns, party_names, entity_name),
    }
