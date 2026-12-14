"""Bulk import (spec 11): the local Kaggle hotels CSV -> seed batch YAMLs of name + address.

Kaggle values are identity hints only, never claims. Only `name`, `latitude` and `longitude`
are read; every other column (descriptions, reviews, ratings, ids, neighborhood label) is
ignored and never reaches output or the report. Steps, in order (each drop has a reason):

1. parse -> `KaggleRow` (missing / non-numeric coords: `bad_row`)
2. point in an NTA of an active neighborhood group, by coordinates (`outside_active_neighborhoods`)
3. not a rental listing (name like "6 bedrooms 2 baths", `rental_listing`)
4. not an existing hotel: same normalized name, or within 50 m of its projected point AND
   similar name (`duplicate_of_seed`)
5. not an earlier kept CSV row: same rule (`duplicate_in_csv`)
6. GeoSearch reverse hit within 100 m; its label becomes the seed address
   (`no_reverse_geocode_hit`)
7. split into batches of `batch_size`, CSV order.
"""

from __future__ import annotations

import csv
import re
from collections.abc import Iterable, Sequence
from enum import StrEnum
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from nychotels.domain.geo import haversine_m
from nychotels.domain.ids import slug
from nychotels.domain.models import Geo, NonEmptyStr, SeedHotel
from nychotels.domain.text import normalize_text
from nychotels.settings import NeighborhoodConfig
from nychotels.sources.geocode import reverse_geocode
from nychotels.sources.neighborhoods import neighborhood_for
from nychotels.sources.ports import FetchPort
from nychotels.store.hotel_repo import HotelIdentity

DEDUPE_RADIUS_M = 50.0
# Words that do not tell nearby hotels apart: generic hotel words, parent brands, locality.
# Dense Midtown towers share a point and "Times Square"; their brand names differ.
NEARBY_GENERIC_WORDS = frozenset(
    [
        "a", "an", "and", "at", "by", "of", "the", "hotel", "hotels", "inn", "suites", "new",
        "york", "ny", "nyc", "manhattan", "city", "midtown", "downtown", "times", "square",
        "central", "north", "south", "east", "west", "hilton", "ihg", "marriott", "hyatt",
        "wyndham", "collection",
    ]
)  # fmt: skip
_RENTAL_NAME = re.compile(r"\b\d+\s*(?:bed(?:room)?s?|bath(?:room)?s?)\b", re.IGNORECASE)
DEFAULT_BATCH_SIZE = 26
BATCH_GLOB = "batch-*.yaml"


class DropReason(StrEnum):
    BAD_ROW = "bad_row"
    OUTSIDE_ACTIVE_NEIGHBORHOODS = "outside_active_neighborhoods"
    DUPLICATE_OF_SEED = "duplicate_of_seed"
    DUPLICATE_IN_CSV = "duplicate_in_csv"
    NO_REVERSE_GEOCODE_HIT = "no_reverse_geocode_hit"
    RENTAL_LISTING = "rental_listing"


class KaggleRow(BaseModel):
    """The only fields read from a CSV row."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: NonEmptyStr
    lat: float = Field(ge=-90, le=90, allow_inf_nan=False)
    lng: float = Field(ge=-180, le=180, allow_inf_nan=False)

    @property
    def geo(self) -> Geo:
        return Geo(lat=self.lat, lng=self.lng)


class ConvertReport(BaseModel):
    """Counts and slugs only: no Kaggle prose, no coordinates."""

    total_rows: int
    kept: int
    dropped: dict[DropReason, int]
    batches: dict[str, list[str]]  # batch file name -> kept slugs


def read_rows(path: Path) -> tuple[list[KaggleRow], int]:
    """Parse the CSV; returns (rows, bad_row count). Only name / latitude / longitude are read."""
    rows: list[KaggleRow] = []
    bad = 0
    with path.open(newline="", encoding="utf-8") as fh:
        for raw in csv.DictReader(fh):
            try:
                row = KaggleRow(
                    name=raw.get("name") or "",
                    lat=float(raw.get("latitude") or "nan"),
                    lng=float(raw.get("longitude") or "nan"),
                )
            except (ValueError, ValidationError):  # missing / non-numeric / NaN coords
                bad += 1
                continue
            rows.append(row)
    return rows, bad


def in_active_neighborhood(row: KaggleRow, configs: Sequence[NeighborhoodConfig]) -> bool:
    """By coordinates only (never the CSV's city or neighborhood label)."""
    active = [c for c in configs if c.active]
    match = neighborhood_for(row.lat, row.lng, active)
    return match is not None and match.slug is not None


def is_rental(row: KaggleRow) -> bool:
    """Apartment / home rental listing, not a hotel (bedroom or bath counts in the name)."""
    return _RENTAL_NAME.search(row.name) is not None


def _telling_words(name: str) -> set[str]:
    return set(normalize_text(name).split()) - NEARBY_GENERIC_WORDS


def _similar(a: str, b: str) -> bool:
    """Half or more of the shorter name's telling words are shared."""
    x, y = _telling_words(a), _telling_words(b)
    return bool(x and y) and len(x & y) * 2 >= min(len(x), len(y))


def _same(row: KaggleRow, name: str, geo: Geo | None) -> bool:
    """Same normalized name, or close by AND similar name (towers can share a point)."""
    if normalize_text(row.name) == normalize_text(name):
        return True
    close = geo is not None and haversine_m(row.geo, geo) <= DEDUPE_RADIUS_M
    return close and _similar(row.name, name)


def is_duplicate_of(row: KaggleRow, hotels: Iterable[HotelIdentity]) -> bool:
    """Same normalized name as an existing hotel, or within 50 m of its projected point
    with a similar name (hotels without a projected point match by name only)."""
    return any(_same(row, h.name, h.geo) for h in hotels)


def dedupe_in_csv(rows: Iterable[KaggleRow]) -> tuple[list[KaggleRow], int]:
    """Keep the first of rows with the same normalized name or close and similar; returns
    (kept, dropped count)."""
    kept: list[KaggleRow] = []
    dropped = 0
    for row in rows:
        if any(_same(row, k.name, k.geo) for k in kept):
            dropped += 1
        else:
            kept.append(row)
    return kept, dropped


def split_batches[T](items: Sequence[T], size: int) -> list[list[T]]:
    if size < 1:
        raise ValueError("batch size must be >= 1")
    return [list(items[i : i + size]) for i in range(0, len(items), size)]


async def convert(
    path: Path,
    hotels: Sequence[HotelIdentity],
    configs: Sequence[NeighborhoodConfig],
    fetcher: FetchPort,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> tuple[list[list[SeedHotel]], ConvertReport]:
    """Steps 1-6 above. Writes nothing; `write_batches` does."""
    dropped = dict.fromkeys(DropReason, 0)
    rows, dropped[DropReason.BAD_ROW] = read_rows(path)
    total = len(rows) + dropped[DropReason.BAD_ROW]

    hotel_rows = [r for r in rows if not is_rental(r)]
    dropped[DropReason.RENTAL_LISTING] = len(rows) - len(hotel_rows)
    inside = [r for r in hotel_rows if in_active_neighborhood(r, configs)]
    dropped[DropReason.OUTSIDE_ACTIVE_NEIGHBORHOODS] = len(hotel_rows) - len(inside)
    new = [r for r in inside if not is_duplicate_of(r, hotels)]
    dropped[DropReason.DUPLICATE_OF_SEED] = len(inside) - len(new)
    unique, dropped[DropReason.DUPLICATE_IN_CSV] = dedupe_in_csv(new)

    seeds: list[SeedHotel] = []
    for row in unique:
        hit = await reverse_geocode(fetcher, row.lat, row.lng)
        if hit is None:
            dropped[DropReason.NO_REVERSE_GEOCODE_HIT] += 1
            continue
        seeds.append(SeedHotel(name=row.name, address=hit.label, seed_geo=row.geo))

    batches = split_batches(seeds, batch_size)
    report = ConvertReport(
        total_rows=total,
        kept=len(seeds),
        dropped=dropped,
        batches={batch_name(i): [slug(s.name) for s in b] for i, b in enumerate(batches, 1)},
    )
    return batches, report


def batch_name(n: int) -> str:
    return f"batch-{n:02d}.yaml"


def write_batches(batches: Sequence[Sequence[SeedHotel]], out_dir: Path) -> list[Path]:
    """Replace every batch file in `out_dir` (no stale batch survives a smaller re-run)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    for old in out_dir.glob(BATCH_GLOB):
        old.unlink()
    paths: list[Path] = []
    for i, batch in enumerate(batches, 1):
        path = out_dir / batch_name(i)
        items = [s.model_dump(mode="json", exclude_none=True) for s in batch]
        path.write_text(
            "# Kaggle bulk import (spec 11): identity hints only, NOT verified data. Not committed.\n"
            + yaml.safe_dump(items, sort_keys=False, allow_unicode=True),
            encoding="utf-8",
        )
        paths.append(path)
    return paths
