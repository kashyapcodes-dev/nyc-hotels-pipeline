"""Review actions and the review web UI (spec 07), on a real database with real commits
(the gate runs in its own transaction). HTTP goes through FastAPI's TestClient; fetched
links through respx. No network, no API."""

from __future__ import annotations

import asyncio
import dataclasses
import re
import uuid
from collections.abc import Iterator, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import respx
from conftest import db_url_for_tests, recreate_database
from evidence_fakes import EDISON
from fastapi.testclient import TestClient
from harness_fakes import FakeLLM, final
from helpers import make_run
from source_fakes import make_fetcher
from sqlalchemy import Connection, Engine, event, text

from nychotels.domain.models import (
    AgentRole,
    ClaimStatus,
    EntityType,
    HotelStatus,
    NewClaim,
    PlaceKind,
    ReviewReason,
    ReviewStatus,
)
from nychotels.evidence.record import Recorder, Rejected
from nychotels.pipeline import gate, note_reader, review
from nychotels.pipeline.note_backfill import backfill_notes
from nychotels.pipeline.note_reader import NoteFact, NoteFacts
from nychotels.pipeline.review import ReviewDeps, ReviewError, ServeRefused, check_serve
from nychotels.pipeline.run_report import RunSummary
from nychotels.pipeline.taskqueue import payload
from nychotels.review_ui.app import CSRF_COOKIE, create_app
from nychotels.settings import load_neighborhoods, load_settings, load_sources
from nychotels.sources.neighborhoods import seed_neighborhoods
from nychotels.sources.snapshots import SnapshotStore
from nychotels.store.catalog_repo import NeighborhoodRepo
from nychotels.store.db import init_db
from nychotels.store.hotel_repo import HotelRepo, NearbyPlaceRepo
from nychotels.store.review_repo import ReviewClaim, ReviewItemRow

REVIEWER = "kp"
TAG = "agent_wrong_value"
GEO = {"lat": 40.75934, "lng": -73.98612}  # Hotel Edison, inside Midtown
HINT_OK = "https://www.timeout.com/newyork/hotel-edison"
HINT_PRIVATE = "https://intranet-test.com/edison"  # resolves to 10.0.0.5: refused


@pytest.fixture
def engine() -> Iterator[Engine]:
    eng = recreate_database(db_url_for_tests("_review"))
    init_db(eng)
    yield eng
    eng.dispose()


@pytest.fixture
def deps(engine: Engine, tmp_path: Path) -> ReviewDeps:
    return ReviewDeps(
        engine=engine,
        settings=load_settings(),
        sources=load_sources(),
        neighborhoods=load_neighborhoods(),
        reviewer_id=REVIEWER,
        snapshot_dir=tmp_path,
        fetcher=lambda conn: make_fetcher(conn, tmp_path),
    )


def local_client(app: Any) -> TestClient:
    """A browser on this machine: loopback client, loopback `Host`."""
    return TestClient(app, base_url="http://127.0.0.1:8001", client=("127.0.0.1", 50000))


@pytest.fixture
def client(deps: ReviewDeps) -> TestClient:
    return local_client(create_app(deps))


def rows(engine: Engine, sql: str, **params: Any) -> list[tuple[Any, ...]]:
    with engine.connect() as c:
        return [tuple(r) for r in c.execute(text(sql), params)]


def one(engine: Engine, sql: str, **params: Any) -> Any:
    with engine.begin() as c:  # commits: some callers insert
        return c.execute(text(sql), params).scalar_one()


def store(conn: Connection, tmp_path: Path) -> SnapshotStore:
    return SnapshotStore(conn, load_sources(), base_dir=tmp_path)


def _human(conn: Connection, s: SnapshotStore, hid: uuid.UUID, etype: EntityType,
           eid: uuid.UUID, attribute: str, value: Any) -> None:  # fmt: skip
    line = review.value_line(value)
    snap = s.put_human("setup", f"seeded by the test\n{line}\n")
    out = Recorder.from_session(conn, s.text, load_settings()).record_claim(
        NewClaim(
            hotel_id=hid,
            entity_type=etype,
            entity_id=eid,
            attribute=attribute,
            value=value,
            snapshot_id=snap.id,
            evidence_excerpt=line,
            asserted_by="setup",
        )
    )
    assert not isinstance(out, Rejected), out


def explorer_claim(
    conn: Connection, s: SnapshotStore, hid: uuid.UUID, attribute: str, value: str, body: str
) -> uuid.UUID:
    """One explorer claim quoting the whole (text) body of a page."""
    snap = s.put(f"https://claim-test.com/{uuid.uuid4()}", body, "text", robots_allowed=True)
    out = Recorder.from_session(conn, s.text, load_settings()).record_claim(
        NewClaim(
            hotel_id=hid,
            entity_type=EntityType.HOTEL,
            entity_id=hid,
            attribute=attribute,
            value=value,
            snapshot_id=snap.id,
            evidence_excerpt=body,
            agent_run_id=make_run(conn, AgentRole.EXPLORER.value, hid),
        )
    )
    assert not isinstance(out, Rejected), out
    return out.id


def hotel_missing_name(
    engine: Engine, tmp_path: Path, name_quote: str = "Welcome to Hotel Edison."
) -> tuple[uuid.UUID, uuid.UUID]:
    """Every required field accepted (seeded human claims) except `name`, which has one
    unverified explorer claim: the gate sends `name` to review."""
    with engine.begin() as conn:
        seed_neighborhoods(conn)
        hid = HotelRepo(conn).add_seeded(EDISON).id
        s = store(conn, tmp_path)
        hotel = EntityType.HOTEL
        _human(conn, s, hid, hotel, hid, "address_line1", "228 West 47th Street")
        _human(conn, s, hid, hotel, hid, "geo", GEO)
        hood = NeighborhoodRepo(conn).ids_by_slug()["midtown"]
        _human(conn, s, hid, hotel, hid, "neighborhood_id", hood)
        place = NearbyPlaceRepo(conn).add_candidate(hid, PlaceKind.SUBWAY_STATION, "49 St")
        _human(conn, s, hid, EntityType.NEARBY_PLACE, place, "walk_minutes", 3)
        _human(conn, s, hid, EntityType.NEARBY_PLACE, place, "lines", ["N", "Q", "R", "W"])
        claim = explorer_claim(conn, s, hid, "name", "Hotel Edison", name_quote)
    result = gate.evaluate(hid, deps_gate(engine))
    assert result.failing == ["name"], result
    return hid, claim


def deps_gate(engine: Engine) -> gate.GateDeps:
    return gate.GateDeps(
        engine=engine,
        scoring=load_settings().scoring,
        sources=load_sources(),
        neighborhoods=load_neighborhoods(),
    )


def open_item(engine: Engine, attribute: str) -> uuid.UUID:
    return one(
        engine,
        "SELECT id FROM pipeline.review_queue WHERE status = 'open' AND detail->>'attribute' = :a",
        a=attribute,
    )


def add_item(engine: Engine, hid: uuid.UUID, attribute: str) -> uuid.UUID:
    return one(
        engine,
        """INSERT INTO pipeline.review_queue (hotel_id, reason, detail)
           VALUES (:h, 'low_confidence', jsonb_build_object('attribute', CAST(:a AS text)))
           RETURNING id""",
        h=hid,
        a=attribute,
    )


def token(client: TestClient, path: str = "/") -> str:
    assert client.get(path).status_code == 200
    value = client.cookies.get(CSRF_COOKIE)
    assert value
    return value


def _item(reason: ReviewReason, **detail: Any) -> ReviewItemRow:
    return ReviewItemRow(
        id=uuid.uuid4(),
        hotel_id=uuid.uuid4(),
        hotel_slug="edison",
        hotel_name="Hotel Edison",
        hotel_status=HotelStatus.NEEDS_REVIEW,
        claim_id=None,
        task_id=None,
        reason=reason,
        detail={"attribute": "address_line1", **detail},
        status=ReviewStatus.OPEN,
        resolved_by=None,
        created_at=datetime.now(UTC),
    )


def _claim(value: str) -> ReviewClaim:
    return ReviewClaim(
        id=uuid.uuid4(),
        entity_type=EntityType.HOTEL,
        entity_id=uuid.uuid4(),
        attribute="address_line1",
        value=value,
        status=ClaimStatus.VERIFIED,
        confidence=0.88,
        domain="claim-test.com",
        trust_tier=2,
        url="https://claim-test.com/a",
        snapshot_id=1,
        excerpt=value,
        author_role=AgentRole.EXPLORER,
        asserted_by=None,
        trace_id=None,
    )


def test_summary_says_why_a_person_is_needed() -> None:
    low = _item(
        ReviewReason.LOW_CONFIDENCE,
        confidence=0.88,
        threshold=0.9,
        independent_sources=3,
        min_sources=2,
    )
    # the same address written two ways is one value
    same = [_claim("228 West 47th Street"), _claim("228 W 47th St")]
    assert review.summarize(low, same).startswith(
        "Sources agree, but confidence 0.88 is below the required 0.90."
    )
    differ = [_claim("228 West 47th Street"), _claim("230 West 47th Street")]
    assert review.summarize(low, differ).startswith("Sources disagree: 2 different values.")
    assert review.summarize(low, []).startswith("No live claim.")


# --------------------------------------------------------------------------- #
# approve / correct through the UI
# --------------------------------------------------------------------------- #
def empty_summary(**changes: Any) -> RunSummary:
    return RunSummary(
        pipeline_run_id=uuid.uuid4(), gathered=0, verified=0, published=0, needs_review=0,
        rejected=0, escalated=0, cost_usd=0.0,
    ).model_copy(update=changes)  # fmt: skip


@pytest.mark.parametrize(
    ("note", "shown"),
    [
        (None, "Places and airport times done."),
        ("2 published hotels need `hotels airports compute`", "Not done: 2 published hotels"),
    ],
)
def test_publishing_by_review_runs_the_free_steps(
    engine: Engine, deps: ReviewDeps, tmp_path: Path, note: str | None, shown: str
) -> None:
    hid, claim = hotel_missing_name(engine, tmp_path)
    asked: list[list[str]] = []

    async def after_publish(slugs: Sequence[str]) -> RunSummary:
        asked.append(list(slugs))
        return empty_summary(airports_note=note)

    wired = replace(deps, after_publish=after_publish)
    item = open_item(engine, "name")
    out = asyncio.run(review.approve(wired, item, claim, TAG))
    assert asked == [[one(engine, "SELECT slug FROM core.hotels WHERE id = :h", h=hid)]]
    assert shown in out.message and "Next `hotels run` adds: room, aspects, summary." in out.message


def test_a_failing_free_step_does_not_undo_the_review(
    engine: Engine, deps: ReviewDeps, tmp_path: Path
) -> None:
    hid, claim = hotel_missing_name(engine, tmp_path)

    async def after_publish(slugs: Sequence[str]) -> RunSummary:
        raise RuntimeError("boom")

    wired = replace(deps, after_publish=after_publish)
    out = asyncio.run(review.approve(wired, open_item(engine, "name"), claim, TAG))
    assert "Free steps failed (RuntimeError)" in out.message
    assert one(engine, "SELECT status::text FROM core.hotels WHERE id = :h", h=hid) == "published"


def test_approve_makes_a_human_claim_that_the_gate_publishes(
    engine: Engine, client: TestClient, tmp_path: Path
) -> None:
    hid, claim = hotel_missing_name(engine, tmp_path)
    item = open_item(engine, "name")
    listing = client.get("/")
    assert "Hotel Edison" in listing.text and "low_confidence" in listing.text

    csrf = token(client, f"/items/{item}")
    page = client.get(f"/items/{item}").text
    assert "Welcome to Hotel Edison." in page and "claim-test.com" in page
    assert "Not enough support: 1 of 2 required independent sources." in page
    res = client.post(
        f"/items/{item}/approve",
        data={"csrf_token": csrf, "claim_id": str(claim), "reason": TAG, "note": "lobby sign"},
    )
    assert res.status_code == 200 and "Gate: published" in res.text

    assert one(engine, "SELECT status::text FROM core.hotels WHERE id = :h", h=hid) == "published"
    assert rows(
        engine,
        """SELECT c.status::text, c.asserted_by, s.url, s.domain, s.source_type::text,
                  s.trust_tier, c.evidence_excerpt
             FROM evidence.claims c
             JOIN evidence.snapshots sn ON sn.id = c.snapshot_id
             JOIN evidence.sources s ON s.id = sn.source_id
            WHERE c.attribute = 'name' AND c.asserted_by IS NOT NULL""",
    ) == [
        ("accepted", REVIEWER, "reviewer:kp", "reviewer.local", "human", 1, 'value: "Hotel Edison"')
    ]
    assert rows(
        engine,
        "SELECT status::text, resolved_by, resolution_note FROM pipeline.review_queue "
        "WHERE id = :i",
        i=item,
    ) == [("approved", REVIEWER, "lobby sign")]
    # the public view marks the human-backed value; the explorer's claim is not
    assert rows(
        engine,
        "SELECT claim_status::text, role, confirmed_by_person FROM content.v_public_provenance "
        "WHERE kind = 'fact' AND attribute = 'name' ORDER BY 1",
    ) == [("accepted", "human", True), ("insufficient", "explorer", False)]


def test_resolving_twice_is_refused(engine: Engine, client: TestClient, tmp_path: Path) -> None:
    _, claim = hotel_missing_name(engine, tmp_path)
    item = open_item(engine, "name")
    csrf = token(client)
    form = {"csrf_token": csrf, "claim_id": str(claim), "reason": TAG}
    assert client.post(f"/items/{item}/approve", data=form).status_code == 200
    again = client.post(f"/items/{item}/approve", data=form)
    assert again.status_code == 400 and "already resolved" in again.text
    assert (
        one(engine, "SELECT count(*) FROM evidence.claims WHERE asserted_by = :r", r=REVIEWER) == 1
    )


def test_correct_requires_a_reason_and_validates_the_value(
    engine: Engine, deps: ReviewDeps, tmp_path: Path
) -> None:
    hid, _ = hotel_missing_name(engine, tmp_path)
    postal = add_item(engine, hid, "postal_code")
    with pytest.raises(ReviewError, match="reason is required"):
        asyncio.run(review.correct(deps, postal, "10036", "  "))
    with pytest.raises(ReviewError, match="invalid postal_code"):
        asyncio.run(review.correct(deps, postal, "ABCDE", TAG, "front desk"))
    out = asyncio.run(review.correct(deps, postal, "10036", TAG, "front desk"))
    assert out.failing == ["name"]  # the other item is still open
    assert rows(
        engine,
        "SELECT status::text, corrected_value, resolved_by FROM pipeline.review_queue "
        "WHERE id = :i",
        i=postal,
    ) == [("corrected", "10036", REVIEWER)]
    assert one(engine, "SELECT postal_code FROM core.hotels") == "10036"  # the gate projected it

    geo = add_item(engine, hid, "geo")
    with pytest.raises(ReviewError, match="computed by the system step"):
        asyncio.run(review.correct(deps, geo, '{"lat": 40.7, "lng": -73.9}', TAG, "map"))


def test_correcting_the_address_requeues_the_system_step(
    engine: Engine, deps: ReviewDeps, tmp_path: Path
) -> None:
    hid, _ = hotel_missing_name(engine, tmp_path)
    item = add_item(engine, hid, "address_line1")
    out = asyncio.run(review.correct(deps, item, "230 W 47th St", TAG, "checked the facade"))
    assert out.requeued is AgentRole.SYSTEM and "hotels run" in out.message
    assert out.decision is None and "published" not in out.message  # no inline gate
    assert rows(engine, "SELECT agent_role::text, status::text, payload FROM pipeline.tasks") == [
        ("system", "queued", {})
    ]
    assert one(engine, "SELECT status::text FROM core.hotels") == "enriching"
    # the reviewer's geo, neighborhood and subway facts were for the old address
    assert rows(engine, LIVE_HUMAN) == [("address_line1",), ("address_line1",)]


def test_confirming_the_same_address_keeps_the_system_facts(
    engine: Engine, deps: ReviewDeps, tmp_path: Path
) -> None:
    hid, _ = hotel_missing_name(engine, tmp_path)
    item = add_item(engine, hid, "address_line1")
    out = asyncio.run(
        review.correct(deps, item, "228 W 47th St", TAG, "same street, official site says so")
    )
    assert out.requeued is None  # nothing to recompute: geo and subway were for this address
    assert rows(engine, "SELECT agent_role::text FROM pipeline.tasks") == []
    assert ("geo",) in rows(engine, LIVE_HUMAN)


NOTE = "https://www.hoteledison.example/ is the official url for this hotel"


def noted_deps(deps: ReviewDeps, *facts: NoteFact) -> ReviewDeps:
    return dataclasses.replace(deps, llm=FakeLLM([final(NoteFacts(facts=list(facts)))]))


def test_a_stated_official_url_becomes_a_human_claim(
    engine: Engine, deps: ReviewDeps, tmp_path: Path
) -> None:
    _, claim = hotel_missing_name(engine, tmp_path)
    item = open_item(engine, "name")
    url = "https://www.hoteledison.example/"
    fact = NoteFact(attribute="official_url", value=url, quote=NOTE[: len(url)])
    approve = asyncio.run(review.approve(deps, item, claim, TAG, NOTE))
    out = asyncio.run(review.apply_note(noted_deps(deps, fact), item, NOTE, approve))
    assert "Note read: added official_url" in out.message
    assert rows(
        engine,
        "SELECT value, asserted_by FROM evidence.claims WHERE attribute = 'official_url'",
    ) == [(url, REVIEWER)]
    assert one(engine, "SELECT status::text FROM core.hotels") == "published"  # gate re-ran


def test_backfill_reads_past_notes_once(engine: Engine, deps: ReviewDeps, tmp_path: Path) -> None:
    _, claim = hotel_missing_name(engine, tmp_path)
    asyncio.run(
        review.approve(deps, open_item(engine, "name"), claim, TAG, NOTE)
    )  # plain: no reader yet
    url = "https://www.hoteledison.example/"
    fact = NoteFact(attribute="official_url", value=url, quote=NOTE[: len(url)])
    reader = dataclasses.replace(deps, llm=FakeLLM(lambda _: final(NoteFacts(facts=[fact]))))
    first = asyncio.run(backfill_notes(reader))
    assert (first.notes_read, first.notes_with_facts) == (1, 1)
    count = "SELECT count(*) FROM evidence.claims WHERE attribute = 'official_url'"
    assert one(engine, count) == 1
    asyncio.run(backfill_notes(reader))
    assert one(engine, count) == 1  # a second pass dedupes to the same claim


def test_a_fact_the_note_does_not_contain_is_dropped(
    engine: Engine, deps: ReviewDeps, tmp_path: Path
) -> None:
    _, claim = hotel_missing_name(engine, tmp_path)
    item = open_item(engine, "name")
    invented = NoteFact(
        attribute="official_url", value="https://evil.example/", quote="the official url is evil"
    )
    approve = asyncio.run(review.approve(deps, item, claim, TAG, NOTE))
    out = asyncio.run(review.apply_note(noted_deps(deps, invented), item, NOTE, approve))
    assert out == approve
    assert rows(engine, "SELECT 1 FROM evidence.claims WHERE attribute = 'official_url'") == []


def test_note_reader_checks() -> None:
    url = NoteFact(attribute="official_url", value="https://a.example/", quote="https://a.example/")
    two = [url, url.model_copy(update={"value": "https://b.example/"})]
    note = "https://a.example/  is   it"
    assert [f.attribute for f in note_reader.check(note, NoteFacts(facts=[url]))] == [
        "official_url"
    ]
    assert note_reader.check(note, NoteFacts(facts=[url]), skip=["official_url"]) == []
    assert note_reader.check(note, NoteFacts(facts=two)) == []  # two values: unsure, keep none
    bad_zip = NoteFact(attribute="postal_code", value="12", quote="is")
    assert note_reader.check(note, NoteFacts(facts=[bad_zip])) == []


LIVE_HUMAN = """SELECT attribute FROM evidence.claims
                 WHERE asserted_by IS NOT NULL AND status NOT IN ('rejected', 'superseded')
                 ORDER BY attribute"""


def test_approving_an_address_candidate_requeues_the_system_step(
    engine: Engine, deps: ReviewDeps, tmp_path: Path
) -> None:
    hid, _ = hotel_missing_name(engine, tmp_path)
    with engine.begin() as conn:
        claim = explorer_claim(
            conn, store(conn, tmp_path), hid, "address_line1", "230 W 47th St", "230 W 47th St"
        )
    item = add_item(engine, hid, "address_line1")
    out = asyncio.run(review.approve(deps, item, claim, TAG))
    assert out.requeued is AgentRole.SYSTEM and out.decision is None
    assert rows(engine, "SELECT agent_role::text FROM pipeline.tasks") == [("system",)]
    assert ("geo",) not in rows(engine, LIVE_HUMAN)


def test_injected_script_in_an_excerpt_is_escaped(
    engine: Engine, client: TestClient, tmp_path: Path
) -> None:
    evil = "Hotel Edison <script>alert('x')</script> Times Square"
    hotel_missing_name(engine, tmp_path, name_quote=evil)
    page = client.get(f"/items/{open_item(engine, 'name')}").text
    assert "<script>alert" not in page
    assert "&lt;script&gt;alert(&#39;x&#39;)&lt;/script&gt;" in page


def test_state_changes_need_the_csrf_token(
    engine: Engine, client: TestClient, tmp_path: Path
) -> None:
    _, claim = hotel_missing_name(engine, tmp_path)
    item = open_item(engine, "name")
    form = {"claim_id": str(claim)}
    assert client.post(f"/items/{item}/approve", data=form).status_code == 403  # no cookie
    real = token(client)
    assert client.post(f"/items/{item}/approve", data=form).status_code == 403  # no field
    forged = "abc." + "0" * 64
    client.cookies.set(CSRF_COOKIE, forged)
    bad = {**form, "csrf_token": forged}
    assert client.post(f"/items/{item}/approve", data=bad).status_code == 403  # bad signature
    client.cookies.set(CSRF_COOKIE, real)
    # validly signed, but not this browser's cookie
    mismatch = {**form, "csrf_token": token(local_client(client.app), "/")}
    assert client.post(f"/items/{item}/approve", data=mismatch).status_code == 403
    assert one(engine, "SELECT status::text FROM pipeline.review_queue WHERE id = :i", i=item) == (
        "open"
    )


def test_requests_need_a_loopback_client_and_host(deps: ReviewDeps) -> None:
    app = create_app(deps)
    assert local_client(app).get("/").status_code == 200
    v6 = TestClient(app, base_url="http://[::1]:8001", client=("::1", 50000))
    assert v6.get("/").status_code == 200
    assert local_client(app).get("/", headers={"host": "localhost:8001"}).status_code == 200
    # DNS rebinding: a loopback client, but the page's own host name
    assert local_client(app).get("/", headers={"host": "evil.example"}).status_code == 403
    assert local_client(app).get("/", headers={"host": "127.0.0.1.evil.example"}).status_code == 403
    # a server bound wider by hand: the client is on the network
    lan = TestClient(app, base_url="http://127.0.0.1:8001", client=("192.168.1.20", 50000))
    assert lan.get("/").status_code == 403


def test_serve_refuses_a_non_loopback_host_or_a_missing_reviewer() -> None:
    check_serve("127.0.0.1", "kp")
    check_serve("::1", "kp")
    for host in ("0.0.0.0", "10.0.0.2", "localhost"):
        with pytest.raises(ServeRefused, match="loopback only"):
            check_serve(host, "kp")
    for reviewer in (None, "", "  "):
        with pytest.raises(ServeRefused, match="REVIEWER_ID"):
            check_serve("127.0.0.1", reviewer)


# --------------------------------------------------------------------------- #
# research again, hints, reject, retry
# --------------------------------------------------------------------------- #
@respx.mock(assert_all_called=False)
def test_research_again_saves_the_hint_and_later_tasks_carry_it(
    respx_mock: respx.MockRouter, engine: Engine, deps: ReviewDeps, tmp_path: Path
) -> None:
    respx_mock.get("https://www.timeout.com/robots.txt").respond(404)
    respx_mock.get(HINT_OK).respond(200, text="<p>Hotel Edison</p>", headers={"content-type": "text/html"})  # fmt: skip
    hid, _ = hotel_missing_name(engine, tmp_path)
    item = open_item(engine, "name")

    out = asyncio.run(
        review.research_again(
            deps, item, "check the lobby sign", [HINT_OK, HINT_PRIVATE], reason=TAG
        )
    )
    assert out.requeued is AgentRole.VERIFIER
    assert len(out.refused_links) == 1 and HINT_PRIVATE in out.refused_links[0]
    hint = {"attribute": "name", "note": "check the lobby sign", "urls": [HINT_OK]}
    assert rows(engine, "SELECT agent_role::text, payload FROM pipeline.tasks") == [
        ("verifier", {"recheck": True, "guidance": [hint]})
    ]
    assert one(engine, "SELECT status::text FROM pipeline.review_queue WHERE id = :i", i=item) == (
        "open"
    )
    # the link was fetched now (no run), so the scout finds it cached
    assert (
        one(
            engine,
            "SELECT count(*) FROM evidence.snapshots sn JOIN evidence.sources s ON s.id = sn.source_id "
            "WHERE s.url = :u AND sn.fetched_by_run_id IS NULL",
            u=HINT_OK,
        )
        == 1
    )

    with engine.connect() as conn:
        row = HotelRepo(conn).get(hid)
        assert payload(conn, row, AgentRole.EXPLORER)["guidance"] == [hint]
        assert "guidance" not in payload(conn, row, AgentRole.SYSTEM)
    hint_id = one(engine, "SELECT id FROM pipeline.research_hints")
    asyncio.run(review.deactivate_hint(deps, hint_id, item))
    with engine.connect() as conn:
        assert payload(conn, HotelRepo(conn).get(hid), AgentRole.VERIFIER)["guidance"] == []
    with pytest.raises(ReviewError):
        asyncio.run(review.deactivate_hint(deps, hint_id, item))


def test_research_again_without_a_live_claim_requeues_the_explorer(
    engine: Engine, deps: ReviewDeps, tmp_path: Path
) -> None:
    hid, _ = hotel_missing_name(engine, tmp_path)
    item = add_item(engine, hid, "official_url")  # no claim at all
    with pytest.raises(ReviewError, match="note is required"):
        asyncio.run(review.research_again(deps, item, "", reason=TAG))
    out = asyncio.run(review.research_again(deps, item, "try the brand site", [], reason=TAG))
    assert out.requeued is AgentRole.EXPLORER and "every explorer field" in out.message
    assert rows(engine, "SELECT attribute, urls FROM pipeline.research_hints") == [
        ("official_url", [])
    ]


@pytest.mark.parametrize("live_claim", [True, False])
def test_research_again_on_a_system_field_requeues_the_system_step(
    engine: Engine, deps: ReviewDeps, tmp_path: Path, live_claim: bool
) -> None:
    hid, _ = hotel_missing_name(engine, tmp_path)
    if not live_claim:
        one(engine, "UPDATE evidence.claims SET status = 'superseded' WHERE attribute = 'geo' "
                    "RETURNING 1")  # fmt: skip
    item = add_item(engine, hid, "geo")
    out = asyncio.run(review.research_again(deps, item, "geocoder missed it", reason=TAG))
    assert out.requeued is AgentRole.SYSTEM and "reads no hints" in out.message
    assert rows(engine, "SELECT agent_role::text FROM pipeline.tasks") == [("system",)]


def test_reject_hotel_closes_every_open_item(
    engine: Engine, deps: ReviewDeps, tmp_path: Path
) -> None:
    hid, _ = hotel_missing_name(engine, tmp_path)
    add_item(engine, hid, "postal_code")
    item = open_item(engine, "name")
    with pytest.raises(ReviewError, match="reason is required"):
        asyncio.run(review.reject_hotel(deps, item, ""))
    asyncio.run(
        review.research_again(deps, item, "look again", reason=TAG)
    )  # a queued verifier task
    out = asyncio.run(review.reject_hotel(deps, item, TAG, "closed permanently"))
    assert "1 queued task(s) dropped" in out.message
    assert one(engine, "SELECT status::text FROM core.hotels") == "rejected"
    assert rows(engine, "SELECT DISTINCT status::text, resolved_by FROM pipeline.review_queue") == [
        ("rejected", REVIEWER)
    ]
    assert rows(engine, "SELECT id FROM pipeline.tasks") == []
    with engine.connect() as conn:
        assert HotelRepo(conn).workable() == []


def test_reject_works_as_the_pipeline_role(
    engine: Engine, deps: ReviewDeps, tmp_path: Path
) -> None:
    hotel_missing_name(engine, tmp_path)
    item = open_item(engine, "name")
    asyncio.run(review.research_again(deps, item, "look again", reason=TAG))  # leaves a queued task

    def as_pipeline(conn: Connection) -> None:
        conn.exec_driver_sql("SET LOCAL ROLE app_pipeline")

    event.listen(engine, "begin", as_pipeline)
    asyncio.run(review.reject_hotel(deps, item, TAG, "closed"))
    event.remove(engine, "begin", as_pipeline)
    assert one(engine, "SELECT count(*) FROM pipeline.tasks") == 0


def test_reject_is_refused_while_a_task_runs(
    engine: Engine, deps: ReviewDeps, tmp_path: Path
) -> None:
    hid, _ = hotel_missing_name(engine, tmp_path)
    item = open_item(engine, "name")
    asyncio.run(review.research_again(deps, item, "look again", reason=TAG))
    one(engine, "UPDATE pipeline.tasks SET status = 'running' RETURNING 1")
    with pytest.raises(ReviewError, match="working on this hotel"):
        asyncio.run(review.reject_hotel(deps, item, TAG, "closed permanently"))
    assert one(engine, "SELECT status::text FROM core.hotels WHERE id = :h", h=hid) != "rejected"


def test_retry_requeues_an_escalated_task(engine: Engine, deps: ReviewDeps) -> None:
    with engine.begin() as conn:
        hid = HotelRepo(conn).add_seeded(EDISON).id
    item = one(
        engine,
        """INSERT INTO pipeline.review_queue (hotel_id, reason, detail)
           VALUES (:h, 'max_retries', '{"agent_role": "verifier", "attempts": 3}')
           RETURNING id""",
        h=hid,
    )
    out = asyncio.run(review.retry_task(deps, item))
    assert out.requeued is AgentRole.VERIFIER
    assert rows(
        engine, "SELECT status::text, resolution_note, resolved_by FROM pipeline.review_queue"
    ) == [("approved", "retried", REVIEWER)]
    assert rows(engine, "SELECT agent_role::text FROM pipeline.tasks") == [("verifier",)]
    listing = local_client(create_app(deps)).get("/").text
    assert "Nothing to review" in listing  # resolved items leave the list


def test_researching_badge_while_a_task_is_live(
    engine: Engine, client: TestClient, deps: ReviewDeps, tmp_path: Path
) -> None:
    _, _ = hotel_missing_name(engine, tmp_path)
    assert "researching</span>" not in client.get("/").text
    asyncio.run(review.research_again(deps, open_item(engine, "name"), "look again", reason=TAG))
    assert re.search(r"researching</span>", client.get("/").text)


# --------------------------------------------------------------------------- #
# official website: review items, the top section, and promotion rechecks
# --------------------------------------------------------------------------- #
OWN = "moxy-test.com"
OTHER = EDISON.model_copy(update={"name": "Moxy Test Hotel", "address": "1 Test Way, New York"})
OTHER_GEO = {"lat": 40.7600, "lng": -73.9850}


def staged_hotel(
    engine: Engine,
    tmp_path: Path,
    seed: Any,
    geo: dict[str, float],
    *,
    url_claim: bool,
) -> uuid.UUID:
    """A hotel whose `name` is claimed on OWN (tier 3 until OWN is promoted) and supported by
    one other page (tier 3): 0.75, under the 0.90 bar, so the gate sends `name` to review.
    Everything else is a human claim. With `url_claim`, an explorer also claims the URL."""
    with engine.begin() as conn:
        seed_neighborhoods(conn)
        hid = HotelRepo(conn).add_seeded(seed).id
        s = store(conn, tmp_path)
        hotel = EntityType.HOTEL
        _human(conn, s, hid, hotel, hid, "address_line1", "228 West 47th Street")
        _human(conn, s, hid, hotel, hid, "geo", geo)
        hood = NeighborhoodRepo(conn).ids_by_slug()["midtown"]
        _human(conn, s, hid, hotel, hid, "neighborhood_id", hood)
        place = NearbyPlaceRepo(conn).add_candidate(hid, PlaceKind.SUBWAY_STATION, "49 St")
        _human(conn, s, hid, EntityType.NEARBY_PLACE, place, "walk_minutes", 3)
        _human(conn, s, hid, EntityType.NEARBY_PLACE, place, "lines", ["N", "Q", "R", "W"])

        body = f"Welcome to {seed.name}. Website {OWN}"
        own = s.put(f"https://www.{OWN}/{hid}", body, "text", robots_allowed=True)
        recorder = Recorder.from_session(conn, s.text, load_settings())
        run = make_run(conn, AgentRole.EXPLORER.value, hid)

        def claim(attribute: str, value: str, quote: str) -> uuid.UUID:
            out = recorder.record_claim(
                NewClaim(
                    hotel_id=hid,
                    entity_type=hotel,
                    entity_id=hid,
                    attribute=attribute,
                    value=value,
                    snapshot_id=own.id,
                    evidence_excerpt=quote,
                    agent_run_id=run,
                )
            )
            assert not isinstance(out, Rejected), out
            return out.id

        name = claim("name", seed.name, f"Welcome to {seed.name}.")
        if url_claim:
            claim("official_url", f"https://www.{OWN}", f"Website {OWN}")
        support = s.put(
            f"https://other-test.com/{hid}", f"{seed.name} is a hotel.", "text", robots_allowed=True
        )
        verdict = recorder.record_check(
            name,
            make_run(conn, AgentRole.VERIFIER.value, hid),
            seed.name,
            f"{seed.name} is a hotel.",
            support.id,
            "seen elsewhere",
        )
        assert verdict.value == "supports"
    result = gate.evaluate(hid, deps_gate(engine))
    assert result.failing == ["name"], result  # the missing URL is not one of the failures
    return hid


def tier_of_own_domain(engine: Engine) -> int:
    return one(engine, "SELECT min(trust_tier) FROM evidence.sources WHERE domain = :d", d=OWN)


def test_official_url_approval_promotes_the_domain_and_rescores_the_hotel(
    engine: Engine, deps: ReviewDeps, tmp_path: Path
) -> None:
    hid = staged_hotel(engine, tmp_path, EDISON, GEO, url_claim=True)
    assert tier_of_own_domain(engine) == 3
    assert one(engine, "SELECT status::text FROM core.hotels") == "needs_review"
    name_item, url_item = open_item(engine, "name"), open_item(engine, "official_url")
    assert one(
        engine, "SELECT reason::text FROM pipeline.review_queue WHERE id = :i", i=url_item
    ) == ("low_confidence")
    with engine.connect() as conn:
        claim = review.view(conn, url_item).claims[0].id

    out = asyncio.run(review.approve(deps, url_item, claim, TAG, "the hotel's own site"))

    assert out.decision is not None and out.decision.value == "published" and not out.regated
    assert tier_of_own_domain(engine) == 1
    assert one(engine, "SELECT official_url FROM core.hotels WHERE id = :h", h=hid) == (
        f"https://www.{OWN}"
    )
    # the name claim, its source now tier 1, passes without a person touching it
    assert rows(
        engine,
        "SELECT status::text, resolved_by FROM pipeline.review_queue WHERE id = :i",
        i=name_item,
    ) == [("approved", "gate")]
    assert rows(
        engine,
        "SELECT status::text FROM evidence.claims WHERE attribute = 'name'",
    ) == [("accepted",)]


def test_promotion_regates_the_other_hotels_citing_the_domain(
    engine: Engine, deps: ReviewDeps, tmp_path: Path
) -> None:
    first = staged_hotel(engine, tmp_path, EDISON, GEO, url_claim=True)
    other = staged_hotel(engine, tmp_path, OTHER, OTHER_GEO, url_claim=False)
    other_item = open_item_of(engine, other, "name")
    url_item = open_item_of(engine, first, "official_url")  # only it has a URL claim
    with engine.connect() as conn:
        claim = review.view(conn, url_item).claims[0].id

    out = asyncio.run(review.approve(deps, url_item, claim, TAG))

    assert [(r.slug, r.decision.value) for r in out.regated] == [("moxy-test-hotel", "published")]
    assert "moxy-test-hotel (published)" in out.message
    assert one(engine, "SELECT status::text FROM core.hotels WHERE id = :h", h=other) == "published"
    assert rows(
        engine,
        "SELECT status::text, resolved_by FROM pipeline.review_queue WHERE id = :i",
        i=other_item,
    ) == [("approved", "gate")]
    # nothing was requeued: re-gating is code only
    assert rows(engine, "SELECT id FROM pipeline.tasks") == []


def test_a_rejected_hotel_is_not_regated(engine: Engine, deps: ReviewDeps, tmp_path: Path) -> None:
    first = staged_hotel(engine, tmp_path, EDISON, GEO, url_claim=True)
    other = staged_hotel(engine, tmp_path, OTHER, OTHER_GEO, url_claim=False)
    with engine.begin() as conn:
        HotelRepo(conn).reject(other)
    url_item = open_item_of(engine, first, "official_url")
    with engine.connect() as conn:
        claim = review.view(conn, url_item).claims[0].id
    assert asyncio.run(review.approve(deps, url_item, claim, TAG)).regated == []


def open_item_of(engine: Engine, hid: uuid.UUID, attribute: str) -> uuid.UUID:
    return one(
        engine,
        "SELECT id FROM pipeline.review_queue WHERE status = 'open' AND hotel_id = :h "
        "AND detail->>'attribute' = :a",
        h=hid,
        a=attribute,
    )


def test_official_website_section_comes_first_and_is_not_repeated(
    engine: Engine, client: TestClient, tmp_path: Path
) -> None:
    staged_hotel(engine, tmp_path, EDISON, GEO, url_claim=True)
    html = client.get("/").text
    section, main = html.index("Official website (1)"), html.index("Open review items (1)")
    url_row, name_row = html.index("official_url"), html.index(">name<")
    assert section < url_row < main < name_row
    assert html.count("official_url") == 1  # not repeated in the main list


def test_a_missing_item_offers_correct_not_approve(
    engine: Engine, deps: ReviewDeps, client: TestClient, tmp_path: Path
) -> None:
    hid = staged_hotel(engine, tmp_path, EDISON, GEO, url_claim=False)
    item = open_item(engine, "official_url")
    assert rows(
        engine,
        "SELECT reason::text, claim_id IS NULL FROM pipeline.review_queue WHERE id = :i",
        i=item,
    ) == [("missing", True)]

    page = client.get(f"/items/{item}").text
    assert f"/items/{item}/correct" in page and f"/items/{item}/research" in page
    assert f"/items/{item}/reject" in page and "/approve" not in page
    assert "No website claim yet" in page
    with pytest.raises(ReviewError, match="nothing to approve"):
        asyncio.run(review.approve(deps, item, uuid.uuid4(), TAG))

    csrf = token(client, f"/items/{item}")
    res = client.post(
        f"/items/{item}/correct",
        data={
            "csrf_token": csrf,
            "value": f"https://www.{OWN}",
            "reason": TAG,
            "note": "found on the brand page",
        },
    )
    assert res.status_code == 200 and "Gate: published" in res.text
    assert one(engine, "SELECT status::text FROM core.hotels WHERE id = :h", h=hid) == "published"
    assert tier_of_own_domain(engine) == 1


# --------------------------------------------------------------------------- #
# audit trail (spec 12)
# --------------------------------------------------------------------------- #
def test_reason_tag_is_required_server_side_for_the_four_actions(
    engine: Engine, deps: ReviewDeps, client: TestClient, tmp_path: Path
) -> None:
    hid, claim = hotel_missing_name(engine, tmp_path)
    name = open_item(engine, "name")
    postal = add_item(engine, hid, "postal_code")
    for bad in ("", "  ", "because"):
        with pytest.raises(ReviewError, match="reason is required"):
            asyncio.run(review.approve(deps, name, claim, bad))
        with pytest.raises(ReviewError, match="reason is required"):
            asyncio.run(review.correct(deps, postal, "10036", bad))
        with pytest.raises(ReviewError, match="reason is required"):
            asyncio.run(review.research_again(deps, name, "again", reason=bad))
        with pytest.raises(ReviewError, match="reason is required"):
            asyncio.run(review.reject_hotel(deps, name, bad))
    csrf = token(client, f"/items/{name}")
    res = client.post(
        f"/items/{name}/approve", data={"csrf_token": csrf, "claim_id": str(claim), "reason": "x"}
    )
    assert res.status_code == 400 and "reason is required" in res.text
    assert one(engine, "SELECT count(*) FROM audit.review_events") == 0
    assert (
        one(engine, "SELECT status::text FROM pipeline.review_queue WHERE id = :i", i=name)
        == "open"
    )


def test_actions_write_review_events_and_claim_events(
    engine: Engine, deps: ReviewDeps, client: TestClient, tmp_path: Path
) -> None:
    hid, claim = hotel_missing_name(engine, tmp_path)
    postal = add_item(engine, hid, "postal_code")
    # correct: a typed value; no agent claim on the field -> agent_missing; note optional
    asyncio.run(review.correct(deps, postal, "10036", "not_found_online"))
    ev = rows(
        engine,
        "SELECT action, attribute, reason_tag, auto_class, note, actor, human_value, backfilled,"
        " human_claim_id IS NOT NULL FROM audit.review_events WHERE review_queue_id = :i",
        i=postal,
    )
    assert ev == [
        ("correct", "postal_code", "not_found_online", "agent_missing", None, REVIEWER, "10036",
         False, True)
    ]  # fmt: skip
    # the human claim and the gate's decision on it are in claim_events, with their actors
    actors = rows(
        engine,
        "SELECT actor, new_status::text, decision_id IS NOT NULL FROM audit.claim_events e"
        " JOIN evidence.claims c ON c.id = e.claim_id WHERE c.attribute = 'postal_code'"
        " ORDER BY e.id",
    )
    assert actors[0] == (REVIEWER, "pending", False)
    assert actors[-1] == ("gate", "accepted", True)

    # approve: restates the agent claim; rejected_claim_ids lists the other live claims
    name = open_item(engine, "name")
    asyncio.run(
        review.approve(deps, name, claim, "agent_right_insufficient_sources", "checked the site")
    )
    got = rows(
        engine,
        "SELECT action, chosen_claim_id, reason_tag, note, auto_class, rejected_claim_ids"
        " FROM audit.review_events WHERE review_queue_id = :i",
        i=name,
    )
    assert got == [
        ("approve", claim, "agent_right_insufficient_sources", "checked the site", None, [])
    ]


def test_reject_event_lists_the_other_items_it_closed(
    engine: Engine, deps: ReviewDeps, tmp_path: Path
) -> None:
    hid, _ = hotel_missing_name(engine, tmp_path)
    extra = add_item(engine, hid, "postal_code")
    item = open_item(engine, "name")
    asyncio.run(review.reject_hotel(deps, item, "other"))
    ((action, tag, note, closed),) = rows(
        engine, "SELECT action, reason_tag, note, closed_item_ids FROM audit.review_events"
    )
    others = {
        r[0] for r in rows(engine, "SELECT id FROM pipeline.review_queue WHERE id <> :i", i=item)
    }
    assert (action, tag, note) == ("reject_hotel", "other", None)
    assert extra in closed and item not in closed and set(closed) == others


def test_view_and_resolution_times(
    engine: Engine, deps: ReviewDeps, client: TestClient, tmp_path: Path
) -> None:
    _, claim = hotel_missing_name(engine, tmp_path)
    item = open_item(engine, "name")
    client.get(f"/items/{item}")
    first = one(engine, "SELECT min(viewed_at) FROM audit.review_views")
    client.get(f"/items/{item}")
    assert one(engine, "SELECT count(*) FROM audit.review_views") == 2
    assert rows(engine, "SELECT actor FROM audit.review_views")[0] == (REVIEWER,)
    assert client.get(f"/items/{uuid.uuid4()}").status_code == 404
    assert one(engine, "SELECT count(*) FROM audit.review_views") == 2  # no row for a missing item
    asyncio.run(review.approve(deps, item, claim, TAG))
    viewed, resolved, queued = rows(
        engine,
        "SELECT e.first_viewed_at, e.resolved_at, q.resolved_at FROM audit.review_events e"
        " JOIN pipeline.review_queue q ON q.id = e.review_queue_id",
    )[0]
    assert viewed == first and viewed <= resolved
    assert resolved == queued


def test_csrf_is_checked_before_form_validation(client: TestClient) -> None:
    """No token and no claim_id: 403 (the guard runs first), not 422."""
    r = client.post(f"/items/{uuid.uuid4()}/approve", data={})
    assert r.status_code == 403
