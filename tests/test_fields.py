"""Comparators (match / near-miss / mismatch per field) and catalogue-vs-policy agreement."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from helpers import q
from pydantic import ValidationError
from sqlalchemy import Connection

from nychotels.domain.fields import FIELDS, UnknownFieldError, get_field
from nychotels.domain.models import BedConfig, EntityType
from nychotels.domain.parsing.rooms import bed_words_found, number_in_quote, sizes_in
from nychotels.domain.parsing.times import times_in
from nychotels.domain.text import quote_in_text, registrable_domain
from nychotels.store.models import Hotel, NearbyPlace, RoomType

H, P, R = EntityType.HOTEL, EntityType.NEARBY_PLACE, EntityType.ROOM_TYPE
TIMES_SQ = {"lat": 40.758000, "lng": -73.985500}


def north(meters: float) -> dict[str, float]:
    return {"lat": TIMES_SQ["lat"] + meters / 111_195.0, "lng": TIMES_SQ["lng"]}


CASES: list[tuple[EntityType, str, Any, Any, bool, str]] = [
    # name: normalized string
    (H, "name", "Hotel Edison", "HOTEL  EDISON.", True, "match"),
    (H, "name", "Hôtel & Spa", "Hotel and Spa", True, "match"),
    (H, "name", "Hotel Edison", "Edison Hotel", True, "near-miss"),
    (H, "name", "Hotel Edison", "Hotel Riu", False, "mismatch"),
    # address_line1: normalized address
    (H, "address_line1", "151 West 54th Street", "151 W 54 St", True, "match"),
    (H, "address_line1", "1335 Avenue of the Americas", "1335 6th Ave", True, "match"),
    (H, "address_line1", "151 W 54th St", "151 W 55th St", False, "near-miss"),
    (H, "address_line1", "151 W 54th St", "151 E 54th St", False, "near-miss"),
    (H, "address_line1", "151 W 54th St", "2 E 55th St", False, "mismatch"),
    # postal_code: equality
    (H, "postal_code", "10036", " 10036 ", True, "match"),
    (H, "postal_code", "10036", "10035", False, "near-miss"),
    (H, "postal_code", "10036", "10019", False, "mismatch"),
    # official_url: same registrable domain
    (
        H,
        "official_url",
        "https://www.marriott.com/hotels/nycxx",
        "https://marriott.com/",
        True,
        "match",
    ),
    (H, "official_url", "https://moxy.marriott.com/a", "http://www.marriott.com/b", True, "match"),
    (H, "official_url", "https://www.marriott.com", "https://www.marriot.com", False, "near-miss"),
    (
        H,
        "official_url",
        "https://marriott.com",
        "https://marriott.com.evil.io",
        False,
        "near-miss",
    ),
    (H, "official_url", "https://hilton.com", "https://hyatt.com", False, "mismatch"),
    # geo: within 150 m
    (H, "geo", TIMES_SQ, north(140), True, "match"),
    (H, "geo", TIMES_SQ, north(160), False, "near-miss"),
    (H, "geo", TIMES_SQ, north(2_000), False, "mismatch"),
    # neighborhood_id: equality
    (H, "neighborhood_id", 3, 3, True, "match"),
    (H, "neighborhood_id", 3, 4, False, "mismatch"),
    # walk_minutes: within 2 min
    (P, "walk_minutes", 5, 7, True, "match"),
    (P, "walk_minutes", 5, 8, False, "near-miss"),
    (P, "walk_minutes", 5, 20, False, "mismatch"),
    # lines: set equality
    (P, "lines", ["N", "Q", "R"], ["r", "q", "N", "N"], True, "match"),
    (P, "lines", ["N", "Q", "R"], ["N", "Q", "R", "W"], False, "near-miss"),
    (P, "lines", ["1"], ["A", "C", "E"], False, "mismatch"),
    # spec 13. brand: canonical names (resolved by evidence/record.py first)
    (H, "brand", "Moxy", "moxy", True, "match"),
    (H, "brand", "Moxy", "Marriott", False, "near-miss"),  # a sub-brand is not its parent
    (H, "brand", "Moxy", "independent", False, "mismatch"),
    # room_count: within max(5, 5%)
    (H, "room_count", 100, 105, True, "match"),
    (H, "room_count", 100, 106, False, "near-miss"),
    (H, "room_count", 20, 25, True, "match"),
    (H, "room_count", 20, 26, False, "near-miss"),
    (H, "room_count", "1,331 rooms", 1331, True, "match"),
    (H, "room_count", 300, 1000, False, "mismatch"),
    # check-in / check-out: equal to the minute
    (H, "check_in_time", "3 PM", "15:00", True, "match"),
    (H, "check_in_time", "15:00", "15:01", False, "near-miss"),
    (H, "check_in_time", "3 PM", "4 PM", False, "mismatch"),
    (H, "check_out_time", "noon", "12:00 pm", True, "match"),
    (H, "check_out_time", "11 AM", "11:00", True, "match"),
    (H, "check_out_time", "11 AM", "11 PM", False, "mismatch"),
    # pets: enum equality
    (H, "pets_allowed", "yes", "Yes", True, "match"),
    (H, "pets_allowed", "no", "service_animals_only", False, "near-miss"),
    (H, "pets_allowed", "yes", "no", False, "mismatch"),
    # spec 17. fees: kind equal and totals within $1; names ignored; none matches only none
    (H, "mandatory_fee", "$35 per night", "$35.99 per night", True, "match"),
    (H, "mandatory_fee", "$35 per night", "$36.01 per night", False, "mismatch"),
    (H, "mandatory_fee", "$35 per night", "$35 per stay", False, "near-miss"),
    (H, "pet_fee", "none", "none", True, "match"),
    (H, "pet_fee", "none", "$35 per stay", False, "mismatch"),
    # spec 14. room name: normalized, ignoring "the" and "room"
    (R, "name", "The Deluxe King Room", "deluxe  king", True, "match"),
    (R, "name", "Deluxe King", "Deluxe Queen", False, "mismatch"),
    # sq_ft: min and max each within 5% (after m² -> sq ft)
    (R, "sq_ft", "300 sq ft", "315 sq ft", True, "match"),
    (R, "sq_ft", "300 sq ft", "316 sq ft", False, "near-miss"),
    (R, "sq_ft", "28 m²", "300 sq ft", True, "match"),  # 28 m² = 301 sq ft
    (R, "sq_ft", "300-350 sq ft", "310-360 sq ft", True, "match"),
    (R, "sq_ft", "300-350 sq ft", "300-370 sq ft", False, "near-miss"),  # ends compared apart
    (R, "sq_ft", "300 sq ft", "450-500 sq ft", False, "mismatch"),
    # bed_config: enum equality
    (R, "bed_config", "1 King", "king bed", True, "match"),
    (R, "bed_config", "2 Queen Beds", "two_queens", True, "match"),
    (R, "bed_config", "two queens", "queen", False, "near-miss"),
    (R, "bed_config", "king", "2 Queen Beds", False, "mismatch"),
    # max_occupancy: equality
    (R, "max_occupancy", 4, "Sleeps 4", True, "match"),
    (R, "max_occupancy", 4, 5, False, "near-miss"),
    (R, "max_occupancy", 2, "sleeps six", False, "mismatch"),
    # last_renovation_year: within one year
    (H, "last_renovation_year", 2019, "reopened in 2020", True, "match"),
    (H, "last_renovation_year", 2019, 2021, False, "near-miss"),
    (H, "last_renovation_year", 2019, 1998, False, "mismatch"),
    # spec 15. cuisine: normalized text equality
    (P, "category_detail", "Pizza", " pizza ", True, "match"),
    (P, "category_detail", "Pizza", "Pizza/Italian", False, "near-miss"),
    (P, "category_detail", "Pizza", "Chinese", False, "mismatch"),
    # inspection grade: letter and date both equal
    (
        P,
        "inspection_grade",
        {"grade": "A", "date": "2026-03-04"},
        {"grade": "A", "date": "2026-03-04"},
        True,
        "match",
    ),
    (
        P,
        "inspection_grade",
        {"grade": "A", "date": "2026-03-04"},
        {"grade": "A", "date": "2026-03-05"},
        False,
        "near-miss",
    ),
    (
        P,
        "inspection_grade",
        {"grade": "A", "date": "2026-03-04"},
        {"grade": "B", "date": "2026-03-04"},
        False,
        "mismatch",
    ),
]


@pytest.mark.parametrize(("entity", "attr", "a", "b", "expected", "kind"), CASES)
def test_comparator(
    entity: EntityType, attr: str, a: Any, b: Any, expected: bool, kind: str
) -> None:
    spec = get_field(entity, attr)
    assert spec.matches(a, b) is expected
    assert spec.matches(b, a) is expected  # symmetric


def test_every_field_has_match_and_mismatch_cases() -> None:
    covered = {(e, a, k) for e, a, *_, k in CASES}
    for e, a in FIELDS:
        assert (e, a, "match") in covered, f"{e}.{a}: no match case"
        assert (e, a, "mismatch") in covered, f"{e}.{a}: no mismatch case"


@pytest.mark.parametrize(
    ("entity", "attr", "bad"),
    [
        (R, "sq_ft", "300"),  # no unit
        (R, "sq_ft", "spacious"),
        (R, "sq_ft", "400-300 sq ft"),  # min > max
        (R, "sq_ft", "20 sq ft"),  # out of range
        (R, "sq_ft", "9,000 sq ft"),
        (R, "sq_ft", "300 sq ft or 400 sq ft"),  # two sizes
        (R, "sq_ft", {"min": 400, "max": 300}),
        (R, "bed_config", "hammock"),
        (R, "bed_config", "two kings"),
        (R, "max_occupancy", 0),
        (R, "max_occupancy", 13),
        (R, "max_occupancy", "sleeps 2 to 4"),
        (H, "last_renovation_year", 1850),
        (H, "last_renovation_year", datetime.now(UTC).year + 1),
        (H, "last_renovation_year", "built in 1920, renovated in 2019"),
    ],
)
def test_invalid_room_values_rejected(entity: EntityType, attr: str, bad: Any) -> None:
    with pytest.raises(ValidationError):
        get_field(entity, attr).parse(bad)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("300 sq ft", [(300, 300)]),
        ("300 sq. ft.", [(300, 300)]),
        ("300 square feet", [(300, 300)]),
        ("300 ft²", [(300, 300)]),
        ("300-350 sq ft", [(300, 350)]),
        ("300\u2013350 sq. ft.", [(300, 350)]),
        ("1,200 sq ft", [(1200, 1200)]),
        ("28 m²", [(301, 301)]),
        ("28 sqm", [(301, 301)]),
        ("28 square meters", [(301, 301)]),
        ("26 to 30 sqm", [(280, 323)]),
        ("26 to 30 m²", [(280, 323)]),
        ("Room 305, sleeps 2", []),  # a number with no unit is not a size
        ("350-300 sq ft", []),  # reversed
        ("29 m² (312 sq ft)", [(312, 312), (312, 312)]),
        ("Deluxe King 300 sq ft; Suite 520 sq ft", [(300, 300), (520, 520)]),
    ],
)
def test_sizes_in(text: str, expected: list[tuple[int, int]]) -> None:
    assert sizes_in(text) == expected


@pytest.mark.parametrize(
    ("text", "bed"),
    [
        ("1 King", "king"),
        ("King bed", "king"),
        ("One King Bed", "king"),
        ("1 Queen", "queen"),
        ("2 Queen Beds", "two_queens"),
        ("Two Queens", "two_queens"),
        ("1 Double Bed", "double"),
        ("Full bed", "double"),
        ("Two Double", "two_doubles"),
        ("1 Twin", "twin"),
        ("2 Twin", "two_twins"),
        ("twin beds", "two_twins"),
        ("bunk beds", "bunk"),
        ("sofa bed", "other"),
        ("1 King Bed and a Sofa Bed", "other"),
        ("other", "other"),
        ("two_doubles", "two_doubles"),
    ],
)
def test_bed_parser(text: str, bed: str) -> None:
    assert get_field(R, "bed_config").to_json(text) == bed


def test_bed_words_and_numbers_in_quotes() -> None:
    assert bed_words_found(BedConfig.KING, "Deluxe King: 1 King Bed")
    assert not bed_words_found(BedConfig.KING, "Deluxe: 2 Queen Beds")
    # the room's own name is not evidence of its beds
    assert not bed_words_found(BedConfig.KING, "Deluxe King: 2 Queen Beds", "Deluxe King")
    assert bed_words_found(BedConfig.KING, "Deluxe King: 1 King Bed", "Deluxe King")
    # a singular bed is not a count of two or a plural
    assert not bed_words_found(BedConfig.QUEEN, "2 Queen Beds")
    assert not bed_words_found(BedConfig.QUEEN, "Two Queens")
    assert not bed_words_found(BedConfig.DOUBLE, "Two Double Beds")
    assert not bed_words_found(BedConfig.DOUBLE, "Double Beds")
    assert bed_words_found(BedConfig.DOUBLE, "1 Double Bed")
    assert bed_words_found(BedConfig.TWO_DOUBLES, "Two Double Beds")
    assert not bed_words_found(BedConfig.TWO_QUEENS, "1 Queen Bed")
    assert not bed_words_found(BedConfig.OTHER, "1 King Bed")  # "bed" alone is not "other"
    assert bed_words_found(BedConfig.OTHER, "murphy bed")
    assert bed_words_found(BedConfig.TWO_QUEENS, "2 Queen Beds")
    assert bed_words_found(BedConfig.OTHER, "a sofa bed in the living area")
    assert number_in_quote(4, "Sleeps four guests")
    assert number_in_quote(4, "maximum occupancy: 4")
    assert not number_in_quote(4, "Sleeps 14")
    assert not number_in_quote(4, "rate 4.5 stars")


def test_room_values_canonicalize() -> None:
    assert get_field(R, "sq_ft").to_json("28 m²") == {"min": 301, "max": 301}
    assert get_field(R, "sq_ft").to_json("300-350 sq. ft.") == {"min": 300, "max": 350}
    assert get_field(R, "max_occupancy").to_json("Sleeps four") == 4
    assert (
        get_field(H, "last_renovation_year").to_json("reopened in 2023 after a renovation") == 2023
    )


@pytest.mark.parametrize(
    ("attr", "bad"),
    [
        ("postal_code", "1003"),
        ("official_url", "ftp://x.com"),
        ("geo", {"lat": 200, "lng": 0}),
        ("name", " "),
        ("room_count", 0),
        ("room_count", 6000),
        ("room_count", "120 rooms and 12 suites"),
        ("check_in_time", "15"),
        ("check_in_time", "garbage"),
        ("check_out_time", "25:00"),
        ("pets_allowed", "maybe"),
    ],
)
def test_invalid_values_rejected(attr: str, bad: Any) -> None:
    with pytest.raises(ValidationError):
        get_field(H, attr).parse(bad)


def test_values_canonicalize() -> None:
    assert get_field(P, "lines").to_json(["q", "N", "N"]) == ["N", "Q"]
    assert get_field(H, "geo").to_json({"lng": -73.9, "lat": 40.7}) == {"lat": 40.7, "lng": -73.9}


@pytest.mark.parametrize(
    ("raw", "check_in", "check_out"),
    [
        ("3 PM", "15:00", "15:00"),
        ("3:00 pm", "15:00", "15:00"),
        ("15:00", "15:00", "15:00"),
        ("noon", "12:00", "12:00"),
        ("midnight", "00:00", "00:00"),
        ("12 AM", "00:00", "00:00"),
        ("12 PM", "12:00", "12:00"),
        ("4:00 p.m.", "16:00", "16:00"),
        ("from 3 PM to 11 PM", "15:00", "23:00"),  # check-in: the start
        ("7 AM to 11 AM", "07:00", "11:00"),  # check-out: the deadline
        ("by 11 AM", "11:00", "11:00"),
    ],
)
def test_time_parser(raw: str, check_in: str, check_out: str) -> None:
    assert get_field(H, "check_in_time").to_json(raw) == check_in
    assert get_field(H, "check_out_time").to_json(raw) == check_out


def test_times_in_ignores_bare_numbers() -> None:
    assert times_in("Room 15 on floor 3, check-in 3 PM") == ["15:00"]
    assert times_in("nothing here") == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Breakfast $12.50, check-in 3 PM", ["15:00"]),  # a price is not a time
        ("only 1.15 miles away", []),  # nor a decimal
        ("call 212.555.0100", []),  # nor a phone number
        ("€11.30 parking", []),
        ("check-out 11.00 am", ["11:00"]),  # a dot with am/pm is a time
        ("check-in 15h00", ["15:00"]),
        ("ratio 3:1", []),
        ("open 24:00", []),
        ("Check-in 3pm; check-out noon", ["15:00", "12:00"]),
    ],
)
def test_times_in_rejects_numbers_that_are_not_times(text: str, expected: list[str]) -> None:
    assert times_in(text) == expected


def test_unknown_field() -> None:
    with pytest.raises(UnknownFieldError):
        get_field(H, "star_rating")


def test_registrable_domain_knows_the_reserved_example_tld() -> None:
    """Eval fixtures live on `*.example` hosts (RFC 2606): they need a registrable domain."""
    assert registrable_domain("https://www.halcyonpier.example/contact") == "halcyonpier.example"
    assert registrable_domain("https://listings.roomfinder.example") == "roomfinder.example"


def test_registrable_domain() -> None:
    assert registrable_domain("https://www.nyc.gov/x") == "nyc.gov"
    assert registrable_domain("geosearch.planninglabs.nyc") == "planninglabs.nyc"
    assert registrable_domain("http://localhost") is None


def test_quote_in_text() -> None:
    page = "Welcome to   Hotel\nEdison, 228 West 47th Street."
    assert quote_in_text("Hotel Edison, 228 West", page)
    assert not quote_in_text("Hotel Edison, 229 West", page)
    assert not quote_in_text("   ", page)


def test_fields_agree_with_field_policies(db: Connection) -> None:
    rows = q(db, "SELECT entity_type, attribute, owner_role FROM evidence.field_policies").all()
    policies = {(EntityType(r.entity_type), r.attribute): r.owner_role for r in rows}
    assert policies == {key: spec.gathered_by for key, spec in FIELDS.items()}


def test_field_columns_exist_on_domain_tables() -> None:
    tables = {
        EntityType.HOTEL: Hotel,
        EntityType.NEARBY_PLACE: NearbyPlace,
        EntityType.ROOM_TYPE: RoomType,
    }
    for spec in FIELDS.values():
        assert set(spec.columns) <= set(tables[spec.entity_type].__table__.columns.keys())
