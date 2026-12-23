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
