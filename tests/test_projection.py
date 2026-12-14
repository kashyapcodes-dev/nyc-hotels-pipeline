"""The gate's projection lists and coercions are derived from FIELDS: pin them to the
hand-written lists they replaced (old-vs-new differential), over every FieldSpec."""

from __future__ import annotations

from datetime import date, time
from decimal import Decimal

from nychotels.domain.fields import FIELDS
from nychotels.domain.models import EntityType
from nychotels.store import publication as pub
from nychotels.store.models import Hotel, NearbyPlace, RoomType

OLD_HOTEL = {
    "neighborhood_id", "address_line1", "postal_code", "lat", "lng", "official_url",
    "brand_id", "room_count", "check_in_time", "check_out_time", "pets_allowed",
    "last_renovation_year", "mandatory_fee_kind", "mandatory_fee_amount_usd",
    "mandatory_fee_name", "pet_fee_kind", "pet_fee_amount_usd", "pet_fee_name",
}  # fmt: skip
OLD_PLACE = {"lines", "walk_minutes", "category_detail", "inspection_grade", "inspection_date"}
OLD_ROOM = {"sq_ft_min", "sq_ft_max", "bed_config", "max_occupancy"}
OLD_TIME = {"check_in_time", "check_out_time"}
OLD_FEE = {"mandatory_fee_amount_usd", "pet_fee_amount_usd"}


def test_lists_match_the_hand_written_ones() -> None:
    assert set(pub.PROJECTED_HOTEL_COLUMNS) == OLD_HOTEL
    assert len(pub.PROJECTED_HOTEL_COLUMNS) == len(OLD_HOTEL)
    assert set(pub._PLACE_COLUMNS) == OLD_PLACE
    assert set(pub._ROOM_COLUMNS) == OLD_ROOM


def test_every_spec_column_is_projected_or_identity() -> None:
    lists = {
        EntityType.HOTEL: pub.PROJECTED_HOTEL_COLUMNS,
        EntityType.NEARBY_PLACE: pub._PLACE_COLUMNS,
        EntityType.ROOM_TYPE: pub._ROOM_COLUMNS,
    }
    for spec in FIELDS.values():
        for c in spec.columns:
            assert (c == "name") != (c in lists[spec.entity_type]), (spec.attribute, c)


def old_coerce(columns: dict[str, object]) -> dict[str, object]:
    out = dict(columns)
    for c in OLD_TIME:
        if out.get(c) is not None:
            out[c] = time.fromisoformat(str(out[c]))
    for c in OLD_FEE:
        if out.get(c) is not None:
            out[c] = Decimal(str(out[c]))
    return out


def test_hotel_coercion_matches_old_for_every_column() -> None:
    sample: dict[str, object] = {c: "x" for c in OLD_HOTEL}
    sample |= {"check_in_time": "15:00", "check_out_time": "11:30"}
    sample |= {
        "mandatory_fee_amount_usd": 34.5,
        "pet_fee_amount_usd": 75,
        "lat": 40.7,
        "lng": -74.1,
    }
    sample |= {"brand_id": 3, "room_count": 120}
    assert pub.coerce(Hotel, sample) == old_coerce(sample)
    assert pub.coerce(Hotel, dict.fromkeys(OLD_HOTEL)) == dict.fromkeys(OLD_HOTEL)
    assert isinstance(pub.coerce(Hotel, sample)["lat"], float)  # geo is not money


def test_place_and_room_coercion() -> None:
    assert pub.coerce(NearbyPlace, {"inspection_date": "2025-03-04", "lines": ["A"]}) == {
        "inspection_date": date(2025, 3, 4),
        "lines": ["A"],
    }
    assert pub.coerce(RoomType, {"sq_ft_min": 200, "bed_config": "king"}) == {
        "sq_ft_min": 200,
        "bed_config": "king",
    }
