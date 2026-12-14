"""Every stored claim value must survive the text a verifier or reviewer is shown for it:
`spec.to_json(_claim_text(row)) == spec.to_json(stored)` for every field in `FIELDS`.

A new field with no sample here fails `test_every_field_has_a_sample`, so the next field cannot
skip the check (the fee bug: a stored object shown as a Python repr that its parser rejected)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from pydantic import JsonValue

from nychotels.domain.fields import FIELDS
from nychotels.domain.models import EntityType
from nychotels.pipeline.roles import _claim_text  # pyright: ignore[reportPrivateUsage]
from nychotels.store.evidence_repo import ClaimRow

H, P, R = EntityType.HOTEL, EntityType.NEARBY_PLACE, EntityType.ROOM_TYPE
FEE_NIGHT: JsonValue = {
    "kind": "per_night",
    "amount_usd": "35.00",
    "name": 'resort & "amenity" fee',
}

SAMPLES: dict[tuple[EntityType, str], list[JsonValue]] = {
    (H, "name"): ["Hotel Edison", 'L\'Hôtel "Chic" {No. 1} [NYC]', "x" * 200],
    (H, "address_line1"): ["228 West 47th Street", "1 Broadway, Apt. #5"],
    (H, "postal_code"): ["10036"],
    (H, "official_url"): ["https://www.example.com/", "https://example.com/a?b=1&c=[2]"],
    (H, "geo"): [{"lat": 40.759, "lng": -73.986}],
    (H, "neighborhood_id"): [4],
    (P, "walk_minutes"): [2, 17],
    (P, "lines"): [["A", "C"], ["2", "3", "4", "5", "A", "C", "J", "Z"]],
    (H, "brand"): ["Autograph Collection"],
    (H, "room_count"): [612],
    (H, "check_in_time"): ["16:00"],
    (H, "check_out_time"): ["12:00"],
    (H, "pets_allowed"): ["yes", "no"],
    (H, "mandatory_fee"): [
        FEE_NIGHT,
        {"kind": "per_stay", "amount_usd": "999.99"},
        {"kind": "none"},
    ],
    (H, "pet_fee"): [{"kind": "per_stay", "amount_usd": "75.00"}, {"kind": "none"}],
    (R, "name"): ["Deluxe King"],
    (R, "sq_ft"): [{"min": 300, "max": 350}, {"min": 250, "max": 250}],
    (R, "bed_config"): ["other"],
    (R, "max_occupancy"): [4],
    (H, "last_renovation_year"): [2019],
    (P, "category_detail"): ["American"],
    (P, "inspection_grade"): [{"grade": "A", "date": "2026-04-17"}],
}


def _row(entity: EntityType, attribute: str, value: JsonValue) -> ClaimRow:
    return ClaimRow(
        id=uuid.uuid4(),
        hotel_id=uuid.uuid4(),
        entity_type=entity,
        entity_id=uuid.uuid4(),
        attribute=attribute,
        value=value,
        snapshot_id=1,
        domain="example.com",
        author_role=None,
        evidence_excerpt="x",
        created_at=datetime(2026, 12, 1, tzinfo=UTC),
    )


def test_every_field_has_a_sample() -> None:
    assert set(FIELDS) == set(SAMPLES)


CASES = [(k, v) for k, vals in SAMPLES.items() for v in vals]


@pytest.mark.parametrize(
    ("key", "stored"), CASES, ids=[f"{k[1]}-{i}" for i, (k, _) in enumerate(CASES)]
)
def test_shown_text_parses_back_to_the_stored_value(
    key: tuple[EntityType, str], stored: JsonValue
) -> None:
    spec = FIELDS[key]
    canonical = spec.to_json(stored)  # samples are valid values
    text = _claim_text(_row(key[0], key[1], canonical))
    assert spec.to_json(text) == canonical


@pytest.mark.parametrize("key", [k for k, s in FIELDS.items() if s._structured])  # pyright: ignore[reportPrivateUsage]
def test_structured_fields_accept_their_json_text(key: tuple[EntityType, str]) -> None:
    """What a reviewer copies from the review form (the stored JSON) can be pasted back."""
    import json

    spec = FIELDS[key]
    for stored in SAMPLES[key]:
        assert spec.to_json(json.dumps(spec.to_json(stored))) == spec.to_json(stored)
