"""`_claim_text`: the value the verifier is shown must parse back through the field's model."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from pydantic import JsonValue

from nychotels.domain.fields import get_field
from nychotels.domain.models import EntityType
from nychotels.pipeline.roles import _claim_text  # pyright: ignore[reportPrivateUsage]
from nychotels.store.evidence_repo import ClaimRow


def _row(attribute: str, value: JsonValue) -> ClaimRow:
    return ClaimRow(
        id=uuid.uuid4(),
        hotel_id=uuid.uuid4(),
        entity_type=EntityType.HOTEL,
        entity_id=uuid.uuid4(),
        attribute=attribute,
        value=value,
        snapshot_id=1,
        domain="example.com",
        author_role=None,
        evidence_excerpt="x",
        created_at=datetime(2026, 12, 1, tzinfo=UTC),
    )


@pytest.mark.parametrize("attribute", ["mandatory_fee", "pet_fee"])
@pytest.mark.parametrize("kind", ["per_night", "per_stay"])
def test_fee_object_round_trips_through_claim_text(attribute: str, kind: str) -> None:
    stored: JsonValue = {"kind": kind, "amount_usd": "35.00", "name": "resort fee"}
    text = _claim_text(_row(attribute, stored))
    assert not text.startswith("{'")  # a Python repr: the bug
    spec = get_field(EntityType.HOTEL, attribute)
    assert spec.parse(text) == spec.parse(stored)


def test_scalars_keep_their_plain_form() -> None:
    assert _claim_text(_row("name", "Hotel Edison")) == "Hotel Edison"
