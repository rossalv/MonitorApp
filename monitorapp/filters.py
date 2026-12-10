"""Keyword filters, sneaker-bot style.

Comma-separated terms, case-insensitive:

    +dunk, +low, -kids        must mention "dunk" AND "low", must not mention "kids"
    jordan|dunk, -gs          "jordan" OR "dunk", and not "gs"
    air max 90                all three words must appear (order does not matter)

A term without a sign counts as ``+``. Empty keywords match everything.
"""

from __future__ import annotations

import functools
import re
from dataclasses import dataclass, field

_WORD_SPLIT = re.compile(r"\s+")


@dataclass
class KeywordFilter:
    positive: list[list[list[str]]] = field(default_factory=list)  # AND of (OR of (AND of words))
    negative: list[list[list[str]]] = field(default_factory=list)  # any match rejects
    raw: str = ""

    @classmethod
    def parse(cls, text: str | None) -> "KeywordFilter":
        flt = cls(raw=(text or "").strip())
        for term in re.split(r"[,\n]", text or ""):
            term = term.strip()
            if not term:
                continue
            neg = term.startswith("-")
            if term[0] in "+-":
                term = term[1:].strip()
            if not term:
                continue
            alts = [[w for w in _WORD_SPLIT.split(alt.strip().lower()) if w]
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
        if any(self._term_hit(term, hay) for term in self.negative):
            return False
        return all(self._term_hit(term, hay) for term in self.positive)

    @staticmethod
    def _term_hit(alts: list[list[str]], hay: str) -> bool:
        return any(all(_word_re(word).search(hay) for word in words) for words in alts)


@functools.lru_cache(maxsize=1024)
def _word_re(word: str) -> re.Pattern:
    """``word`` at the start of a word: "dunk" matches "dunks", "low" not "yellow"."""
    return re.compile(r"(?<![^\W_])" + re.escape(word))
