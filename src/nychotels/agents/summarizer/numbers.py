"""Number consistency (spec 09): every number in a statement must equal an accepted value.

Digits and number words both count. The accepted set is every number appearing in the
accepted facts (street number, postal code, subway lines, walk minutes). Pure; no model.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

_WORDS = {
    **{w: i for i, w in enumerate(
        ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen", "twenty"]
    )},
    "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80,
    "ninety": 90, "hundred": 100, "thousand": 1000, "million": 1_000_000,
    "dozen": 12, "single-digit": 0,
}  # fmt: skip
_DIGITS = re.compile(r"\d[\d,]*(?:\.\d+)?")
_WORD = re.compile(r"[a-z]+(?:-[a-z]+)*", re.IGNORECASE)


def numbers_in(text: str) -> set[float]:
    """Every number in the text, from digits and from number words ('twenty-one' -> 20, 1)."""
    found: set[float] = set()
    for m in _DIGITS.findall(text):
        found.add(float(m.replace(",", "")))
    for token in _WORD.findall(text):
        for part in token.lower().split("-") + ([token.lower()] if "-" in token else []):
            if part in _WORDS:
                found.add(float(_WORDS[part]))
    return found


def accepted_numbers(values: Iterable[str]) -> set[float]:
    """Numbers of the accepted facts (digits only: their values are structured data)."""
    out: set[float] = set()
    for v in values:
        out |= {float(m.replace(",", "")) for m in _DIGITS.findall(v)}
    return out


def stray_numbers(statement: str, accepted: set[float]) -> list[float]:
    """Numbers in the statement that equal no accepted value, sorted."""
    return sorted(n for n in numbers_in(statement) if n not in accepted)
