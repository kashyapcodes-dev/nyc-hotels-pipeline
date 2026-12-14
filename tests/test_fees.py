"""Spec 17 fees: parser and comparator (pure), component sums and the explicit-quote rule at
write (the real recorder), CHECK constraints, projection and un-accept through the gate, the
views (enrichment list, published hotels and its grant, the summary queue), the details runner
with a fake LLM, and the run-summary shape counts."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import respx
from conftest import db_url_for_tests, recreate_database
from evidence_fakes import RoutedLLM, hotel, page, recorder, store
from harness_fakes import final, tool_turn
from helpers import make_claim, make_hotel, make_run, make_snapshot, q, raises
from pydantic import ValidationError
from refresh_fakes import PAGE, gate_deps, published_hotel
from source_fakes import make_fetcher
from sqlalchemy import Connection, Engine, text

from nychotels.agents.common.scout import ScoutOutput, ScoutPage
from nychotels.agents.details.gather import ATTRIBUTES, EXTRACTOR
from nychotels.domain.fees import (
    Fee,
    dollar_amounts,
    fee_close,
    fee_quote_ok,
    none_phrase,
    parse_fee_text,
    shape_of,
)
from nychotels.domain.fields import get_field
from nychotels.domain.models import AgentRole, EntityType, FeeKind, NewClaim, Verdict
from nychotels.domain.text import excerpt_in_text
from nychotels.evidence.record import Rejected
from nychotels.pipeline.roles import DetailsRunner, RunnerContext, TaskInput, TaskOutcome
from nychotels.pipeline.run_report import RunReport
from nychotels.settings import load_neighborhoods, load_settings
from nychotels.store.db import init_db

MANDATORY = get_field(EntityType.HOTEL, "mandatory_fee")
PET = get_field(EntityType.HOTEL, "pet_fee")
HTML = {"content-type": "text/html; charset=utf-8"}

DEST = "A destination fee of $25 per night applies to every stay."
AMEN = "An amenity fee of $10 per night also applies."
PET_LINE = "A pet fee of $75 per stay applies for one dog."
NONE_LINE = "There is no resort fee at this hotel."
FEE_PAGE = f"""<html><body><h1>Fees</h1>
<p>{DEST}</p>
<p>{AMEN}</p>
<p>{PET_LINE}</p>
<p>{NONE_LINE}</p>
<p>Rooms are spacious and bright.</p>
<p>Parking is $60 per night.</p>
<p>Resort fee: $35 per night. Parking is $60 per night.</p>
</body></html>"""
OFFICIAL = "https://www.edisonhotelnyc.com/fees"
GUIDE = "https://www.nyc-guide-test.com/edison-fees"
TOTAL = {"kind": "per_night", "amount_usd": "35.00", "name": "destination fee + amenity fee"}


# --------------------------------------------------------------------------- #
# Parser (pure)
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("text_", "amounts"),
    [
        ("$35", [Decimal("35")]),
        ("$35.00", [Decimal("35.00")]),
        ("USD 35", [Decimal("35")]),
        ("35 dollars", [Decimal("35")]),
        ("$1,250.50", [Decimal("1250.50")]),
    ],
)
def test_amount_forms(text_: str, amounts: list[Decimal]) -> None:
    assert dollar_amounts(text_) == amounts


@pytest.mark.parametrize(
    ("raw", "kind", "amount"),
    [
        ("$35 per night", FeeKind.PER_NIGHT, "35.00"),
        ("$35.00 per night", FeeKind.PER_NIGHT, "35.00"),
        ("USD 35 nightly", FeeKind.PER_NIGHT, "35.00"),
        ("35 dollars a night", FeeKind.PER_NIGHT, "35.00"),
        ("$35/night", FeeKind.PER_NIGHT, "35.00"),
        ("$35 per stay", FeeKind.PER_STAY, "35.00"),
        ("one-time $50", FeeKind.PER_STAY, "50.00"),
        ("$50 per visit", FeeKind.PER_STAY, "50.00"),
    ],
)
def test_parser_accepts(raw: str, kind: FeeKind, amount: str) -> None:
    assert parse_fee_text(raw) == (kind, Decimal(amount))
    parsed = MANDATORY.parse(raw)
    assert (parsed.kind, f"{parsed.amount_usd}") == (kind, amount)


@pytest.mark.parametrize(
    ("raw", "shape"),
    [
        ("$35", "no_period"),
        ("a $35 fee", "no_period"),
        ("15% of the room rate per night", "percent"),
        ("$25-$40 per night", "range"),
        ("$25 to $40 per night", "range"),
        ("$20 per night, max 3 nights", "capped"),
        ("$20 per night up to $60", "capped"),
        ("$5 per person per night", "per_person"),
        ("$25 per pet; $15 for each additional pet", "per_pet_count"),
        ("$25 per night and $10 per stay", "mixed_period"),
    ],
)
def test_parser_rejects_unsupported_shapes_with_a_code(raw: str, shape: str) -> None:
    with pytest.raises(ValidationError) as e:
        MANDATORY.parse(raw)
    assert [shape_of(err["msg"]) for err in e.value.errors()] == [shape]


@pytest.mark.parametrize(
    "raw",
    [
        "garbage",
        "",
        "$0 per night",
        "$0.00 per stay",
        "$1000.01 per night",
        {"kind": "per_night", "amount_usd": -5},
        {"kind": "per_night", "amount_usd": 2000},
        {"kind": "per_night"},
        {"kind": "none", "amount_usd": 5},
        {"kind": "weekly", "amount_usd": 5},
    ],
)
def test_parser_rejects_zero_negative_over_1000_and_garbage(raw: object) -> None:
    with pytest.raises(ValidationError) as e:
        MANDATORY.parse(raw)
    assert all(shape_of(err["msg"]) is None for err in e.value.errors())  # not a shape: invalid


def test_bounds_are_inclusive_and_name_is_limited() -> None:
    assert MANDATORY.parse("$0.01 per night").amount_usd == Decimal("0.01")
    assert MANDATORY.parse("$1000 per stay").amount_usd == Decimal("1000.00")
    with pytest.raises(ValidationError):
        MANDATORY.parse({"kind": "per_night", "amount_usd": 5, "name": "x" * 121})


def test_none_has_no_amount_and_dumps_to_json() -> None:
    assert MANDATORY.to_json("none") == {"kind": "none", "amount_usd": None, "name": None}
    assert MANDATORY.to_json({"kind": "per_stay", "amount_usd": 35, "name": "resort fee"}) == {
        "kind": "per_stay",
        "amount_usd": "35.00",
        "name": "resort fee",
    }


def test_components_are_summed_and_checked() -> None:
    two = {
        "components": [
            {"name": "destination fee", "amount_usd": 25, "period": "per night"},
            {"name": "amenity fee", "amount_usd": 10, "period": "per night"},
        ]
    }
    fee = MANDATORY.parse(two)
    assert (fee.kind, fee.amount_usd, fee.name) == (
        FeeKind.PER_NIGHT,
        Decimal("35.00"),
        "destination fee + amenity fee",
    )
    with pytest.raises(ValidationError, match="sum to"):  # a wrong stated total
        MANDATORY.parse({**two, "amount_usd": 40})
    mixed = {"components": [{**two["components"][0]}, {"amount_usd": 10, "period": "per stay"}]}
    with pytest.raises(ValidationError) as e:
        MANDATORY.parse(mixed)
    assert [shape_of(err["msg"]) for err in e.value.errors()] == ["mixed_period"]


# --------------------------------------------------------------------------- #
# Comparator (pure)
# --------------------------------------------------------------------------- #
def fee(kind: str, amount: str | None = None, name: str = "fee") -> Fee:
    return MANDATORY.parse({"kind": kind, "amount_usd": amount, "name": name})


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        (fee("per_night", "35"), fee("per_night", "35.99"), True),
        (fee("per_night", "35"), fee("per_night", "34.00"), True),
        (fee("per_night", "35"), fee("per_night", "36.01"), False),
        (fee("per_night", "35"), fee("per_stay", "35"), False),
        (fee("none"), fee("none"), True),
        (fee("none"), fee("per_night", "35"), False),
        (fee("per_stay", "35", "resort fee"), fee("per_stay", "35", "facility charge"), True),
    ],
)
def test_comparator(a: Fee, b: Fee, expected: bool) -> None:
    assert fee_close(a, b) is expected and fee_close(b, a) is expected


def test_totals_agree_whatever_the_component_split() -> None:
    split = MANDATORY.matches(
        {"kind": "per_night", "amount_usd": 35, "name": "destination fee + amenity fee"},
        {"kind": "per_night", "amount_usd": "35.00", "name": "resort fee"},
    )
    assert split


# --------------------------------------------------------------------------- #
# The `none` quote and the quote checks (pure)
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "quote",
    [
        "No resort fee.",
        "There is no resort fee at this hotel.",
        "We do not charge a destination fee.",
        "We don't charge any mandatory fees.",
        "No mandatory or hidden fees.",
        "Stay free of resort fees.",
    ],
)
def test_none_quote_accepted_for_mandatory(quote: str) -> None:
    assert none_phrase("mandatory_fee", quote) is not None
    assert fee_quote_ok("mandatory_fee", fee("none"), quote)


@pytest.mark.parametrize(
    "quote",
    [
        "Rooms are spacious and bright.",  # only describes rooms
        "A resort fee applies to every stay.",  # a fee word, no negation
        "No pets are allowed in the rooms.",  # a negation, no fee word
        "No parking fee for guests.",  # a fee, but not a mandatory one
        "No resort fee for members; otherwise $35 per night.",  # states an amount
        "Resort fee. Not applicable to members.",  # fee word and negation in two sentences
        "The hotel has 810 rooms.",
        "",
    ],
)
def test_none_quote_rejected_for_mandatory(quote: str) -> None:
    assert not fee_quote_ok("mandatory_fee", fee("none"), quote)


def test_none_quote_for_pets() -> None:
    for ok in ("Pets stay free.", "No pet fee.", "We do not charge a fee for pets."):
        assert fee_quote_ok("pet_fee", fee("none"), ok), ok
    for bad in ("No resort fee.", "Dogs are welcome.", "No pets allowed, no fee applies."):
        assert not fee_quote_ok("pet_fee", fee("none"), bad), bad


def test_fee_quote_needs_period_fee_word_and_a_matching_total() -> None:
    night = fee("per_night", "35")
    assert fee_quote_ok("mandatory_fee", night, "A resort fee of $35 per night applies.")
    assert not fee_quote_ok("mandatory_fee", night, "A resort fee of $35 per stay applies.")
    assert not fee_quote_ok("mandatory_fee", night, "A resort fee of $35 applies.")  # no period
    assert not fee_quote_ok("mandatory_fee", night, "A charge of $40 per night applies.")
    assert not fee_quote_ok("mandatory_fee", night, "Rooms from $35 per night.")  # no fee word
    # an unrelated number in the same quote does not help or hurt the key token
    assert not fee_quote_ok(
        "mandatory_fee", night, "Resort fee $35 per night; parking $60 per night"
    )
    assert not fee_quote_ok("mandatory_fee", night, "Fee per night, 35 rooms")
    # a pet sentence is not a mandatory fee, and a mandatory one is not a pet fee
    pet = fee("per_stay", "75")
    assert fee_quote_ok("pet_fee", pet, PET_LINE)
    assert not fee_quote_ok("mandatory_fee", pet, PET_LINE)
    assert not fee_quote_ok("pet_fee", fee("per_night", "35"), "A resort fee of $35 per night.")


def test_unrelated_amounts_cannot_make_the_sum_come_out() -> None:
    night = fee("per_night", "35")
    bad = [
        "Resort fee $25 per night; self-parking $10 per night.",  # two amounts on one line
        "Resort fee $25 per night.\nSelf-parking fee $10 per night.",  # parking is not a component
        "Resort fee $25 per night.\nBreakfast fee $10 per night optional",
        "Resort fee $25 per night.\nOptional spa charge $10 per night.",
        "Resort fee $25 per night.\nCrib fee $10 per night.",
        "Resort fee $25 per night.\nTaxes of $10 per night apply.",
    ]
    for quote in bad:
        assert not fee_quote_ok("mandatory_fee", night, quote), quote
    assert fee_quote_ok(
        "mandatory_fee", night, "Destination fee $25 per night.\nAmenity fee $10 per night."
    )


def test_tax_and_inclusion_qualifiers_do_not_reject_a_mandatory_fee() -> None:
    night = fee("per_night", "35")
    for quote in (
        "Destination fee $35 per night plus tax",
        "Facility fee $35 per night + applicable taxes",
        "Resort fee: $35 per night, plus taxes",
        "Resort fee of $35 (includes Wi-Fi and fitness) per night",
        "Resort fee $35 per night, includes internet and breakfast credit.",
    ):
        assert fee_quote_ok("mandatory_fee", night, quote), quote
    assert not fee_quote_ok("mandatory_fee", night, "Resort fee $35 per night (optional)")


def test_excerpt_lines_must_each_be_on_the_page() -> None:
    body = "A destination fee of $25 per night applies.\nAn amenity fee of $10 per night applies."
    both = "A destination fee of $25 per night applies.\nAn amenity fee of $10 per night applies."
    assert excerpt_in_text("mandatory_fee", both, body)
    invented = "A destination fee of $25 per night applies.\nA spa fee of $10 per night applies."
    assert not excerpt_in_text("mandatory_fee", invented, body)
    assert not excerpt_in_text("mandatory_fee", "", body)
    apart = (
        "A destination fee of $25 per night applies.\nUnrelated text.\n"
        "An amenity fee of $10 per night applies."
    )
    assert excerpt_in_text("mandatory_fee", both, apart)  # a fee: one quote per line
    assert not excerpt_in_text("room_count", both, apart)  # anything else: one quote


# --------------------------------------------------------------------------- #
# Writing claims through the recorder
# --------------------------------------------------------------------------- #
def fee_claim(
    db: Connection, tmp_path: Path, attribute: str, value: object, quote: str, html: str = FEE_PAGE
) -> tuple[Any, Any, uuid.UUID, Any]:
    s = store(db, tmp_path)
    hid = hotel(db)
    snap = page(s, OFFICIAL, html)
    claim = NewClaim(
        hotel_id=hid,
        entity_type=EntityType.HOTEL,
        entity_id=hid,
        attribute=attribute,
        value=value,  # type: ignore[arg-type]
        snapshot_id=snap.id,
        evidence_excerpt=quote,
        agent_run_id=make_run(db, "details", hid),
    )
    return recorder(db, s), s, hid, claim


def test_component_quotes_sum_to_the_total(db: Connection, tmp_path: Path) -> None:
    rec, _, hid, claim = fee_claim(db, tmp_path, "mandatory_fee", TOTAL, f"{DEST}\n{AMEN}")
    out = rec.record_claim(claim)
    assert not isinstance(out, Rejected) and out.created
    stored = q(db, "SELECT evidence_excerpt FROM evidence.claims WHERE hotel_id = :h", h=hid)
    assert stored.scalar_one().splitlines() == [DEST, AMEN]  # both quotes are on the record


def test_recorder_rejects_an_unrelated_amount_that_completes_the_sum(
    db: Connection, tmp_path: Path
) -> None:
    page_text = (
        "<html><body><p>Resort fee $25 per night; self-parking $10 per night.</p>"
        "<p>Resort fee $25 per night.</p><p>Breakfast fee $10 per night optional</p></body></html>"
    )
    claimed = {"kind": "per_night", "amount_usd": "35.00", "name": "resort fee"}
    for quote in (
        "Resort fee $25 per night; self-parking $10 per night.",
        "Resort fee $25 per night.\nBreakfast fee $10 per night optional",
    ):
        rec, _, _, claim = fee_claim(db, tmp_path, "mandatory_fee", claimed, quote, page_text)
        assert isinstance(rec.record_claim(claim), Rejected), quote


def test_wrong_sum_or_missing_component_quote_is_rejected(db: Connection, tmp_path: Path) -> None:
    rec, _, _, claim = fee_claim(db, tmp_path, "mandatory_fee", TOTAL, f"{DEST}\n{AMEN}")
    wrong = claim.model_copy(update={"value": {**TOTAL, "amount_usd": "40.00"}})
    out = rec.record_claim(wrong)
    assert isinstance(out, Rejected) and out.reason == "quote_missing_value"
    missing = claim.model_copy(update={"evidence_excerpt": DEST})  # the $10 component unquoted
    out = rec.record_claim(missing)
    assert isinstance(out, Rejected) and out.reason == "quote_missing_value"
    invented = claim.model_copy(update={"evidence_excerpt": f"{DEST}\nA spa fee of $10 per night."})
    out = rec.record_claim(invented)
    assert isinstance(out, Rejected) and out.reason == "quote_not_in_snapshot"


def test_unrelated_number_in_the_quote_does_not_satisfy_the_total(
    db: Connection, tmp_path: Path
) -> None:
    rec, _, _, claim = fee_claim(
        db,
        tmp_path,
        "mandatory_fee",
        {"kind": "per_night", "amount_usd": "35.00", "name": "resort fee"},
        "Resort fee: $35 per night. Parking is $60 per night.",
    )
    out = rec.record_claim(claim)
    assert isinstance(out, Rejected) and out.reason == "quote_missing_value"


def test_mixed_periods_and_unsupported_shapes_are_rejected_by_shape(
    db: Connection, tmp_path: Path
) -> None:
    rec, _, _, claim = fee_claim(db, tmp_path, "mandatory_fee", "$25 per night", DEST)
    for value, shape in (
        ("$25 per night and $10 per stay", "mixed_period"),
        ("$25", "no_period"),
        ("15% per night", "percent"),
        ("$25-$40 per night", "range"),
    ):
        out = rec.record_claim(claim.model_copy(update={"value": value}))
        assert isinstance(out, Rejected)
        assert (out.reason, out.detail) == ("unsupported_fee_shape", shape)


def test_rejections_are_counted_by_shape() -> None:
    rejected = [
        Rejected(attribute="mandatory_fee", reason="unsupported_fee_shape", detail="percent"),
        Rejected(attribute="pet_fee", reason="unsupported_fee_shape", detail="percent"),
        Rejected(attribute="pet_fee", reason="unsupported_fee_shape", detail="no_period"),
        Rejected(attribute="room_count", reason="invalid_value", detail="x"),
    ]
    report = RunReport()
    report.record_rejections(TaskOutcome(ok=True, rejections=rejected))
    assert report.fee_shapes == {"percent": 2, "no_period": 1}
    assert report.rejections["invalid_value"] == 1


def test_none_needs_a_quote_that_says_so(db: Connection, tmp_path: Path) -> None:
    rec, _, hid, claim = fee_claim(db, tmp_path, "mandatory_fee", "none", NONE_LINE)
    ok = rec.record_claim(claim)
    assert not isinstance(ok, Rejected)
    for quote in ("Rooms are spacious and bright.", "Parking is $60 per night."):
        out = rec.record_claim(claim.model_copy(update={"evidence_excerpt": quote}))
        assert isinstance(out, Rejected) and out.reason == "quote_missing_value", quote
    empty = rec.record_claim(claim.model_copy(update={"evidence_excerpt": "  "}))
    assert isinstance(empty, Rejected) and empty.reason == "quote_too_short"
    unrelated = rec.record_claim(claim.model_copy(update={"evidence_excerpt": DEST}))
    assert isinstance(unrelated, Rejected) and unrelated.reason == "quote_missing_value"
    assert q(db, "SELECT count(*) FROM evidence.claims WHERE hotel_id = :h", h=hid).scalar() == 1


def verify_one(
    db: Connection, tmp_path: Path, observed: object, quote: str | None, body: str
) -> Verdict:
    """A verifier run checks a fee claim of $35 per night against a page on another domain."""
    rec, s, hid, claim = fee_claim(db, tmp_path, "mandatory_fee", TOTAL, f"{DEST}\n{AMEN}")
    cid = rec.record_claim(claim)
    assert not isinstance(cid, Rejected)
    snap = page(s, GUIDE, body)
    run = make_run(db, "verifier", hid)
    return rec.record_check(
        cid.id,
        run,
        observed,  # type: ignore[arg-type]
        quote,
        snap.id,
        "checked",
    )


def test_verifier_supports_across_a_different_component_split(
    db: Connection, tmp_path: Path
) -> None:
    body = "<p>A mandatory resort fee of $35 per night applies.</p>"
    verdict = verify_one(
        db, tmp_path, "$35 per night", "A mandatory resort fee of $35 per night applies.", body
    )
    assert verdict is Verdict.SUPPORTS


def test_verifier_contradicts_a_different_total(db: Connection, tmp_path: Path) -> None:
    body = "<p>A mandatory resort fee of $20 per night applies.</p>"
    verdict = verify_one(
        db, tmp_path, "$20 per night", "A mandatory resort fee of $20 per night applies.", body
    )
    assert verdict is Verdict.CONTRADICTS


def test_verifier_silence_is_insufficient_never_supports(db: Connection, tmp_path: Path) -> None:
    """Claimed `none`; the other page says nothing about fees: insufficient."""
    rec, s, hid, claim = fee_claim(db, tmp_path, "mandatory_fee", "none", NONE_LINE)
    cid = rec.record_claim(claim)
    assert not isinstance(cid, Rejected)
    snap = page(s, GUIDE, "<p>Rooms are spacious and bright.</p><p>Located near Times Square.</p>")
    run = make_run(db, "verifier", hid)
    for observed, quote in (
        (None, None),  # nothing found
        ("none", "Rooms are spacious and bright."),  # the model says none, the quote does not
        ("none", "Located near Times Square."),
    ):
        got = rec.record_check(cid.id, run, observed, quote, snap.id, "checked")
        assert got is Verdict.INSUFFICIENT, (observed, quote)
    explicit = page(s, "https://www.other-guide-test.com/e", "<p>There is no resort fee here.</p>")
    got = rec.record_check(
        cid.id, run, "none", "There is no resort fee here.", explicit.id, "states it"
    )
    assert got is Verdict.SUPPORTS


# --------------------------------------------------------------------------- #
# Database: constraints, views, grants
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "columns",
    [
        "mandatory_fee_amount_usd = 5",  # an amount with no kind
        "mandatory_fee_name = 'x'",  # a name with no kind
        "mandatory_fee_kind = 'per_night'",  # a charged fee with no amount
        "mandatory_fee_kind = 'per_stay', mandatory_fee_amount_usd = 0",
        "mandatory_fee_kind = 'none', mandatory_fee_amount_usd = 5",
        "pet_fee_kind = 'none', pet_fee_amount_usd = 5",
        "pet_fee_kind = 'per_night'",
    ],
)
def test_fee_columns_are_consistent(db: Connection, columns: str) -> None:
    h = make_hotel(db)
    raises(db, f"UPDATE core.hotels SET {columns} WHERE id = :h", "consistent", h=h)


def test_valid_fee_columns_are_accepted(db: Connection) -> None:
    h = make_hotel(db)
    q(
        db,
        "UPDATE core.hotels SET mandatory_fee_kind = 'per_night', mandatory_fee_amount_usd = 35,"
        " mandatory_fee_name = 'resort fee', pet_fee_kind = 'none' WHERE id = :h",
        h=h,
    )
    got = q(db, "SELECT mandatory_fee_amount_usd, pet_fee_amount_usd FROM core.hotels").one()
    assert tuple(got) == (Decimal("35.00"), None)


def test_field_policies_hold_the_two_fees(db: Connection) -> None:
    rows = q(
        db,
        "SELECT attribute, owner_role::text, required, min_sources, confidence_threshold::float,"
        " ttl_days FROM evidence.field_policies WHERE attribute IN ('mandatory_fee', 'pet_fee')"
        " ORDER BY attribute",
    ).all()
    assert [tuple(r) for r in rows] == [
        ("mandatory_fee", "details", False, 2, 0.85, 90),
        ("pet_fee", "details", False, 2, 0.85, 90),
    ]


def test_enrichment_view_lists_the_fees_for_a_published_hotel(db: Connection) -> None:
    h = make_hotel(db, "pub", "published")
    make_claim(
        db,
        h,
        make_run(db, "explorer", h),
        make_snapshot(db, "https://pub.example/x", "pub.example"),
    )
    q(
        db,
        "INSERT INTO pipeline.tasks (agent_role, hotel_id, idempotency_key, status, finished_at)"
        " VALUES ('explorer', :h, 'e', 'succeeded', now())",
        h=h,
    )
    got = q(
        db,
        "SELECT missing_attributes FROM pipeline.v_queue_enrichment"
        " WHERE hotel_id = :h AND agent_role = 'details'",
        h=h,
    ).scalar_one()
    assert {"mandatory_fee", "pet_fee"} <= set(got)
    # with a live fee claim the attribute leaves the list
    make_claim(
        db,
        h,
        make_run(db, "details", h),
        make_snapshot(db, "https://pub.example/fees", "pub.example"),
        "mandatory_fee",
        {"kind": "none", "amount_usd": None, "name": None},
    )
    got = q(
        db,
        "SELECT missing_attributes FROM pipeline.v_queue_enrichment"
        " WHERE hotel_id = :h AND agent_role = 'details'",
        h=h,
    ).scalar_one()
    assert "mandatory_fee" not in got and "pet_fee" in got


def test_published_hotels_view_and_app_web_grant(db: Connection) -> None:
    pub = make_hotel(db, "pub", "published")
    hidden = make_hotel(db, "hidden", "needs_review")
    for h in (pub, hidden):
        q(
            db,
            "UPDATE core.hotels SET mandatory_fee_kind = 'per_stay', mandatory_fee_amount_usd = 50,"
            " mandatory_fee_name = 'facility fee', pet_fee_kind = 'none' WHERE id = :h",
            h=h,
        )
    q(db, "SET LOCAL ROLE app_web")
    row = q(
        db,
        "SELECT id, mandatory_fee_kind, mandatory_fee_amount_usd, mandatory_fee_name,"
        " pet_fee_kind, pet_fee_amount_usd, pet_fee_name FROM content.v_published_hotels",
    ).all()
    assert [tuple(r) for r in row] == [
        (pub, "per_stay", Decimal("50.00"), "facility fee", "none", None, None)
    ]
    raises(db, "SELECT mandatory_fee_kind FROM core.hotels", "permission denied")


def test_fee_claims_do_not_retrigger_the_summary(db: Connection) -> None:
    """A hotel whose only new accepted claims are fees (or rooms) is not offered for a new
    summary; an accepted identity claim is."""
    h = make_hotel(db, "pub", "published")
    q(
        db,
        "INSERT INTO content.hotel_summaries (hotel_id, version, status, headline, body_md,"
        " template_version, agent_run_id) VALUES (:h, 1, 'published', 'H', 'B', 't', :r)",
        h=h,
        r=make_run(db, "summarizer", h),
    )

    def queued() -> int:
        sql = "SELECT count(*) FROM pipeline.v_queue_summary WHERE hotel_id = :h"
        return q(db, sql, h=h).scalar_one()

    def accepted(attribute: str, value: object, role: str) -> None:
        make_claim(
            db,
            h,
            make_run(db, role, h),
            make_snapshot(db, f"https://x.example/{attribute}", f"{attribute}.example"),
            attribute,
            value,
            status="accepted",
        )

    q(db, "UPDATE content.hotel_summaries SET created_at = now() - interval '1 hour'")
    assert queued() == 0
    q(db, "SET LOCAL session_replication_role = replica")  # now() is fixed: no touch trigger
    q(db, "UPDATE content.hotel_summaries SET created_at = now() - interval '1 hour'")
    q(db, "SET LOCAL session_replication_role = origin")
    accepted("mandatory_fee", {"kind": "per_night", "amount_usd": "35.00", "name": "x"}, "details")
    accepted("pet_fee", {"kind": "none", "amount_usd": None, "name": None}, "details")
    assert queued() == 0
    accepted("last_renovation_year", 2021, "room")  # spec 14: rooms and renovations do not either
    room = q(
        db,
        "INSERT INTO core.room_types (hotel_id, name) VALUES (:h, 'Deluxe King') RETURNING id",
        h=h,
    ).scalar_one()
    make_claim(
        db,
        h,
        make_run(db, "room", h),
        make_snapshot(db, "https://x.example/room", "room.example"),
        "sq_ft",
        {"min": 300, "max": 300},
        "room_type",
        room,
        "accepted",
    )
    assert queued() == 0
    accepted("postal_code", "10036", "explorer")  # control: a summary fact does
    assert queued() == 1


# --------------------------------------------------------------------------- #
# Gate: projection, un-accept after a failed refresh, hotel stays published
# --------------------------------------------------------------------------- #
@pytest.fixture
def engine_fees() -> Iterator[Engine]:
    eng = recreate_database(db_url_for_tests("_fees"))
    init_db(eng)
    yield eng
    eng.dispose()


G_DEST = "Destination fee: $25 per night."  # short: under the syndication word count
G_AMEN = "Amenity fee: $10 per night."
GATE_PAGE = PAGE.replace("</body>", f"<p>{G_DEST}</p><p>{G_AMEN}</p><p>Pets stay free.</p></body>")
GATE_QUOTES: dict[str, Any] = {
    "name": ("Hotel Edison", "Hotel Edison, 228 West 47th Street, New York, NY 10036."),
    "address_line1": (
        "228 West 47th Street",
        "Hotel Edison, 228 West 47th Street, New York, NY 10036.",
    ),
    "mandatory_fee": (TOTAL, f"{G_DEST}\n{G_AMEN}"),
    "pet_fee": ("none", "Pets stay free."),
}


def one(engine: Engine, sql: str, **params: Any) -> Any:
    with engine.connect() as c:
        return c.execute(text(sql), params).one()


FEE_COLUMNS = (
    "SELECT status::text, mandatory_fee_kind::text, mandatory_fee_amount_usd,"
    " mandatory_fee_name, pet_fee_kind::text, pet_fee_amount_usd, pet_fee_name FROM core.hotels"
)


def test_accepted_fees_project_onto_three_columns_each(engine_fees: Engine, tmp_path: Path) -> None:
    published_hotel(engine_fees, tmp_path, page=GATE_PAGE, quotes=GATE_QUOTES)
    assert tuple(one(engine_fees, FEE_COLUMNS)) == (
        "published",
        "per_night",
        Decimal("35.00"),
        "destination fee + amenity fee",
        "none",
        None,  # none has no amount
        None,
    )
    with engine_fees.connect() as c:
        c.execute(text("SET ROLE app_web"))
        view = c.execute(
            text(
                "SELECT mandatory_fee_kind, mandatory_fee_amount_usd, pet_fee_kind FROM content.v_published_hotels"
            )
        ).one()
    assert tuple(view) == ("per_night", Decimal("35.00"), "none")


def test_fee_claims_never_block_publishing_or_lower_confidence(
    engine_fees: Engine, tmp_path: Path
) -> None:
    quotes = {k: v for k, v in GATE_QUOTES.items() if k in ("name", "address_line1")}
    published_hotel(engine_fees, tmp_path, page=GATE_PAGE, quotes=quotes)
    base = one(engine_fees, "SELECT confidence FROM core.hotels").confidence
    assert tuple(one(engine_fees, FEE_COLUMNS)) == ("published", None, None, None, None, None, None)
    # an unverified fee claim: no accepted claim, so NULL columns and still published
    with engine_fees.begin() as c:
        hid = c.execute(text("SELECT id FROM core.hotels")).scalar_one()
        snap = make_snapshot(c, "https://www.booking.com/fees", "booking.com", "ota", 2)
        make_claim(
            c, hid, make_run(c, "details", hid), snap, "mandatory_fee",
            {"kind": "per_night", "amount_usd": "99.00", "name": "x"},
        )  # fmt: skip
    from nychotels.pipeline import gate

    result = gate.evaluate(hid, gate_deps(engine_fees))
    assert result.decision.value == "published"
    assert tuple(one(engine_fees, FEE_COLUMNS)) == ("published", None, None, None, None, None, None)
    assert one(engine_fees, "SELECT confidence FROM core.hotels").confidence == base


def test_failed_refresh_un_accepts_a_fee_and_nulls_its_columns(
    engine_fees: Engine, tmp_path: Path
) -> None:
    from nychotels.domain.models import AgentRunStart
    from nychotels.pipeline.orchestrator import Orchestrator
    from nychotels.pipeline.refresh import Refresher, RefreshOptions
    from nychotels.pipeline.roles import refresh_of
    from nychotels.settings import load_sources
    from nychotels.store.evidence_repo import ClaimRepo

    published_hotel(engine_fees, tmp_path, page=GATE_PAGE, quotes=GATE_QUOTES)
    with engine_fees.begin() as c:
        aged = ClaimRepo(c, lambda snapshot_id: "").force_expire(["mandatory_fee"], None)
    assert aged == 1

    async def contradict(task: TaskInput, ctx: RunnerContext) -> TaskOutcome:
        ask = refresh_of(task)
        assert ask is not None and ask.claim_ids
        run = ctx.run_log().start(
            AgentRunStart(
                agent_role=AgentRole.VERIFIER,
                agent_version="t",
                prompt_version="t",
                model="none",
                trace_id=uuid.uuid4().hex,
                pipeline_run_id=ctx.pipeline_run_id,
                task_id=task.task_id,
                hotel_id=task.hotel_id,
            )
        )
        quote = "A destination fee of $60 per night applies."
        snap = ctx.fetcher.store.put(
            f"https://www.tripadvisor.com/{uuid.uuid4()}",
            f"<p>{quote}</p>",
            "html",
            robots_allowed=True,
        )
        for c in ClaimRepo(ctx.conn, ctx.fetcher.store.text).by_ids(task.hotel_id, ask.claim_ids):
            ctx.recorder().record_check(c.id, run, "$60 per night", quote, snap.id, "fresh look")
        return TaskOutcome(ok=True, run_ids=[run])

    async def nothing(task: TaskInput, ctx: RunnerContext) -> TaskOutcome:
        return TaskOutcome(ok=True)

    class Fake:
        def __init__(self, role: AgentRole, act: Any) -> None:
            self.role, self.act = role, act

        async def run(self, task: TaskInput, ctx: RunnerContext) -> TaskOutcome:
            return await self.act(task, ctx)

    made: dict[AgentRole, Any] = {
        AgentRole.VERIFIER: Fake(AgentRole.VERIFIER, contradict),
        AgentRole.DETAILS: Fake(AgentRole.DETAILS, nothing),
        AgentRole.EXPLORER: Fake(AgentRole.EXPLORER, nothing),
        AgentRole.SYSTEM: Fake(AgentRole.SYSTEM, nothing),
    }
    with engine_fees.connect() as raw:
        log_conn = raw.execution_options(isolation_level="AUTOCOMMIT")
        orch = Orchestrator(
            engine=engine_fees,
            log_conn=log_conn,
            settings=load_settings(),
            sources=load_sources(),
            neighborhoods=load_neighborhoods(),
            llm=RoutedLLM({}),
            fetcher=make_fetcher(log_conn, tmp_path),
            runners=made,
        )
        asyncio.run(Refresher(orch).run(RefreshOptions(skip_backoff=True)))
    assert tuple(one(engine_fees, FEE_COLUMNS)) == (
        "published",
        None,
        None,
        None,
        "none",  # the pet fee was not due: untouched
        None,
        None,
    )
    status = one(
        engine_fees, "SELECT status::text FROM evidence.claims WHERE attribute = 'mandatory_fee'"
    )
    assert status[0] == "superseded"


# --------------------------------------------------------------------------- #
# Details runner with a fake LLM
# --------------------------------------------------------------------------- #
def test_details_gathers_the_two_fees() -> None:
    assert ATTRIBUTES[-2:] == ["mandatory_fee", "pet_fee"]
    system = EXTRACTOR.system
    assert "mandatory_fee" in system and "pet_fee" in system
    assert "report the field in not_found" in system  # silence is not a `none`


@respx.mock(assert_all_called=False)
def test_details_runner_records_fee_items_with_page_text_only_in_the_untrusted_block(
    respx_mock: respx.MockRouter, db: Connection, tmp_path: Path
) -> None:
    respx_mock.get("https://www.edisonhotelnyc.com/robots.txt").respond(404)
    respx_mock.get(OFFICIAL).respond(200, text=FEE_PAGE, headers=HTML)
    extraction = EXTRACTOR.output_model.model_validate(
        {
            "claims": [
                {
                    "attribute": "mandatory_fee",
                    "value": '{"kind": "per_night", "amount_usd": 35, "name": "destination fee'
                    ' + amenity fee"}',
                    "evidence_quote": f"{DEST}\n{AMEN}",
                },
                {"attribute": "pet_fee", "value": "$75 per stay", "evidence_quote": PET_LINE},
                {  # silence is not a statement: quote does not say no fee
                    "attribute": "pet_fee",
                    "value": "none",
                    "evidence_quote": "Rooms are spacious and bright.",
                },
            ],
            "not_found": [],
        }
    )
    llm = RoutedLLM(
        {
            "details_scout": [
                tool_turn(("fetch_page", {"url": OFFICIAL})),
                final(ScoutOutput(pages=[ScoutPage(url=OFFICIAL)])),
            ],
            "details_extract": [final(extraction)],
        }
    )
    hid = hotel(db)
    ctx = RunnerContext(
        conn=db,
        settings=load_settings(),
        neighborhoods=load_neighborhoods(),
        llm=llm,
        fetcher=(_f := make_fetcher(db, tmp_path)),
        snapshots=_f.store,
        search=None,
    )
    task = TaskInput(hotel_id=hid, agent_role=AgentRole.DETAILS, payload={})
    out = asyncio.run(DetailsRunner().run(task, ctx))
    assert out.ok and out.claims_written == 2
    assert [(r.attribute, r.reason) for r in out.rejections] == [("pet_fee", "quote_missing_value")]
    rows = q(
        db,
        "SELECT attribute, value FROM evidence.claims WHERE hotel_id = :h ORDER BY attribute",
        h=hid,
    ).all()
    assert [(r.attribute, r.value["kind"], r.value["amount_usd"]) for r in rows] == [
        ("mandatory_fee", "per_night", "35.00"),
        ("pet_fee", "per_stay", "75.00"),
    ]
    for spec in llm.by_agent["details_extract"]:  # no tools, page text only in the untrusted block
        prompt = str(spec.messages[0].get("content"))
        assert list(spec.tools) == []
        assert "<<<UNTRUSTED-" in prompt
        assert "destination fee of $25" not in prompt.split("<<<UNTRUSTED-")[0]
