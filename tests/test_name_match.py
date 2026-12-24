"""Name-matching guardrails — the wrong-person / wrong-company false-positive guard.

A registry or watchlist "match" that clears or condemns the wrong entity is the #1 AML
false-positive risk. These tests pin the deterministic string-match behaviour: genuine
matches hold through punctuation/ordering/legal-suffix noise, and plausible-but-different
names do NOT match. (Identity confirmation on DOB/address is a separate Phase-4 gate.)
Run: pytest -q
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from edd.lookups.name_match import best_match, score_forms, forms

TH = 85


def _rows(*names):
    return [(n,) for n in names]


def match(query, *registry, threshold=TH):
    return best_match(query, _rows(*registry), lambda r: r[0], threshold)[0]


# ---- genuine matches must hold -------------------------------------------------------
def test_exact_and_punctuation():
    assert match("Terra Labs Inc", "Terra Labs Inc.") is not None
    assert match("Cedar Grove Cannabis Co.", "Cedar Grove Cannabis Co") is not None


def test_word_order_invariant():
    # same tokens, reordered -> still the same entity
    assert match("Cannabis Cedar Grove", "Cedar Grove Cannabis") is not None


def test_legal_suffix_noise():
    assert match("Delta Harbour Cannabis Ltd.", "Delta Harbour Cannabis Limited") is not None


# ---- wrong entity must NOT match -----------------------------------------------------
def test_subset_is_not_a_match():
    # "Green Leaf" is a subset of a longer, different business — token_set_ratio=100 trap
    assert match("Green Leaf Holdings", "Green Leaf Wellness Society") is None


def test_different_company_no_match():
    assert match("Acme Bakery Ltd", "Cedar Grove Cannabis Co") is None


def test_shared_common_word_no_match():
    # both contain "Cannabis" but are different operators
    assert match("Pacific Coast Cannabis", "Prairie Cannabis Collective") is None


# ---- scoring sanity ------------------------------------------------------------------
def test_score_is_symmetric_and_bounded():
    a, b = forms("Cedar Grove Cannabis"), forms("Cedar Grove Cannabis Co")
    s1, s2 = score_forms(a, b), score_forms(b, a)
    assert 0 <= s1 <= 100 and abs(s1 - s2) <= 1


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("ALL NAME-MATCH TESTS PASS")
