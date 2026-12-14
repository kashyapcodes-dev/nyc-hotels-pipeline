"""Feed rules of the graph build (spec 16), pure apart from reading GTFS zips: calendar ranges,
the reference date, `feeds.json`, and the guard against NJ Transit / PATH / Newark AirTrain."""

from __future__ import annotations

import csv
import io
import json
import re
import zipfile
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

FEEDS_FILE = "feeds.json"
_FORBIDDEN_NAME = re.compile(r"nj[\s_-]?t(ransit)?(?![a-z])|(?<![a-z])path(?![a-z])|newark", re.I)
_FORBIDDEN_AGENCY = re.compile(
    r"nj[\s_-]?transit|port authority trans-hudson|^path$|airtrain newark|newark airtrain", re.I
)


class NoReferenceDate(ValueError):
    """The feeds' calendar ranges have no common weekday to depart on."""


class ForbiddenFeed(ValueError):
    """A feed from an operator the owner excluded is in the graph directory."""


def _day(raw: str) -> date:
    return datetime.strptime(raw.strip(), "%Y%m%d").date()


def _rows(text: str) -> list[dict[str, str]]:
    return list(csv.DictReader(io.StringIO(text.lstrip("﻿"))))


def calendar_range(files: dict[str, str]) -> tuple[date, date]:
    """Service range of one feed from its `calendar.txt` / `calendar_dates.txt` text (additions,
    exception_type 1, only). Raises `ValueError` when the feed defines no service."""
    days: list[date] = []
    for row in _rows(files.get("calendar.txt", "")):
        days += [_day(row["start_date"]), _day(row["end_date"])]
    for row in _rows(files.get("calendar_dates.txt", "")):
        if row.get("exception_type", "1").strip() == "1":
            days.append(_day(row["date"]))
    if not days:
        raise ValueError("feed has no calendar or calendar_dates entries")
    return min(days), max(days)


def read_gtfs(path: Path) -> dict[str, str]:
    """Text of the GTFS tables of a zip or a directory, by file name."""
    if path.is_dir():
        return {p.name: p.read_text(encoding="utf-8") for p in path.glob("*.txt")}
    with zipfile.ZipFile(path) as z:
        return {n: z.read(n).decode("utf-8") for n in z.namelist() if n.endswith(".txt")}


def feed_version(files: dict[str, str]) -> str | None:
    rows = _rows(files.get("feed_info.txt", ""))
    return rows[0].get("feed_version") if rows else None


def reference_date(today: date, ranges: dict[str, tuple[date, date]]) -> date:
    """Next Mon-Thu on or after `today` inside every feed's range."""
    if not ranges:
        raise NoReferenceDate("no transit feeds")
    start = max(r[0] for r in ranges.values())
    end = min(r[1] for r in ranges.values())
    shown = ", ".join(f"{n} {a}..{b}" for n, (a, b) in sorted(ranges.items()))
    if start > end:
        raise NoReferenceDate(f"calendar ranges do not intersect: {shown}")
    day = max(today, start)
    while day <= end:
        if day.weekday() <= 3:
            return day
        day += timedelta(days=1)
    raise NoReferenceDate(f"no Mon-Thu on or after {today} inside {start}..{end}: {shown}")


def departure_at(day: date, hhmm: str, tz: str) -> datetime:
    """Local departure instant (timezone-aware)."""
    hour, minute = (int(x) for x in hhmm.split(":"))
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=ZoneInfo(tz))


def check_no_forbidden(names: list[str], agencies: dict[str, list[str]] | None = None) -> None:
    """Refuse a graph holding a feed from NJ Transit, PATH or Newark AirTrain, by file name or
    by agency name inside the feed. `names` are feed file names or feed names."""
    for n in names:
        if _FORBIDDEN_NAME.search(n):
            raise ForbiddenFeed(f"forbidden feed {n!r}: no NJ Transit, PATH or Newark AirTrain")
    for feed, agency_names in (agencies or {}).items():
        for a in agency_names:
            if _FORBIDDEN_AGENCY.search(a.strip()):
                raise ForbiddenFeed(f"forbidden agency {a!r} in feed {feed!r}")


def agency_names(files: dict[str, str]) -> list[str]:
    return [r.get("agency_name", "") for r in _rows(files.get("agency.txt", ""))]


def load_feed_versions(directory: Path) -> dict[str, Any]:
    """`var/routing/feeds.json` content; `FileNotFoundError` when the build has not run."""
    data: dict[str, Any] = json.loads((directory / FEEDS_FILE).read_text(encoding="utf-8"))
    return data
