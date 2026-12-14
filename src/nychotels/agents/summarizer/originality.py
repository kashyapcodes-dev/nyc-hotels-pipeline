"""Originality check (spec 09, code): a statement must not reuse a source page's wording.

Fails on a shared 6-word sequence or a shared substring of 40 or more characters between a
statement and any source page (all pages the run read, not just the cited ones). Text is
normalized first (case, accents, punctuation). Accepted claim values (name, address, lines,
...) are masked in both texts before comparing, so stating the hotel's name or street is
never copying; a masked value also breaks a word sequence, so no match spans it. Pure.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence

from nychotels.domain.text import normalize_text

NGRAM_WORDS = 6
SUBSTRING_CHARS = 40
MIN_MASK_CHARS = 3  # masking 'a' or '1' would erase half the text
_BREAK = "|"


def _segments(text: str, masks: Sequence[str]) -> list[str]:
    """Normalized text split at masked values (longest mask first)."""
    s = normalize_text(text)
    for mask in masks:
        s = re.sub(rf"(?<![0-9a-z]){re.escape(mask)}(?![0-9a-z])", f" {_BREAK} ", s)
    return [seg.strip() for seg in s.split(_BREAK) if seg.strip()]


def _normalized_masks(values: Iterable[str]) -> list[str]:
    masks = {normalize_text(v) for v in values}
    return sorted((m for m in masks if len(m) >= MIN_MASK_CHARS), key=len, reverse=True)


def _grams(segments: Sequence[str]) -> set[tuple[str, ...]]:
    out: set[tuple[str, ...]] = set()
    for seg in segments:
        words = seg.split()
        out.update(tuple(words[i : i + NGRAM_WORDS]) for i in range(len(words) - NGRAM_WORDS + 1))
    return out


def reuses_source(statement: str, pages: Sequence[str], mask_values: Iterable[str]) -> str | None:
    """None when original; otherwise which rule failed ('6-gram' or '40-char')."""
    masks = _normalized_masks(mask_values)
    mine = _segments(statement, masks)
    mine_grams = _grams(mine)
    for page in pages:
        theirs = _segments(page, masks)
        if mine_grams & _grams(theirs):
            return f"shares a {NGRAM_WORDS}-word sequence"
        haystack = _BREAK.join(theirs)
        for seg in mine:
            for i in range(len(seg) - SUBSTRING_CHARS + 1):
                if seg[i : i + SUBSTRING_CHARS] in haystack:
                    return f"shares {SUBSTRING_CHARS}+ characters"
    return None
