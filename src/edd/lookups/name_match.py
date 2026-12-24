"""Robust business-name matching for registry lookups.

Why this exists: a BC cannabis member is almost always a *numbered company* doing
business under a trade name, e.g.

    "1234567 B.C. Ltd. DBA Evergreen Fields"
     ^^^^^^^ incorporation #   ^^^^^^^^^^^^^ trade / store name

The registry (Health Canada / BC LCRB) may list the SAME business under any of:
    - the trade name only            -> "Evergreen Fields Cannabis"
    - the numbered legal name + DBA   -> "1234567 B.C. Ltd. d.b.a. Evergreen Fields"
    - the numbered legal name only    -> "1234567 B.C. Ltd."

Matching the full raw string against the full registry string misses all but an
exact hit, because the incorporation number and the "B.C. Ltd." boilerplate drown
out the distinctive trade name. So we split every name into its parts and match
each part against the corresponding part of each registry row:

    * number  — the incorporation number. An exact number match is DEFINITIVE (100).
    * trade   — the DBA / trade name (what a store is usually listed as). Primary text signal.
    * legal   — the legal name before the DBA.
    * full    — the whole thing, DBA marker removed.

The best score across the forms wins. A text match needs at least two meaningful
tokens on the shorter side, so a lone generic word ("cannabis") can't match.
"""
from __future__ import annotations
import re
from rapidfuzz import fuzz

# company-form suffixes and the DBA marker — noise for matching
_SUFFIX = re.compile(r"\b(ltd|inc|corp|incorporated|limited|co|company|holdings|"
                     r"enterprises|group|the)\b\.?", re.I)
_DBA = re.compile(r"\b(d\.?\s*b\.?\s*a\.?|doing business as|o\s*/\s*a)\b", re.I)
# a leading incorporation number: "1234567 B.C. Ltd", "7654321 Canada Ltd"
_LEAD_NUM = re.compile(r"\b(\d{5,})\b")
# connectors that add no identity; 'b'/'c' are the shards of "B.C." after punctuation strip
_STOP = {"and", "the", "of", "o", "a", "dba", "b", "c", "bc"}
# industry / retail descriptors that do NOT identify a specific business. An extra copy of one
# of these on the longer name doesn't make it a different entity (so a registry DBA listed as
# "Evergreen Fields Cannabis" still matches the query "Evergreen Fields"), but a DISTINCTIVE
# extra token does — "Green Leaf" is NOT "Green Leaf Wellness Society".
_GENERIC = frozenset({"cannabis", "canna", "weed", "thc", "cbd", "hemp", "dispensary",
                      "botanical", "botanicals", "collective", "retail", "store", "shop",
                      "cultivation", "products", "brands", "farms", "gardens"})


def _clean(s: str) -> str:
    s = (s or "").lower()
    s = _SUFFIX.sub(" ", s)
    s = re.sub(r"[^a-z0-9 ]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _core(s: str) -> str:
    """Cleaned, with connector/boilerplate tokens dropped — the identity tokens only."""
    return " ".join(t for t in _clean(s).split() if t not in _STOP and not t.isdigit())


def forms(name: str) -> dict:
    """Break a business name into the matchable forms described in the module docstring."""
    raw = (name or "").strip()
    m = _DBA.search(raw)
    before, after = (raw[:m.start()], raw[m.end():]) if m else (raw, "")
    num = ""
    mn = _LEAD_NUM.search(before) or _LEAD_NUM.search(raw)
    if mn:
        num = mn.group(1)
    # 'full' = whole string with the DBA *word* removed (keep both legal + trade tokens)
    full_src = _DBA.sub(" ", raw)
    return {
        "number": num,
        "trade": _core(after),
        "legal": _core(before),
        "full": _core(full_src),
    }


def _subset_is_generic(qa: str, qb: str) -> bool:
    """When one token set is a STRICT subset of the other, is the difference only generic
    descriptors? If so the subset still denotes the same business and token_set_ratio's 100 is
    trustworthy. If the longer name carries a DISTINCTIVE extra token it is a different, more
    specific entity and the 100 is the classic subset false-positive — reject it."""
    sa, sb = set(qa.split()), set(qb.split())
    if sa == sb:
        return True
    short, long_ = (sa, sb) if len(sa) <= len(sb) else (sb, sa)
    if not short < long_:                  # not a strict subset -> this guard does not apply
        return True
    return all(t in _GENERIC for t in (long_ - short))


def score_forms(a: dict, b: dict) -> int:
    """Best similarity between two pre-split names. Exact incorporation # == 100."""
    if a["number"] and a["number"] == b["number"]:
        return 100
    best = 0
    for ak in ("trade", "full", "legal"):
        qa = a[ak]
        if len(qa.split()) < 2:            # need ≥2 identity tokens on the query side
            continue
        for bk in ("trade", "full", "legal"):
            qb = b[bk]
            if len(qb.split()) < 2:
                continue
            # token_set_ratio returns ~100 when one name's tokens are a subset of the other's.
            # Trust that only when the extra tokens are generic; otherwise fall back to the
            # order-invariant token_sort_ratio, which penalizes the distinctive extra tokens.
            sc = int(fuzz.token_set_ratio(qa, qb))
            if not _subset_is_generic(qa, qb):
                sc = min(sc, int(fuzz.token_sort_ratio(qa, qb)))
            best = max(best, sc)
    return best


def best_match(query: str, rows, name_of, threshold: int = 88):
    """Return (row, score) for the best registry row at/above threshold, else (None, score).

    rows      : iterable of registry records
    name_of   : callable(row) -> the registry's name string for that record
    """
    qf = forms(query)
    best_row, best = None, 0
    for row in rows:
        sc = score_forms(qf, forms(name_of(row)))
        if sc > best:
            best_row, best = row, sc
        if best == 100:
            break
    return (best_row, best) if best >= threshold else (None, best)
