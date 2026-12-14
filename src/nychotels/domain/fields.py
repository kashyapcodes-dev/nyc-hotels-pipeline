"""Field catalogue: one FieldSpec per row of architecture §5.

A FieldSpec says how to parse a claim value (`value_model`) and how code decides
whether two values agree (`comparator`), plus which role gathers it (`gathered_by`)
and which domain columns the gate projects it to (`columns`). Verdicts come from these comparators,
never from a model. Policy numbers (min_sources, threshold, TTL) live in
`evidence.field_policies`; a test keeps the two in step.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from datetime import date as DateValue
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    JsonValue,
    StringConstraints,
    TypeAdapter,
    model_validator,
)

from nychotels.domain import quotes as q
from nychotels.domain.fees import FeeValue, fee_close
from nychotels.domain.geo import haversine_m
from nychotels.domain.models import (
    AgentRole,
    BedConfig,
    EntityType,
    Geo,
    NonEmptyStr,
    PetsPolicy,
)
from nychotels.domain.parsing.rooms import (
    check_not_future,
    normalize_room_name,
    parse_bed,
    parse_occupancy,
    parse_room_number,
    parse_size_range,
    parse_year,
)
from nychotels.domain.parsing.times import first_time, last_time
from nychotels.domain.text import (
    normalize_address,
    normalize_name,
    normalize_text,
    registrable_domain,
)

# --------------------------------------------------------------------------- #
# Comparators (pure; take parsed values)
# --------------------------------------------------------------------------- #


def same_hotel_name(a: str, b: str) -> bool:
    return normalize_name(a) == normalize_name(b)


def same_normalized_address(a: str, b: str) -> bool:
    return normalize_address(a) == normalize_address(b)


def equal(a: object, b: object) -> bool:
    return a == b


def same_registrable_domain(a: str, b: str) -> bool:
    da, db = registrable_domain(a), registrable_domain(b)
    return da is not None and da == db


def within_150_m(a: Geo, b: Geo) -> bool:
    return haversine_m(a, b) <= 150.0


def within_2_minutes(a: int, b: int) -> bool:
    return abs(a - b) <= 2


def same_set(a: Sequence[str], b: Sequence[str]) -> bool:
    return set(a) == set(b)


def same_brand(a: str, b: str) -> bool:
    """Brand values are canonical `core.brands` names (`evidence/record.py` resolves what a
    page says first), so two sources agree when both resolved to the same row. A sub-brand
    and its parent are different rows and never match."""
    return normalize_text(a) == normalize_text(b)


def room_count_close(a: int, b: int) -> bool:
    """Room counts agree within max(5, 5% of the larger)."""
    return abs(a - b) <= max(5.0, 0.05 * max(a, b))


def same_room_name(a: str, b: str) -> bool:
    return normalize_room_name(a) == normalize_room_name(b)


def sq_ft_close(a: SqFtRange, b: SqFtRange) -> bool:
    """Sizes agree when min and max each differ by at most 5% of the larger of the two."""
    return all(abs(x - y) <= 0.05 * max(x, y) for x, y in ((a.min, b.min), (a.max, b.max)))


def renovation_year_close(a: int, b: int) -> bool:
    return abs(a - b) <= 1


def same_cuisine(a: str, b: str) -> bool:
    return normalize_text(a) == normalize_text(b)


def same_inspection(a: Inspection, b: Inspection) -> bool:
    """Grade letter and date both equal."""
    return a.grade == b.grade and a.date == b.date


def _pets(v: object) -> object:
    """Accept the enum value in any case or spacing ('Service animals only')."""
    return "_".join(normalize_text(v).split()) if isinstance(v, str) else v


class SqFtRange(BaseModel):
    """Value of `sq_ft`: a room's size in sq ft (`min == max` for a single number)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    min: int = Field(ge=50, le=5000)
    max: int = Field(ge=50, le=5000)

    @model_validator(mode="after")
    def _ordered(self) -> SqFtRange:
        if self.min > self.max:
            raise ValueError(f"size range is reversed: {self.min} > {self.max}")
        return self


def size_text(value: SqFtRange) -> str:
    """The size as text a `sq_ft` value parses back from ('300-350 sq ft', '301 sq ft')."""
    span = f"{value.min}" if value.min == value.max else f"{value.min}-{value.max}"
    return f"{span} sq ft"


# --------------------------------------------------------------------------- #
# Value models
# --------------------------------------------------------------------------- #


def _http_url(v: str) -> str:
    parts = urlsplit(v)
    if parts.scheme not in ("http", "https") or registrable_domain(v) is None:
        raise ValueError(f"not an http(s) URL with a registrable domain: {v!r}")
    return v


def _sorted_unique(v: list[str]) -> list[str]:
    return sorted(set(v))


PostalCode = Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^\d{5}$")]
OfficialUrl = Annotated[str, StringConstraints(strip_whitespace=True), AfterValidator(_http_url)]
NeighborhoodId = Annotated[int, Field(gt=0)]
WalkMinutes = Annotated[int, Field(ge=0, le=120)]
SubwayLine = Annotated[
    str, StringConstraints(strip_whitespace=True, to_upper=True, pattern=r"^[A-Za-z0-9]{1,3}$")
]
SubwayLines = Annotated[list[SubwayLine], Field(min_length=1), AfterValidator(_sorted_unique)]
ClockTime = Annotated[str, StringConstraints(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")]
CheckInTime = Annotated[ClockTime, BeforeValidator(first_time)]
CheckOutTime = Annotated[ClockTime, BeforeValidator(last_time)]
RoomCount = Annotated[int, BeforeValidator(parse_room_number), Field(ge=1, le=5000)]
Pets = Annotated[PetsPolicy, BeforeValidator(_pets)]
BrandName = NonEmptyStr  # a canonical core.brands name (resolved by evidence/record.py)
SqFt = Annotated[SqFtRange, BeforeValidator(parse_size_range)]
Bed = Annotated[BedConfig, BeforeValidator(parse_bed)]
Occupancy = Annotated[int, BeforeValidator(parse_occupancy), Field(ge=1, le=12)]
RenovationYear = Annotated[
    int, BeforeValidator(parse_year), Field(ge=1900), AfterValidator(check_not_future)
]


class Inspection(BaseModel):
    """Value of `inspection_grade` (spec 15): a DOHMH restaurant's latest letter grade and
    the date it was issued. Projects to `inspection_grade` and `inspection_date`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    grade: Literal["A", "B", "C"]
    date: DateValue  # JSON: "YYYY-MM-DD"

    @model_validator(mode="after")
    def _not_future(self) -> Inspection:
        if self.date > datetime.now(UTC).date():
            raise ValueError(f"inspection date {self.date} is in the future")
        return self


# --------------------------------------------------------------------------- #
# FieldSpec + catalogue
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class FieldSpec:
    entity_type: EntityType
    attribute: str
    value_model: Any  # any type pydantic's TypeAdapter accepts
    comparator: Callable[[Any, Any], bool]
    gathered_by: AgentRole
    columns: tuple[str, ...]  # on core.hotels / core.nearby_places / core.room_types
    # roles besides `gathered_by` that may author a claim (one policy per field: spec 15 lets
    # the `places` role claim `walk_minutes` of the places it finds, the `system` role the station's)
    co_authors: frozenset[AgentRole] = frozenset()
    # what a supporting quote must contain (domain/quotes.py); required: a field without one
    # fails at import. `human_quote_check` replaces it for a reviewer's own `value: ...` line.
    quote_check: q.QuoteCheck | None = field(default=None, kw_only=True)
    human_quote_check: q.QuoteCheck | None = field(default=None, kw_only=True)
    _adapter: TypeAdapter[Any] = field(init=False, repr=False, compare=False)
    _structured: bool = field(init=False, repr=False, compare=False)  # value is an object/array

    def __post_init__(self) -> None:
        if self.quote_check is None:
            raise ValueError(f"{self.entity_type}.{self.attribute} has no quote_check")
        adapter = TypeAdapter(self.value_model)
        object.__setattr__(self, "_adapter", adapter)
        object.__setattr__(self, "_structured", adapter.json_schema().get("type") in _STRUCTURED)

    @property
    def correctable(self) -> bool:
        """A reviewer's correction replaces what the explorer found (not system or optional facts)."""
        return self.gathered_by is AgentRole.EXPLORER

    def parse(self, raw: object) -> Any:
        """Validate a raw value; raises pydantic.ValidationError. An object or array field also
        accepts its JSON text (what a verifier or reviewer is shown for a stored value)."""
        if self._structured and isinstance(raw, str) and raw.lstrip()[:1] in ("{", "["):
            with contextlib.suppress(
                json.JSONDecodeError
            ):  # else the field's own validator reports it
                raw = json.loads(raw)
        return self._adapter.validate_python(raw)

    def to_json(self, raw: object) -> JsonValue:
        """Parse, then dump to canonical JSON-native form (what claims.value stores)."""
        return self._adapter.dump_python(self.parse(raw), mode="json")

    def check_quote(self, value: Any, quote: str, ctx: q.QuoteContext, *, human: bool) -> bool:
        """True when `quote` contains the short form of the parsed `value`."""
        check = (self.human_quote_check if human else None) or self.quote_check
        assert check is not None  # enforced in __post_init__
        return check(value, quote, ctx)

    def matches(self, a: object, b: object) -> bool:
        """True when two raw values agree under this field's comparator."""
        return self.comparator(self.parse(a), self.parse(b))


_STRUCTURED = frozenset({"object", "array"})
_H, _P, _R = EntityType.HOTEL, EntityType.NEARBY_PLACE, EntityType.ROOM_TYPE
_EXPLORER, _SYSTEM, _DETAILS = AgentRole.EXPLORER, AgentRole.SYSTEM, AgentRole.DETAILS
_ROOM, _PLACES = AgentRole.ROOM, AgentRole.PLACES

FIELDS: dict[tuple[EntityType, str], FieldSpec] = {
    (s.entity_type, s.attribute): s
    for s in (
        FieldSpec(
            _H, "name", NonEmptyStr, same_hotel_name, _EXPLORER, ("name",), quote_check=q.name_quote
        ),
        FieldSpec(
            _H,
            "address_line1",
            NonEmptyStr,
            same_normalized_address,
            _EXPLORER,
            ("address_line1",),
            quote_check=q.address_quote,
        ),
        FieldSpec(
            _H,
            "postal_code",
            PostalCode,
            equal,
            _EXPLORER,
            ("postal_code",),
            quote_check=q.postal_code_quote,
        ),
        FieldSpec(
            _H,
            "official_url",
            OfficialUrl,
            same_registrable_domain,
            _EXPLORER,
            ("official_url",),
            quote_check=q.official_url_quote,
        ),
        FieldSpec(_H, "geo", Geo, within_150_m, _SYSTEM, ("lat", "lng"), quote_check=q.geo_quote),
        FieldSpec(
            _H,
            "neighborhood_id",
            NeighborhoodId,
            equal,
            _SYSTEM,
            ("neighborhood_id",),
            quote_check=q.derived_quote,
        ),
        FieldSpec(
            _P,
            "walk_minutes",
            WalkMinutes,
            within_2_minutes,
            _SYSTEM,
            ("walk_minutes",),
            co_authors=frozenset({_PLACES}),
            quote_check=q.walk_quote,
            human_quote_check=q.walk_quote_human,
        ),
        FieldSpec(
            _P,
            "lines",
            SubwayLines,
            same_set,
            _SYSTEM,
            ("lines",),
            quote_check=q.lines_quote,
            human_quote_check=q.lines_quote_human,
        ),
        # optional hotel facts (spec 13); `brand` projects to the brand row's id
        FieldSpec(
            _H, "brand", BrandName, same_brand, _DETAILS, ("brand_id",), quote_check=q.brand_quote
        ),
        FieldSpec(
            _H,
            "room_count",
            RoomCount,
            room_count_close,
            _DETAILS,
            ("room_count",),
            quote_check=q.room_count_quote,
        ),
        FieldSpec(
            _H,
            "check_in_time",
            CheckInTime,
            equal,
            _DETAILS,
            ("check_in_time",),
            quote_check=q.time_quote,
        ),
        FieldSpec(
            _H,
            "check_out_time",
            CheckOutTime,
            equal,
            _DETAILS,
            ("check_out_time",),
            quote_check=q.time_quote,
        ),
        FieldSpec(
            _H,
            "pets_allowed",
            Pets,
            equal,
            _DETAILS,
            ("pets_allowed",),
            quote_check=q.pets_quote,
            human_quote_check=q.pets_quote_human,
        ),
        # fees (spec 17): three columns each, keyed `kind`, `amount_usd`, `name` in the value;
        # a reviewer's own `value: ...` line states no fee wording; the reviewer is the evidence
        FieldSpec(
            _H,
            "mandatory_fee",
            FeeValue,
            fee_close,
            _DETAILS,
            ("mandatory_fee_kind", "mandatory_fee_amount_usd", "mandatory_fee_name"),
            quote_check=q.mandatory_fee_quote,
            human_quote_check=q.derived_quote,
        ),
        FieldSpec(
            _H,
            "pet_fee",
            FeeValue,
            fee_close,
            _DETAILS,
            ("pet_fee_kind", "pet_fee_amount_usd", "pet_fee_name"),
            quote_check=q.pet_fee_quote,
            human_quote_check=q.derived_quote,
        ),
        # rooms (spec 14); `sq_ft` projects to two columns, keyed `min` / `max` in its value
        FieldSpec(
            _R, "name", NonEmptyStr, same_room_name, _ROOM, ("name",), quote_check=q.room_name_quote
        ),
        FieldSpec(
            _R,
            "sq_ft",
            SqFt,
            sq_ft_close,
            _ROOM,
            ("sq_ft_min", "sq_ft_max"),
            quote_check=q.sq_ft_quote,
        ),
        FieldSpec(_R, "bed_config", Bed, equal, _ROOM, ("bed_config",), quote_check=q.bed_quote),
        FieldSpec(
            _R,
            "max_occupancy",
            Occupancy,
            equal,
            _ROOM,
            ("max_occupancy",),
            quote_check=q.occupancy_quote,
        ),
        FieldSpec(
            _H,
            "last_renovation_year",
            RenovationYear,
            renovation_year_close,
            _ROOM,
            ("last_renovation_year",),
            quote_check=q.year_quote,
        ),
        # local places (spec 15); both are the issuing agency's own record (authority of record)
        FieldSpec(
            _P,
            "category_detail",
            NonEmptyStr,
            same_cuisine,
            _PLACES,
            ("category_detail",),
            quote_check=q.category_quote,
        ),
        FieldSpec(
            _P,
            "inspection_grade",
            Inspection,
            same_inspection,
            _PLACES,
            ("inspection_grade", "inspection_date"),
            quote_check=q.inspection_quote,
        ),
    )
}


class UnknownFieldError(KeyError):
    """Raised for an (entity_type, attribute) not in the catalogue."""


def get_field(entity_type: EntityType, attribute: str) -> FieldSpec:
    try:
        return FIELDS[(entity_type, attribute)]
    except KeyError:
        raise UnknownFieldError(f"{entity_type}.{attribute}") from None


def fields_gathered_by(role: AgentRole) -> list[FieldSpec]:
    """The catalogue's fields whose `gathered_by` is `role`, in catalogue order."""
    return [f for f in FIELDS.values() if f.gathered_by is role]
