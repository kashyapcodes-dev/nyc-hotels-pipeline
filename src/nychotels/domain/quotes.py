"""Quote checks: does a supporting quote contain the short form of a claim's value?

Pure rules used by `evidence/quote_validator.py` (the claim write path and the verifier's
evidence check). Each `FieldSpec` carries one `quote_check` (and, where a reviewer's own
`value: ...` line cannot satisfy it, a `human_quote_check`), so a field without one fails at
import, not at runtime. A check is `(parsed value, quote, QuoteContext) -> bool`.

Key tokens: each value has a short form that a supporting quote must contain: the
normalized name or street line, the ZIP, the URL's registrable domain, both coordinates;
the brand row's name or an alias, the room count, the clock time, and wording that states the
claimed pet policy (pets without a negation for `yes`, negated pets for `no`, restricted service
animals for `service_animals_only`). A room's name (without "the" and "room"), the size as the
page wrote it (the quote's own sizes are parsed and converted the way the value was), the bed
words, the occupancy number (digit or word) and the renovation year. A local place's
`walk_minutes` quote must name the place and state a NYC coordinate pair (so a record about
another business, or a street address, is not enough); a restaurant's `category_detail` is a CSV
cell of the quote equal to the cuisine, and its `inspection_grade` a cell equal to the grade
letter plus a cell starting with the inspection date. A fee quote holds one line per component
whose dollar amounts sum to the total, names the period, and a `none` fee needs a sentence that
itself says no such fee exists (`domain/fees.py`). Station facts cite the dataset record of the
nearest member stop, so `walk_minutes` needs the station's name and `lines` the name plus at
least one claimed line (a merged complex spans several records; one quote cannot hold them
all). `neighborhood_id` is derived by code (point in polygon) and no source states it, so it
has no key token. A human claim's quote is the reviewer's own `value: ...` line, which names no
station, so for one the station facts need only the value itself.
"""

from __future__ import annotations

import csv
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from nychotels.domain.brands import brand_key
from nychotels.domain.fees import fee_quote_ok
from nychotels.domain.models import PlaceKind
from nychotels.domain.parsing.rooms import (
    bed_words_found,
    normalize_room_name,
    number_in_quote,
    sizes_in,
)
from nychotels.domain.parsing.times import times_in
from nychotels.domain.places import DOHMH_FIELDS, place_named
from nychotels.domain.text import (
    normalize_address,
    normalize_text,
    registrable_domain,
)


@dataclass(frozen=True)
class QuoteContext:
    """What a check may need besides the value and the quote."""

    place_name: str | None = None  # the nearby place's or room type's own name
    place_kind: PlaceKind | None = None  # kind of a nearby place (None: unknown or not a place)
    labels: list[str] | None = None  # a resolved brand row's name and aliases


type QuoteCheck = Callable[[Any, str, QuoteContext], bool]


def contains_tokens(needle: str, haystack: str) -> bool:
    """`needle` appears in `haystack` on word boundaries (both already normalized)."""
    return bool(needle) and f" {needle} " in f" {haystack} "


def number_in(x: float, quote: str) -> bool:
    return any(float(tok) == x for tok in re.findall(r"-?\d+\.\d+", quote))


def station_named(place_name: str | None, quote: str) -> bool:
    """A merged complex is named 'A / B'; the quote is the record of one member stop."""
    if place_name is None:
        return False
    q = normalize_text(quote)
    return any(contains_tokens(normalize_text(part), q) for part in place_name.split(" / "))


_COORD = re.compile(r"(?<![\d.])-?\d{1,3}\.\d{3,}")
_NYC_LAT, _NYC_LNG = (40.4, 41.0), (-74.3, -73.6)


def has_nyc_point(quote: str) -> bool:
    """The quote states a latitude and a longitude inside greater New York (a record's point;
    spec 15 places). Other decimals (prices, ids) are not enough."""
    nums = [float(m) for m in _COORD.findall(quote)]
    return any(_NYC_LAT[0] <= n <= _NYC_LAT[1] for n in nums) and any(
        _NYC_LNG[0] <= n <= _NYC_LNG[1] for n in nums
    )


def local_place_walk(place_name: str | None, quote: str) -> bool:
    """`walk_minutes` of a restaurant, attraction, ...: the quote names the place and states
    its point. The minutes are computed from that point by code, so no number is checked."""
    return place_name is not None and place_named(place_name, quote) and has_nyc_point(quote)


def _cells(quote: str) -> list[str]:
    """The cells of a one-line CSV quote."""
    default: list[str] = []
    return next(csv.reader([quote]), default)


def _cell(quote: str, column: str) -> str | None:
    """The cell of a DOHMH CSV line under this column (the line has no header)."""
    cells = _cells(quote)
    if len(cells) != len(DOHMH_FIELDS):
        return None
    return cells[DOHMH_FIELDS.index(column)].strip()


def cuisine_cell(value: str, quote: str) -> bool:
    """The line's cuisine cell equals the cuisine (a word of the name or another cell is not)."""
    cell = _cell(quote, "cuisine_description")
    return cell is not None and normalize_text(cell) == normalize_text(value)


def inspection_cells(value: Any, quote: str) -> bool:
    """The grade cell is the grade letter and the grade date (or the inspection date it falls
    back to) cell starts with the date, ISO as DOHMH writes it."""
    day = value.date.isoformat()
    dates = (_cell(quote, "grade_date"), _cell(quote, "inspection_date"))
    return _cell(quote, "grade") == value.grade and any(d and d.startswith(day) for d in dates)


_PET_WORDS = frozenset({"pet", "pets", "dog", "dogs", "cat", "cats", "animal", "animals"})
_SERVICE_ANIMAL = re.compile(r"\b(?:service|assistance|guide) (?:animal|animals|dog|dogs)\b")
_NEGATION = frozenset(
    {"no", "not", "dont", "doesnt", "cannot", "cant", "never", "prohibited", "forbidden"}
)
_RESTRICTION = _NEGATION | {"only", "except", "exception"}


def pets_stated(value: str, quote: str) -> bool:
    """The quote states this pet policy, not just mentions pets (normalized words):
    `yes` = pets named, no negation; `no` = pets named and negated, no service-animal
    exception; `service_animals_only` = service animals named with a restriction."""
    q = normalize_text(quote)
    words = set(q.split())
    service = _SERVICE_ANIMAL.search(q) is not None
    pets = bool(_PET_WORDS & set(_SERVICE_ANIMAL.sub(" ", q).split()))
    negated = bool(_NEGATION & words)
    match value:
        case "yes":
            return pets and not negated
        case "no":
            return pets and negated and not service
        case "service_animals_only":
            return service and bool(_RESTRICTION & words)
        case _:
            return False


def room_number_in(n: int, quote: str) -> bool:
    plain = re.sub(r"(?<=\d),(?=\d{3}\b)", "", quote)
    return re.search(rf"(?<!\d){n}(?!\d)", plain) is not None


def _digits_in(v: object, q: str) -> bool:
    return re.search(rf"(?<!\d){v}(?!\d)", q) is not None


# --------------------------------------------------------------------------- #
# Per-field checks (referenced by FieldSpec.quote_check / human_quote_check)
# --------------------------------------------------------------------------- #
def name_quote(v: Any, q: str, _: QuoteContext) -> bool:
    return contains_tokens(normalize_text(v), normalize_text(q))


def room_name_quote(v: Any, q: str, _: QuoteContext) -> bool:
    """A room's name is matched without the filler words its comparator ignores."""
    return contains_tokens(normalize_room_name(v), normalize_room_name(q))


def address_quote(v: Any, q: str, _: QuoteContext) -> bool:
    return contains_tokens(normalize_address(v), normalize_address(q))


def postal_code_quote(v: Any, q: str, _: QuoteContext) -> bool:
    return _digits_in(v, q)


def official_url_quote(v: Any, q: str, _: QuoteContext) -> bool:
    return (registrable_domain(v) or "\0") in q.lower()


def geo_quote(v: Any, q: str, _: QuoteContext) -> bool:
    return number_in(v.lat, q) and number_in(v.lng, q)


def derived_quote(v: Any, q: str, _: QuoteContext) -> bool:
    """Derived by code (or stated by the reviewer as the evidence): no key token."""
    return True


def _local_kind(ctx: QuoteContext) -> bool:
    return ctx.place_kind not in (None, PlaceKind.SUBWAY_STATION)


def walk_quote(v: Any, q: str, ctx: QuoteContext) -> bool:
    """A subway station (or an unknown kind) is judged by the station's record, any other
    kind of place by `local_place_walk`."""
    if _local_kind(ctx):
        return local_place_walk(ctx.place_name, q)
    return station_named(ctx.place_name, q)


def walk_quote_human(v: Any, q: str, ctx: QuoteContext) -> bool:
    """A reviewer's line names no station: the value alone (a local place is still judged
    by its record)."""
    if _local_kind(ctx):
        return local_place_walk(ctx.place_name, q)
    return _digits_in(v, q)


def lines_quote(v: Any, q: str, ctx: QuoteContext) -> bool:
    return station_named(ctx.place_name, q) and any(re.search(rf"\b{line}\b", q) for line in v)


def lines_quote_human(v: Any, q: str, _: QuoteContext) -> bool:
    return any(re.search(rf"\b{line}\b", q) for line in v)


def brand_quote(v: Any, q: str, ctx: QuoteContext) -> bool:
    """A brand quote must name the brand row: its name or one of its aliases (`labels`)."""
    nq = normalize_text(q)
    return any(contains_tokens(brand_key(label), nq) for label in ctx.labels or [v])


def room_count_quote(v: Any, q: str, _: QuoteContext) -> bool:
    return room_number_in(v, q)


def time_quote(v: Any, q: str, _: QuoteContext) -> bool:
    return v in times_in(q)


def pets_quote(v: Any, q: str, _: QuoteContext) -> bool:
    return pets_stated(str(v), q)


def pets_quote_human(v: Any, q: str, _: QuoteContext) -> bool:
    return contains_tokens(normalize_text(v), normalize_text(q))


def sq_ft_quote(v: Any, q: str, _: QuoteContext) -> bool:
    return (v.min, v.max) in sizes_in(q)


def bed_quote(v: Any, q: str, ctx: QuoteContext) -> bool:
    return bed_words_found(v, q, ctx.place_name)


def occupancy_quote(v: Any, q: str, _: QuoteContext) -> bool:
    return number_in_quote(v, q)


def year_quote(v: Any, q: str, _: QuoteContext) -> bool:
    return _digits_in(v, q)


def category_quote(v: Any, q: str, _: QuoteContext) -> bool:
    return cuisine_cell(v, q)


def inspection_quote(v: Any, q: str, _: QuoteContext) -> bool:
    return inspection_cells(v, q)


def mandatory_fee_quote(v: Any, q: str, _: QuoteContext) -> bool:
    return fee_quote_ok("mandatory_fee", v, q)


def pet_fee_quote(v: Any, q: str, _: QuoteContext) -> bool:
    return fee_quote_ok("pet_fee", v, q)
