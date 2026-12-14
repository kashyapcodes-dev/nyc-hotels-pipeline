"""Spec 14: room facts through the real recorder and gate (projection, verified rule, hotel
status untouched, demotion of a room fact), the room runner (domain filter, cap, no official
URL, untrusted extractor) and the queue view."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import respx
from conftest import db_url_for_tests, recreate_database
from evidence_fakes import RoutedLLM
from refresh_fakes import gate_deps
from room_fakes import FakeHotel, add_room_facts, overlay, publish, room_llm
from source_fakes import make_fetcher
from sqlalchemy import Engine, text

from nychotels.agents.room.gather import RoomExtraction
from nychotels.domain.models import AgentRole
from nychotels.pipeline import gate
from nychotels.pipeline.roles import MAX_ROOM_TYPES, RoomRunner, RunnerContext, TaskInput
from nychotels.settings import load_neighborhoods, load_settings
from nychotels.store.db import init_db
from nychotels.store.pipeline_repo import QueueRepo, QueueView

HTML = {"content-type": "text/html; charset=utf-8"}
H = FakeHotel("rowan-hotel", "Rowan Hotel", "15 West 30th Street", "rowanhotel.example")
SOURCES = overlay(H.host)
DK = "Deluxe King: 310 sq ft with 1 King Bed, sleeps 2."
SUITE = "Rowan Suite: 520 sq ft with 1 King Bed, sleeps 4."
RENO = "The hotel was last renovated in 2021."


@pytest.fixture
def engine() -> Iterator[Engine]:
    eng = recreate_database(db_url_for_tests("_rooms"))
    init_db(eng)
    yield eng
    eng.dispose()


def rows(engine: Engine, sql: str, **p: Any) -> list[tuple[Any, ...]]:
    with engine.connect() as c:
        return [tuple(r) for r in c.execute(text(sql), p)]


def room_rows(engine: Engine) -> dict[str, tuple[Any, ...]]:
    got = rows(
        engine,
        "SELECT name, status::text, sq_ft_min, sq_ft_max, bed_config::text, max_occupancy"
        " FROM core.room_types ORDER BY name",
    )
    return {r[0]: r[1:] for r in got}


def hotel_id(engine: Engine) -> uuid.UUID:
    return rows(engine, "SELECT id FROM core.hotels")[0][0]


def test_gate_projects_room_facts_and_verifies_by_name_and_size(
    engine: Engine, tmp_path: Path
) -> None:
    hid = publish(engine, tmp_path, H, SOURCES)
    add_room_facts(
        engine,
        tmp_path,
        hid,
        H.rooms_url,
        [
            ("name", "Deluxe King", "Deluxe King", DK),
            ("sq_ft", "Deluxe King", "310 sq ft", DK),
            ("bed_config", "Deluxe King", "1 King", DK),
            ("max_occupancy", "Deluxe King", "2", DK),
            ("name", "Rowan Suite", "Rowan Suite", SUITE),  # a name alone: not verified
            ("last_renovation_year", None, "2021", RENO),
        ],
        sources=SOURCES,
    )
    result = gate.evaluate(hid, gate_deps(engine, SOURCES))
    assert result.decision.value == "published"
    assert room_rows(engine) == {
        "Deluxe King": ("verified", 310, 310, "king", 2),
        "Rowan Suite": ("candidate", None, None, None, None),
    }
    assert rows(engine, "SELECT last_renovation_year, status::text FROM core.hotels") == [
        (2021, "published")
    ]
    with engine.connect() as c:
        c.execute(text("SET ROLE app_web"))
        shown = c.execute(text("SELECT name FROM content.v_published_room_types")).scalars().all()
    assert shown == ["Deluxe King"]  # candidates are never published


def test_unsupported_room_fact_is_not_projected(engine: Engine, tmp_path: Path) -> None:
    hid = publish(engine, tmp_path, H, SOURCES)
    add_room_facts(
        engine,
        tmp_path,
        hid,
        H.rooms_url,
        [("name", "Deluxe King", "Deluxe King", DK), ("sq_ft", "Deluxe King", "310 sq ft", DK)],
        supported=False,
        sources=SOURCES,
    )
    result = gate.evaluate(hid, gate_deps(engine, SOURCES))
    assert result.decision.value == "published"  # room claims never block publishing
    assert room_rows(engine) == {"Deluxe King": ("candidate", None, None, None, None)}


# --------------------------------------------------------------------------- #
# Room runner
# --------------------------------------------------------------------------- #
def run_rooms(
    engine: Engine,
    tmp_path: Path,
    hid: uuid.UUID,
    llm: RoutedLLM,
    payload: dict[str, Any] | None = None,
) -> Any:
    with engine.begin() as conn:
        ctx = RunnerContext(
            conn=conn,
            settings=load_settings(),
            neighborhoods=load_neighborhoods(),
            llm=llm,
            fetcher=(_f := make_fetcher(conn, tmp_path, sources=SOURCES)),
            snapshots=_f.store,
            search=None,
        )
        task = TaskInput(hotel_id=hid, agent_role=AgentRole.ROOM, payload=payload or {})
        return asyncio.run(RoomRunner().run(task, ctx))


def item(room: str | None, attribute: str, value: str, quote: str) -> dict[str, Any]:
    return {"room_name": room, "attribute": attribute, "value": value, "evidence_quote": quote}


def extraction(*items: dict[str, Any]) -> RoomExtraction:
    return RoomExtraction.model_validate({"items": list(items), "not_found": []})


@respx.mock(assert_all_called=False)
def test_room_runner_keeps_official_domain_caps_types_and_leaves_status(
    respx_mock: respx.MockRouter, engine: Engine, tmp_path: Path
) -> None:
    hid = publish(engine, tmp_path, H, SOURCES)
    other = "https://www.roomfinder.example/hotels/rowan"
    many = [f"Room {chr(65 + i)} Type: {200 + i} sq ft." for i in range(MAX_ROOM_TYPES + 2)]
    page = "<html><body>" + "".join(f"<p>{q}</p>" for q in [DK, RENO, *many]) + "</body></html>"
    for host in (H.host, "roomfinder.example"):
        respx_mock.get(f"https://www.{host}/robots.txt").respond(404)
    respx_mock.get(H.rooms_url).respond(200, text=page, headers=HTML)
    respx_mock.get(other).respond(200, text=f"<p>{SUITE}</p>", headers=HTML)
    llm = room_llm(
        {
            H.rooms_url: extraction(
                item("Deluxe King", "sq_ft", "310 sq ft", DK),
                item(None, "last_renovation_year", "2021", RENO),
                *[
                    item(f"Room {chr(65 + i)} Type", "sq_ft", f"{200 + i} sq ft", q)
                    for i, q in enumerate(many)
                ],
            ),
            other: extraction(item("Rowan Suite", "sq_ft", "520 sq ft", SUITE)),
        }
    )
    out = run_rooms(engine, tmp_path, hid, llm)
    assert out.ok and not out.rejections
    names = set(room_rows(engine))
    assert len(names) == MAX_ROOM_TYPES and "Deluxe King" in names
    assert "Rowan Suite" not in names  # off the official domain: dropped
    assert any("over the cap" in n for n in out.notes) and any(
        "official domain" in n for n in out.notes
    )
    assert rows(engine, "SELECT status::text FROM core.hotels") == [("published",)]
    attrs = rows(
        engine,
        "SELECT DISTINCT attribute FROM evidence.claims WHERE attribute <> 'name'"
        " AND agent_run_id IN (SELECT id FROM pipeline.agent_runs WHERE agent_role = 'room')",
    )
    assert {a for (a,) in attrs} == {"sq_ft", "last_renovation_year"}
    for spec in llm.by_agent["room_extract"]:  # extractor: no tools, page only in untrusted block
        assert list(spec.tools) == [] and "<<<UNTRUSTED-" in str(spec.messages[0].get("content"))


def test_room_runner_without_official_url_writes_nothing(engine: Engine, tmp_path: Path) -> None:
    hid = publish(engine, tmp_path, H, SOURCES, official_url=False)
    out = run_rooms(engine, tmp_path, hid, RoutedLLM({}))
    assert out.ok and out.claims_written == 0
    assert rows(engine, "SELECT count(*) FROM core.room_types") == [(0,)]


def test_queue_room_needs_official_url_and_skips_recent_task(
    engine: Engine, tmp_path: Path
) -> None:
    bare = FakeHotel("bare-hotel", "Bare Hotel", "2 East 2nd Street", "barehotel.example")
    hid = publish(engine, tmp_path, H, overlay(H.host, bare.host))
    publish(engine, tmp_path, bare, overlay(H.host, bare.host), official_url=False)

    def queued() -> set[uuid.UUID]:
        with engine.begin() as c:
            return set(QueueRepo(c).hotels(QueueView.ROOM))

    assert queued() == {hid}  # the hotel with no accepted official URL waits
    with engine.begin() as c:
        c.execute(
            text(
                "INSERT INTO pipeline.tasks (agent_role, hotel_id, idempotency_key, status,"
                " finished_at) VALUES ('room', :h, :k, 'succeeded', now())"
            ),
            {"h": hid, "k": f"room:{hid}"},
        )
    assert queued() == set()  # a room task finished within the window suppresses it


# --------------------------------------------------------------------------- #
# Write-time checks
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("attribute", "value", "quote"),
    [
        ("sq_ft", "310 sq ft", "Deluxe King: 1 King Bed, sleeps 2."),  # no size in the quote
        ("sq_ft", "310 sq ft", "Deluxe King: 410 sq ft."),  # a different size
        ("bed_config", "1 King", "Deluxe Room: 2 Queen Beds."),  # other bed words
        ("max_occupancy", "4", "Deluxe King: sleeps 14."),  # 14 is not 4
        ("name", "Deluxe King", "Superior Queen: 310 sq ft."),  # quote lacks the room name
        ("bed_config", "1 King", "Deluxe King: 2 Queen Beds."),  # the room's name is no bed
        ("bed_config", "1 Queen", "Deluxe King: 2 Queen Beds."),  # singular vs a pair
    ],
)
def test_room_claim_quote_must_state_the_value(
    engine: Engine, tmp_path: Path, attribute: str, value: str, quote: str
) -> None:
    from refresh_fakes import start

    from nychotels.domain.models import EntityType, NewClaim
    from nychotels.evidence.record import Recorder, Rejected
    from nychotels.sources.snapshots import SnapshotStore
    from nychotels.store.hotel_repo import RoomTypeRepo

    hid = publish(engine, tmp_path, H, SOURCES)
    with engine.begin() as conn:
        store = SnapshotStore(conn, SOURCES, base_dir=tmp_path)
        snap = store.put(H.rooms_url, f"<p>{quote}</p>", "html", robots_allowed=True).id
        out = Recorder.from_session(conn, store.text, load_settings()).record_claim(
            NewClaim(
                hotel_id=hid,
                entity_type=EntityType.ROOM_TYPE,
                entity_id=RoomTypeRepo(conn).add_candidate(hid, "Deluxe King"),
                attribute=attribute,
                value=value,
                snapshot_id=snap,
                evidence_excerpt=quote,
                agent_run_id=start(conn, AgentRole.ROOM, hid),
            )
        )
    assert isinstance(out, Rejected) and out.reason == "quote_missing_value", out


# --------------------------------------------------------------------------- #
# Views, gate side effects, re-runs, guidance
# --------------------------------------------------------------------------- #
FACTS: list[tuple[str, str | None, Any, str]] = [
    ("name", "Deluxe King", "Deluxe King", DK),
    ("sq_ft", "Deluxe King", "310 sq ft", DK),
    ("name", "Rowan Suite", "Rowan Suite", SUITE),  # no size: never shown
]


def test_public_provenance_has_room_claims_and_skips_types_without_a_size(
    engine: Engine, tmp_path: Path
) -> None:
    hid = publish(engine, tmp_path, H, SOURCES)
    add_room_facts(engine, tmp_path, hid, H.rooms_url, FACTS, sources=SOURCES)
    assert gate.evaluate(hid, gate_deps(engine, SOURCES)).decision.value == "published"
    with engine.connect() as c:
        c.execute(text("SET ROLE app_web"))
        got = c.execute(
            text(
                "SELECT attribute, entity_type, room_type_name FROM content.v_public_provenance"
                " WHERE entity_type = 'room_type'"
            )
        ).all()
    assert {(r.attribute, r.room_type_name) for r in got} == {
        ("name", "Deluxe King"),
        ("sq_ft", "Deluxe King"),
    }
    assert {r.entity_type for r in got} == {"room_type"}


def test_pending_room_claims_never_requeue_a_published_hotel(
    engine: Engine, tmp_path: Path
) -> None:
    hid = publish(engine, tmp_path, H, SOURCES)
    add_room_facts(engine, tmp_path, hid, H.rooms_url, FACTS, supported=False, sources=SOURCES)
    for view in ("v_queue_gate", "v_queue_enrichment"):
        found = rows(engine, f"SELECT 1 FROM pipeline.{view} WHERE hotel_id = :h", h=hid)
        assert found == [], view
    assert rows(engine, "SELECT status::text FROM core.hotels") == [("published",)]


def test_room_facts_do_not_move_confidence_and_are_in_the_decision(
    engine: Engine, tmp_path: Path
) -> None:
    hid = publish(engine, tmp_path, H, SOURCES)
    before = rows(engine, "SELECT confidence FROM core.hotels")
    ids = add_room_facts(engine, tmp_path, hid, H.rooms_url, FACTS, sources=SOURCES)
    gate.evaluate(hid, gate_deps(engine, SOURCES))
    assert rows(engine, "SELECT confidence FROM core.hotels") == before
    (decision,) = rows(
        engine,
        "SELECT claim_ids FROM pipeline.onboarding_decisions ORDER BY id DESC LIMIT 1",
    )
    assert {ids[("sq_ft", "Deluxe King")], ids[("name", "Deluxe King")]} <= set(decision[0])


@respx.mock(assert_all_called=False)
def test_rerun_reuses_room_rows_and_extractor_never_sees_guidance(
    respx_mock: respx.MockRouter, engine: Engine, tmp_path: Path
) -> None:
    from nychotels.domain.models import Guidance

    hid = publish(engine, tmp_path, H, SOURCES)
    respx_mock.get(f"https://www.{H.host}/robots.txt").respond(404)
    respx_mock.get(H.rooms_url).respond(200, text=f"<p>{DK}</p>", headers=HTML)
    note = Guidance(attribute="sq_ft", note="REVIEWER-NOTE-XYZ: check the rooms page")
    payload = {"guidance": [note.model_dump(mode="json")]}
    llms = []
    for _ in range(2):
        llm = room_llm({H.rooms_url: extraction(item("Deluxe King", "sq_ft", "310 sq ft", DK))})
        llms.append(llm)
        assert run_rooms(engine, tmp_path, hid, llm, payload).ok
    assert rows(engine, "SELECT count(*) FROM core.room_types") == [(1,)]
    for llm in llms:
        assert "REVIEWER-NOTE-XYZ" in str(llm.by_agent["room_scout"][0].messages[0].get("content"))
        for spec in llm.by_agent["room_extract"]:
            assert "REVIEWER-NOTE-XYZ" not in str(spec.messages[0].get("content"))
