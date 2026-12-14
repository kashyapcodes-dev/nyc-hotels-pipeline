"""Clock times in page text (check-in / check-out): `times_in` and the field parsers built on it."""

from __future__ import annotations

import re

_AMPM = r"(?:a\.?\s?m\b\.?|p\.?\s?m\b\.?)"


# an hour never follows a word character, a currency sign or a number's separator, so
# prices ("$12.50"), decimals ("1.15 miles") and longer numbers ("212.555") are not times
def _hm(n: int) -> str:
    return rf"(?<![\w$€£.,:])(?P<h{n}>\d{{1,2}})"


_MIN = r"(?P<m{n}>\d{{2}})(?![\d.,:])"
_TIME = re.compile(
    r"\b(?P<noon>noon|midday)\b|\b(?P<midnight>midnight)\b"
    rf"|{_hm(1)}(?::|h){_MIN.format(n=1)}\s*(?P<ap1>{_AMPM})?"  # 15:00, 3:00 pm, 15h00
    rf"|{_hm(2)}\.{_MIN.format(n=2)}\s*(?P<ap2>{_AMPM})"  # 3.00 pm: a dot needs am/pm
    rf"|{_hm(3)}\s*(?P<ap3>{_AMPM})",  # 3 PM
    re.IGNORECASE,
)


def times_in(text: str) -> list[str]:
    """Every clock time stated in `text`, in order, as 24h `HH:MM`. A bare number ("15") is
    not a time: it needs minutes or am/pm, and a dot separator needs am/pm ("$12.50" is a
    price). '3 PM', '3:00 pm', '3.00 pm', '15:00', '15h00', 'noon', 'midnight'."""
    out: list[str] = []
    for m in _TIME.finditer(text):
        if m["noon"]:
            out.append("12:00")
            continue
        if m["midnight"]:
            out.append("00:00")
            continue
        n = next(i for i in (1, 2, 3) if m[f"h{i}"])
        hour, ampm = int(m[f"h{n}"]), m[f"ap{n}"]
        minute = int(m[f"m{n}"]) if n < 3 else 0
        if minute > 59:
            continue
        if ampm:
            if not 1 <= hour <= 12:
                continue
            pm = ampm.lower().startswith("p")
            hour = hour % 12 + (12 if pm else 0)
        elif hour > 23:
            continue
        out.append(f"{hour:02d}:{minute:02d}")
    return out


def first_time(v: object) -> object:
    """Check-in: the start of a range ('from 3 PM to 11 PM' -> 15:00)."""
    if not isinstance(v, str):
        return v
    found = times_in(v)
    if not found:
        raise ValueError(f"no clock time in {v!r}")
    return found[0]


def last_time(v: object) -> object:
    """Check-out: the deadline ('7 AM to 11 AM', 'by 11 AM' -> 11:00)."""
    if not isinstance(v, str):
        return v
    found = times_in(v)
    if not found:
        raise ValueError(f"no clock time in {v!r}")
    return found[-1]
