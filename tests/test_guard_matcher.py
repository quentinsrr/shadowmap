"""The indexed matcher must count exactly like the regex alternation it replaces."""

import random

from shadowmap.env_guard import _compile, _Matcher

PIECES = ["ab", "abc", "b", "x1", "_", "-", " ", ".", "é", "Ab", "1", "c_d"]


def test_matcher_counts_like_regex():
    rng = random.Random(7)
    for _ in range(3000):
        terms = {"".join(rng.choices(PIECES, k=rng.randint(1, 3))).strip() for _ in range(rng.randint(1, 6))}
        terms = {t for t in terms if t}
        text = "".join(rng.choices(PIECES, k=rng.randint(0, 25)))
        expected = len(_compile(terms).findall(text)) if terms else 0
        assert _Matcher(terms).count(text) == expected, (terms, text)


def test_shared_prefixes_stay_linear():
    """Names sharing a first word (col_..., id_...) once made every match try every name."""
    import time

    matcher = _Matcher({f"col_{i}_{j}" for i in range(100) for j in range(300)})
    text = "select x_col_1_5 from col_99_299 where col_3 = 1\n" * 4000
    start = time.perf_counter()
    assert matcher.count(text) == 8000
    assert time.perf_counter() - start < 2  # about 0.05 s; seconds per 100 KB before the fix
