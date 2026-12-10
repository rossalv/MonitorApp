"""Keyword filters, sneaker-bot style. Case-insensitive; terms are separated by
commas, new lines, or a space before a sign:

    +dunk, +low, -kids        must mention "dunk" AND "low", must not mention "kids"
    +dunk +low -kids          the same
    jordan+retro              "jordan" AND "retro" (a + inside a term joins words)
    jordan|dunk, -gs          "jordan" OR "dunk", and not "gs"
    air max 90                all three words must appear (order does not matter)

A term without a sign counts as ``+``. Wanted words match anywhere, even inside a
longer word, like the original monitors: "boost" matches "Ultraboost", "fifty"
matches "59FIFTY", "v2" matches "350v2". Unwanted (``-``) words only match at the
start of a word, so "-gs" skips "Jordan 1 GS" but not "Kings".
Empty keywords match everything.
"""

from __future__ import annotations

import functools
import re
from dataclasses import dataclass, field

_TERM_SPLIT = re.compile(r"[,\n]|\s+(?=[+-]\S)")
_WORD_SPLIT = re.compile(r"\s+")


@dataclass
class KeywordFilter:
    positive: list[list[list[str]]] = field(default_factory=list)  # AND of (OR of (AND of words))
    negative: list[list[list[str]]] = field(default_factory=list)  # any match rejects
    raw: str = ""

    @classmethod
    def parse(cls, text: str | None) -> "KeywordFilter":
        flt = cls(raw=(text or "").strip())
        for term in _TERM_SPLIT.split(text or ""):
            term = term.strip()
            if not term:
                continue
            neg = term.startswith("-")
            if term[0] in "+-":
                term = term[1:].strip()
            if not term:
                continue
            alts = [[w for w in _WORD_SPLIT.split(alt.replace("+", " ").strip().lower()) if w]
                    for alt in term.split("|")]
            alts = [a for a in alts if a]
            if not alts:
                continue
            (flt.negative if neg else flt.positive).append(alts)
        return flt

    @property
    def empty(self) -> bool:
        return not self.positive and not self.negative

    def matches(self, *texts: str) -> bool:
        hay = " ".join(t for t in texts if t).lower()
        if any(_term_hit(term, hay, _starts_a_word) for term in self.negative):
            return False
        return all(_term_hit(term, hay, _appears) for term in self.positive)


def _term_hit(alts: list[list[str]], hay: str, hit) -> bool:
    return any(all(hit(word, hay) for word in words) for words in alts)


def _appears(word: str, hay: str) -> bool:
    return word in hay


def _starts_a_word(word: str, hay: str) -> bool:
    return _word_re(word).search(hay) is not None


@functools.lru_cache(maxsize=1024)
def _word_re(word: str) -> re.Pattern:
    """``word`` at the start of a word: "dunk" matches "dunks", "low" not "yellow"."""
    return re.compile(r"(?<![^\W_])" + re.escape(word))
