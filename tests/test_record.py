"""evidence/record.py: claim validation, verdicts decided by code, trigger rules."""

from __future__ import annotations

from pathlib import Path

import pytest
from evidence_fakes import OFFICIAL_HTML, WIKI_HTML, hotel, page, recorder, store
from helpers import make_run, q
from sqlalchemy import Connection
from sqlalchemy.exc import DBAPIError

from nychotels.domain.fields import get_field
from nychotels.domain.models import EntityType, Geo, NewClaim, PlaceKind, Verdict
from nychotels.domain.quotes import QuoteContext
from nychotels.evidence.record import Rejected
from nychotels.store.evidence_repo import ClaimRef

OFFICIAL = "https://www.edisonhotelnyc.com/"
WIKI = "https://en.wikipedia.org/wiki/Hotel_Edison"


def _claim(db: Connection, tmp_path: Path, attribute: str, value: object, quote: str, **kw: object):
    s = store(db, tmp_path)
    hid = hotel(db)
    snap = page(s, OFFICIAL, OFFICIAL_HTML)
    run = make_run(db, str(kw.get("role", "explorer")), hid)
    claim = NewClaim(
        hotel_id=hid,
        entity_type=EntityType.HOTEL,
        entity_id=hid,
        attribute=attribute,
        value=value,  # type: ignore[arg-type]
        snapshot_id=snap.id,
        evidence_excerpt=quote,
        agent_run_id=run,
    )
    return recorder(db, s), s, hid, claim


def test_valid_claim_is_written(db: Connection, tmp_path: Path) -> None:
    rec, _, hid, claim = _claim(
        db, tmp_path, "address_line1", "228 West 47th Street", "228 West 47th Street, New York"
    )
    out = rec.record_claim(claim)
    assert isinstance(out, ClaimRef) and out.created
    assert q(db, "SELECT count(*) FROM evidence.claims WHERE hotel_id = :h", h=hid).scalar() == 1


@pytest.mark.parametrize(
    ("attribute", "value", "quote", "reason"),
    [
        # quote not in snapshot -> dropped
        (
            "address_line1",
            "228 West 47th Street",
            "228 West 47th Street, Brooklyn",
            "quote_not_in_snapshot",
        ),
        # value/quote mismatch -> dropped (quote is real, value is not in it)
        ("address_line1", "1 Fake Street", "228 West 47th Street, New York", "quote_missing_value"),
        ("postal_code", "10001", "New York, NY 10036", "quote_missing_value"),
        ("name", "Hotel Edison", "Edison", "quote_too_short"),
        ("postal_code", "NY", "New York, NY 10036", "invalid_value"),
        ("star_rating", 4, "an Art Deco landmark", "unknown_field"),
        ("geo", {"lat": 40.75, "lng": -73.98}, "228 West 47th Street", "wrong_author"),
    ],
)
def test_bad_claims_are_rejected_not_written(
    db: Connection, tmp_path: Path, attribute: str, value: object, quote: str, reason: str
) -> None:
    rec, _, hid, claim = _claim(db, tmp_path, attribute, value, quote)
    out = rec.record_claim(claim)
    assert isinstance(out, Rejected) and out.reason == reason
    assert q(db, "SELECT count(*) FROM evidence.claims WHERE hotel_id = :h", h=hid).scalar() == 0


def test_html_quote_checked_against_sanitized_text(db: Connection, tmp_path: Path) -> None:
    """Text hidden in nav is not in the snapshot text, so it cannot be quoted."""
    rec, _, _, claim = _claim(db, tmp_path, "name", "Hotel Edison", "Rooms Dining Offers")
    assert isinstance(rec.record_claim(claim), Rejected)


def _checked(db: Connection, tmp_path: Path, observed: object, quote: str | None, url: str):
    rec, s, hid, claim = _claim(
        db, tmp_path, "address_line1", "228 West 47th Street", "228 West 47th Street, New York"
    )
    ref = rec.record_claim(claim)
    assert isinstance(ref, ClaimRef)
    evidence = page(s, url, WIKI_HTML)
    verifier = make_run(db, "verifier", hid)
    verdict = rec.record_check(ref.id, verifier, observed, quote, evidence.id, "seen on wiki")  # type: ignore[arg-type]
    row = q(
        db,
        "SELECT verdict, evidence_snapshot_id, evidence_excerpt, confidence::float AS c"
        " FROM evidence.verifications WHERE claim_id = :c",
        c=ref.id,
    ).one()
    return verdict, row, evidence


def test_check_supports_when_comparator_matches(db: Connection, tmp_path: Path) -> None:
    quote = "a hotel at 228 West 47th Street in Manhattan"
    verdict, row, evidence = _checked(db, tmp_path, "228 W 47th St", quote, WIKI)
    assert verdict is Verdict.SUPPORTS and row.verdict == "supports"
    assert row.evidence_snapshot_id == evidence.id and row.evidence_excerpt == quote
    assert row.c == pytest.approx(0.75)  # wikipedia.org: default tier 3


def test_check_observed_value_must_be_in_quote(db: Connection, tmp_path: Path) -> None:
    quote = "a hotel at 228 West 47th Street in Manhattan"
    verdict, _, _ = _checked(db, tmp_path, "228 West 48th Street", quote, WIKI)
    # 48th is not in the quote, so the verifier observed nothing: not a contradiction
    assert verdict is Verdict.INSUFFICIENT


def test_check_contradicts_when_page_states_other_value(db: Connection, tmp_path: Path) -> None:
    rec, s, hid, claim = _claim(
        db, tmp_path, "address_line1", "1 Fake Street", "Welcome to Hotel Edison"
    )
    # a claim whose quote lacks the value is rejected, so write a true claim, check a false one
    claim = claim.model_copy(
        update={
            "value": "228 West 47th Street",
            "evidence_excerpt": "228 West 47th Street, New York",
        }
    )
    ref = rec.record_claim(claim)
    assert isinstance(ref, ClaimRef)
    other = s.put(
        WIKI, "<p>The hotel is at 230 West 47th Street, Manhattan.</p>", "html", robots_allowed=True
    )
    verdict = rec.record_check(
        ref.id,
        make_run(db, "verifier", hid),
        "230 West 47th Street",
        "The hotel is at 230 West 47th Street",
        other.id,
        "different number",
    )
    assert verdict is Verdict.CONTRADICTS


@pytest.mark.parametrize(
    ("observed", "quote", "url"),
    [
        (None, None, WIKI),  # nothing found
        ("228 W 47th St", "not on the page at all", WIKI),  # quote not in snapshot
        ("228 W 47th St", "228 West 47th Street, New York", "https://edisonhotelnyc.com/about"),
    ],
)
def test_check_insufficient(
    db: Connection, tmp_path: Path, observed: object, quote: str | None, url: str
) -> None:
    verdict, row, _ = _checked(db, tmp_path, observed, quote, url)
    assert verdict is Verdict.INSUFFICIENT and row.verdict == "insufficient"
    assert row.evidence_excerpt is None and row.c == 0.0


def test_trigger_rejects_system_verification_of_explorer_claim(
    db: Connection, tmp_path: Path
) -> None:
    rec, s, hid, claim = _claim(
        db, tmp_path, "address_line1", "228 West 47th Street", "228 West 47th Street, New York"
    )
    ref = rec.record_claim(claim)
    assert isinstance(ref, ClaimRef)
    evidence = page(s, WIKI, WIKI_HTML)
    system = make_run(db, "system", hid)
    with pytest.raises(DBAPIError, match="must come from a verifier run"), db.begin_nested():
        rec.record_check(
            ref.id, system, "228 W 47th St", "a hotel at 228 West 47th Street", evidence.id, "x"
        )


@pytest.mark.parametrize(
    ("attribute", "value", "quote", "place", "ok"),
    [
        ("name", "Hotel Edison", "Welcome to Hotel Edison, an Art Deco", None, True),
        ("name", "Hotel Edison", "Hotel Edisonia", None, False),
        ("address_line1", "228 W 47th St", "at 228 West 47th Street in", None, True),
        ("address_line1", "28 W 47th St", "at 228 West 47th Street in", None, False),
        ("postal_code", "10036", "NY 10036.", None, True),
        ("postal_code", "1003", "NY 10036.", None, False),
        (
            "official_url",
            "https://www.edisonhotelnyc.com/",
            "Website edisonhotelnyc.com",
            None,
            True,
        ),
        (
            "geo",
            Geo(lat=40.7594740, lng=-73.986231),
            '"lat":"40.7594740","lon":"-73.9862310"',
            None,
            True,
        ),
        (
            "geo",
            Geo(lat=40.75947, lng=-73.986231),
            '"lat":"40.7594740","lon":"-73.9862310"',
            None,
            False,
        ),
        (
            "lines",
            ["1", "2", "3", "7"],
            "127,Times Sq-42 St,40.75,-73.98,1 2 3",
            "42 St-Port Authority Bus Terminal / Times Sq-42 St",
            True,
        ),
        ("lines", ["A"], "127,Times Sq-42 St,40.75,-73.98,1 2 3", "Times Sq-42 St", False),
        ("walk_minutes", 3, "127,Times Sq-42 St,40.75,-73.98,1 2 3", "Grand Central-42 St", False),
        # pets: the quote must state the claimed policy, not merely mention pets
        ("pets_allowed", "yes", "Dogs are welcome for a $100 fee.", None, True),
        ("pets_allowed", "yes", "No pets allowed.", None, False),
        ("pets_allowed", "yes", "Pets are not permitted.", None, False),
        ("pets_allowed", "no", "No pets allowed.", None, True),
        ("pets_allowed", "no", "We don't accept pets.", None, True),
        ("pets_allowed", "no", "Dogs are welcome for a $100 fee.", None, False),
        ("pets_allowed", "no", "No pets, except service animals.", None, False),
        ("pets_allowed", "service_animals_only", "No pets, except service animals.", None, True),
        ("pets_allowed", "service_animals_only", "Only service dogs are permitted.", None, True),
        ("pets_allowed", "service_animals_only", "Pets welcome.", None, False),
        ("pets_allowed", "service_animals_only", "Service animals welcome.", None, False),
        ("check_in_time", "15:00", "Check-in is at 3 PM.", None, True),
        ("check_in_time", "12:50", "Breakfast is $12.50 per person.", None, False),
    ],
)
def test_key_tokens(attribute: str, value: object, quote: str, place: str | None, ok: bool) -> None:
    entity = EntityType.NEARBY_PLACE if attribute in ("lines", "walk_minutes") else EntityType.HOTEL
    spec = get_field(entity, attribute)
    ctx = QuoteContext(place_name=place)
    assert spec.check_quote(value, quote, ctx, human=False) is ok


LINK_HTML = """<html><body>
<p>Hotel Edison, an Art Deco landmark. <a href="https://www.edisonhotelnyc.com/">Official website</a></p>
</body></html>"""


def test_official_url_can_be_quoted_from_the_link_target(db: Connection, tmp_path: Path) -> None:
    """The sanitizer keeps link targets, so the hotel's own URL is quotable from the `# Links` line (and checked)."""
    s = store(db, tmp_path)
    hid = hotel(db)
    snap = page(s, OFFICIAL, LINK_HTML)
    run = make_run(db, "explorer", hid)

    def claim(quote: str) -> NewClaim:
        return NewClaim(
            hotel_id=hid,
            entity_type=EntityType.HOTEL,
            entity_id=hid,
            attribute="official_url",
            value="https://www.edisonhotelnyc.com/",
            snapshot_id=snap.id,
            evidence_excerpt=quote,
            agent_run_id=run,
        )

    rec = recorder(db, s)
    # without the target the quote names no domain: refused, as before
    refused = rec.record_claim(claim("Official website"))
    assert isinstance(refused, Rejected) and refused.reason == "quote_missing_value"
    ok = rec.record_claim(claim("- Official website <https://www.edisonhotelnyc.com/>"))
    assert isinstance(ok, ClaimRef)


def test_every_field_has_a_quote_check() -> None:
    from nychotels.domain.fields import FIELDS, FieldSpec

    assert all(spec.quote_check is not None for spec in FIELDS.values())
    with pytest.raises(ValueError, match="no quote_check"):
        FieldSpec(
            EntityType.HOTEL,
            "x",
            str,
            lambda a, b: a == b,
            FIELDS[(EntityType.HOTEL, "name")].gathered_by,
            ("x",),
        )


@pytest.mark.parametrize(
    ("entity", "attribute", "value", "quote", "ctx", "human", "ok"),
    [
        # room `name` drops filler words; the hotel `name` check does not
        (
            EntityType.ROOM_TYPE,
            "name",
            "Deluxe Queen Room",
            "The Deluxe Queen is bright",
            QuoteContext(),
            False,
            True,
        ),
        (
            EntityType.HOTEL,
            "name",
            "Deluxe Queen Room",
            "The Deluxe Queen is bright",
            QuoteContext(),
            False,
            False,
        ),
        # non-subway walk_minutes: the quote must name the place and state a NYC point
        (
            EntityType.NEARBY_PLACE,
            "walk_minutes",
            3,
            "Joe's Pizza,40.7306,-74.0021",
            QuoteContext(place_name="Joe's Pizza", place_kind=PlaceKind.RESTAURANT),
            False,
            True,
        ),
        (
            EntityType.NEARBY_PLACE,
            "walk_minutes",
            3,
            "Joe's Pizza",
            QuoteContext(place_name="Joe's Pizza", place_kind=PlaceKind.RESTAURANT),
            False,
            False,
        ),
        # human claim of a local place still needs the record; the value alone is not enough
        (
            EntityType.NEARBY_PLACE,
            "walk_minutes",
            3,
            "value: 3",
            QuoteContext(place_name="Joe's Pizza", place_kind=PlaceKind.RESTAURANT),
            True,
            False,
        ),
        (
            EntityType.NEARBY_PLACE,
            "walk_minutes",
            3,
            "Joe's Pizza,40.7306,-74.0021",
            QuoteContext(place_name="Joe's Pizza", place_kind=PlaceKind.RESTAURANT),
            True,
            True,
        ),
        # subway station: non-human needs the station name, human only the value
        (
            EntityType.NEARBY_PLACE,
            "walk_minutes",
            3,
            "value: 3",
            QuoteContext(place_name="Times Sq-42 St", place_kind=PlaceKind.SUBWAY_STATION),
            False,
            False,
        ),
        (
            EntityType.NEARBY_PLACE,
            "walk_minutes",
            3,
            "value: 3",
            QuoteContext(place_name="Times Sq-42 St", place_kind=PlaceKind.SUBWAY_STATION),
            True,
            True,
        ),
    ],
)
def test_quote_checks_per_entity(
    entity: EntityType,
    attribute: str,
    value: object,
    quote: str,
    ctx: QuoteContext,
    human: bool,
    ok: bool,
) -> None:
    spec = get_field(entity, attribute)
    assert spec.check_quote(spec.parse(value), quote, ctx, human=human) is ok
