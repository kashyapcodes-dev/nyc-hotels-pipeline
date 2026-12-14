"""Spec 15: what the recorder demands of a place claim (author, quote and key token)."""

from __future__ import annotations

from pathlib import Path

import pytest
from evidence_fakes import hotel, recorder, store
from helpers import make_run
from places_fakes import R, at, dohmh_csv
from sqlalchemy import Connection

from nychotels.domain.models import EntityType, NewClaim, PlaceKind
from nychotels.evidence.record import Rejected
from nychotels.sources.places import parse_dohmh
from nychotels.store.evidence_repo import ClaimRef
from nychotels.store.hotel_repo import NearbyPlaceRepo

LINE_OF = {
    "pizza": R("50000001", "JOE'S PIZZA", "Pizza", at(100)),
    "thai": R("50000002", "SIAM GARDEN", "Thai", at(110)),
}


def setup(db: Connection, tmp_path: Path, role: str = "places"):  # type: ignore[no-untyped-def]
    s = store(db, tmp_path)
    hid = hotel(db)
    body = dohmh_csv(list(LINE_OF.values()))
    snap = s.put(
        "https://data.cityofnewyork.us/resource/43nn-pn8j.csv?a", body, "text", robots_allowed=None
    )
    rows = {r.camis: r.line for r in parse_dohmh(body, snap.id)}
    place = NearbyPlaceRepo(db).add_candidate(hid, PlaceKind.RESTAURANT, "Joe's Pizza")
    run = make_run(db, role, hid)

    def claim(attribute: str, value: object, quote: str):  # type: ignore[no-untyped-def]
        return recorder(db, s).record_claim(
            NewClaim(
                hotel_id=hid,
                entity_type=EntityType.NEARBY_PLACE,
                entity_id=place,
                attribute=attribute,
                value=value,  # type: ignore[arg-type]
                snapshot_id=snap.id,
                evidence_excerpt=quote,
                agent_run_id=run,
            )
        )

    return claim, rows


def test_a_record_that_names_the_place_and_its_point_is_accepted(
    db: Connection, tmp_path: Path
) -> None:
    claim, rows = setup(db, tmp_path)
    assert isinstance(claim("walk_minutes", 2, rows["50000001"]), ClaimRef)
    assert isinstance(claim("category_detail", "Pizza", rows["50000001"]), ClaimRef)
    grade = {"grade": "A", "date": "2026-06-01"}
    assert isinstance(claim("inspection_grade", grade, rows["50000001"]), ClaimRef)


@pytest.mark.parametrize(
    ("attribute", "value", "which", "reason"),
    [
        ("walk_minutes", 2, "50000002", "quote_missing_value"),  # another business's record
        ("category_detail", "Thai", "50000001", "quote_missing_value"),  # not its cuisine cell
        ("category_detail", "Joe", "50000001", "quote_missing_value"),  # a word of its name
        ("category_detail", "Manhattan", "50000001", "quote_missing_value"),  # some other cell
        (
            "inspection_grade",
            {"grade": "B", "date": "2026-06-01"},
            "50000001",
            "quote_missing_value",
        ),
        (
            "inspection_grade",
            {"grade": "A", "date": "2026-06-02"},
            "50000001",
            "quote_missing_value",
        ),
    ],
)
def test_key_tokens_cannot_be_satisfied_by_unrelated_words(
    db: Connection, tmp_path: Path, attribute: str, value: object, which: str, reason: str
) -> None:
    claim, rows = setup(db, tmp_path)
    out = claim(attribute, value, rows[which])
    assert isinstance(out, Rejected) and out.reason == reason


def test_a_quote_without_a_point_does_not_back_a_walk_time(db: Connection, tmp_path: Path) -> None:
    claim, rows = setup(db, tmp_path)
    cells = rows["50000001"].split(",")
    no_point = ",".join(cells[:10])  # name and address, but not latitude and longitude
    out = claim("walk_minutes", 2, no_point)
    assert isinstance(out, Rejected) and out.reason == "quote_missing_value"
    far = rows["50000001"].replace("40.", "30.")  # a point, but not in New York
    assert isinstance(claim("walk_minutes", 2, far), Rejected)


def test_only_places_or_system_claim_a_walk_time_and_only_places_the_rest(
    db: Connection, tmp_path: Path
) -> None:
    claim, rows = setup(db, tmp_path, role="explorer")
    for attribute, value in (
        ("walk_minutes", 2),
        ("category_detail", "Pizza"),
        ("inspection_grade", {"grade": "A", "date": "2026-06-01"}),
    ):
        out = claim(attribute, value, rows["50000001"])
        assert isinstance(out, Rejected) and out.reason == "wrong_author"
    system, srows = setup(db, tmp_path / "s", role="system")
    assert isinstance(system("walk_minutes", 2, srows["50000001"]), ClaimRef)  # co-author
    odd = system("category_detail", "Pizza", srows["50000001"])
    assert isinstance(odd, Rejected) and odd.reason == "wrong_author"


def test_inspection_value_validates() -> None:
    from pydantic import ValidationError

    from nychotels.domain.fields import get_field

    spec = get_field(EntityType.NEARBY_PLACE, "inspection_grade")
    assert spec.parse({"grade": "A", "date": "2026-06-01"}).grade == "A"
    for bad in (
        {"grade": "D", "date": "2026-06-01"},
        {"grade": "A", "date": "2999-01-01"},  # not in the future
        {"grade": "A"},
        "A",
    ):
        with pytest.raises(ValidationError):
            spec.parse(bad)
