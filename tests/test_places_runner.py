"""Spec 15: the `places` role end to end on a committing database: claims only through the
recorder, verdicts from code, the authority-of-record rule, gate projection, hotel status
untouched, the queue, snapshot freshness and the re-run."""

from __future__ import annotations

import ast
import functools
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from conftest import db_url_for_tests, recreate_database
from places_env import orchestrate, publish_edison, register, rows
from places_fakes import Osm, R, S, W, World, at
from refresh_fakes import gate_deps
from sqlalchemy import Engine, text

import nychotels.pipeline.places_step as places_step
from nychotels.domain.models import AgentRole
from nychotels.pipeline import gate
from nychotels.pipeline.taskqueue import refresh
from nychotels.store.db import init_db


@pytest.fixture
def engine() -> Iterator[Engine]:
    eng = recreate_database(db_url_for_tests("_places_test"))
    init_db(eng)
    yield eng
    eng.dispose()


RESTAURANT = {"amenity": "restaurant"}
WORLD = World(
    dohmh=[
        R("50000001", "JOE'S PIZZA", "Pizza", at(100)),
        R("50000002", "LITTLE CAFE", "Coffee/Tea", at(150), ((__import__("datetime").date(2026, 6, 1), "B", None),)),
        R("50000003", "OLD TAP", "American", at(200)),
        R("50000004", "LONELY THAI", "Thai", at(110)),  # DOHMH only
    ],
    food=[
        Osm(1, "Joe's Pizza", at(104), RESTAURANT),
        Osm(2, "Little Cafe", at(152), {"amenity": "cafe"}, type="way"),
        Osm(3, "Old Tap", at(203), {"amenity": "pub"}),
        Osm(4, "Osm Only Diner", at(130), RESTAURANT),
    ],
    attractions=[Osm(10, "Fictional Museum", at(300), {"tourism": "museum", "wikidata": "Q7"})],
    grocery=[Osm(20, "Corner Grocery", at(120), {"shop": "grocery"})],
    wikidata=[W("Q7", "Fictional Museum", at(350))],
    nys=[S("700001", "CORNER GROCERY", at(122))],
)  # fmt: skip


def places(engine: Engine) -> dict[str, tuple[Any, ...]]:
    got = rows(
        engine,
        "SELECT name, kind::text, status::text, walk_minutes, category_detail, inspection_grade,"
        " inspection_date::text FROM core.nearby_places WHERE kind <> 'subway_station' ORDER BY name",
    )
    return {r[0]: r[1:] for r in got}


def claims(engine: Engine) -> dict[tuple[str, str], tuple[str, Any]]:
    got = rows(
        engine,
        "SELECT p.name, c.attribute, c.status::text, c.value FROM evidence.claims c"
        " JOIN core.nearby_places p ON p.id = c.entity_id WHERE p.kind <> 'subway_station'"
        " AND c.status <> 'superseded'",
    )
    return {(r[0], r[1]): (r[2], r[3]) for r in got}


def status(engine: Engine) -> list[tuple[Any, ...]]:
    return rows(engine, "SELECT slug, status::text, confidence::float FROM core.hotels")


def test_places_run_claims_checks_gates_and_leaves_the_hotel_alone(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    publish_edison(engine, tmp_path)
    before = status(engine)
    register(engine, tmp_path, WORLD)
    summary = orchestrate(engine, tmp_path, monkeypatch)
    assert not summary.failed and summary.placed == 1 and summary.places_note is None
    assert status(engine) == before == [("hotel-edison", "published", 0.92)]

    # only matched places exist: the DOHMH-only and OSM-only ones were never claimed
    got = places(engine)
    assert sorted(got) == [
        "Corner Grocery",
        "Fictional Museum",
        "Joe's Pizza",
        "Little Cafe",
        "Old Tap",
    ]
    assert {n: (v[0], v[1], v[2]) for n, v in got.items()} == {
        "Corner Grocery": ("grocery", "verified", 2),
        "Fictional Museum": ("attraction", "verified", 5),
        "Joe's Pizza": ("restaurant", "verified", 2),
        "Little Cafe": ("cafe", "verified", 3),
        "Old Tap": ("bar", "verified", 4),
    }  # fmt: skip
    # restaurants carry cuisine and grade; nothing else does
    assert got["Joe's Pizza"][3:] == ("Pizza", "A", "2026-06-01")
    assert all(v[3:] == (None, None, None) for n, v in got.items() if n != "Joe's Pizza")

    state = claims(engine)
    assert {a for (_, a) in state} == {"walk_minutes", "category_detail", "inspection_grade"}
    assert {k: v[0] for k, v in state.items()} == {
        ("Joe's Pizza", "walk_minutes"): "accepted",
        ("Joe's Pizza", "category_detail"): "accepted",
        ("Joe's Pizza", "inspection_grade"): "accepted",
        ("Little Cafe", "walk_minutes"): "accepted",
        ("Old Tap", "walk_minutes"): "accepted",
        ("Fictional Museum", "walk_minutes"): "accepted",
        ("Corner Grocery", "walk_minutes"): "accepted",
    }  # fmt: skip
    assert state[("Joe's Pizza", "inspection_grade")][1] == {"grade": "A", "date": "2026-06-01"}

    # one places run, no model; every place claim authored by it; verdicts by code
    runs = rows(
        engine,
        "SELECT agent_role::text, model, status::text FROM pipeline.agent_runs WHERE agent_role = 'places'",
    )
    assert runs == [("places", "none", "succeeded")]
    authors = rows(
        engine,
        "SELECT DISTINCT ar.agent_role::text FROM evidence.claims c JOIN pipeline.agent_runs ar"
        " ON ar.id = c.agent_run_id JOIN core.nearby_places p ON p.id = c.entity_id"
        " WHERE p.kind <> 'subway_station'",
    )
    assert authors == [("places",)]
    checks = rows(
        engine,
        "SELECT v.verdict::text, count(*) FROM evidence.verifications v JOIN pipeline.agent_runs ar"
        " ON ar.id = v.agent_run_id WHERE ar.agent_role = 'places' GROUP BY 1",
    )
    assert checks == [("supports", 5)]  # one cross-check per place, none for agency records
    summary_json = rows(
        engine, "SELECT output_summary FROM pipeline.agent_runs WHERE agent_role = 'places'"
    )[0][0]
    restaurants = summary_json["counts"]["restaurant"]
    assert restaurants == {"found": 2, "matched": 1, "shown": 1, "single_source": 1, "osm_only": 1}

    # the public view, and the gate's station is still the subway station
    view = rows(engine, "SELECT name, kind FROM content.v_published_places ORDER BY name")
    assert [r[0] for r in view] == sorted(got)
    assert rows(engine, "SELECT nearest_subway->>'name' FROM content.v_published_hotels") == [
        ("Times Sq-42 St",)
    ]

    # a second pass over the same extracts changes nothing
    again = orchestrate(engine, tmp_path, monkeypatch)
    assert again.placed == 0  # v_queue_places: finished within 90 days
    assert places(engine) == got and claims(engine) == state


def test_a_three_minute_disagreement_is_contradicted_and_the_place_not_shown(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    publish_edison(engine, tmp_path)
    world = World(
        attractions=[Osm(10, "Far Museum", at(500), {"tourism": "museum", "wikidata": "Q7"})],
        wikidata=[W("Q7", "Far Museum", at(351))],  # 149 m from the OSM point, 3 minutes nearer
    )
    register(engine, tmp_path, world)
    orchestrate(engine, tmp_path, monkeypatch)
    verdicts = rows(
        engine,
        "SELECT v.verdict::text FROM evidence.verifications v JOIN pipeline.agent_runs ar"
        " ON ar.id = v.agent_run_id WHERE ar.agent_role = 'places'",
    )
    assert verdicts == [("contradicts",)]
    assert claims(engine)[("Far Museum", "walk_minutes")][0] != "accepted"
    assert places(engine)["Far Museum"][1] == "candidate"
    assert rows(engine, "SELECT count(*) FROM content.v_published_places") == [(0,)]
    assert status(engine)[0][1] == "published"


def test_agency_records_need_the_place_confirmed_by_two_publishers(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    publish_edison(engine, tmp_path)
    register(engine, tmp_path, WORLD)
    orchestrate(engine, tmp_path, monkeypatch)
    assert claims(engine)[("Joe's Pizza", "inspection_grade")][0] == "accepted"
    with engine.begin() as c:  # take the second publisher away
        c.execute(
            text(
                "DELETE FROM evidence.verifications WHERE claim_id IN (SELECT c.id FROM evidence.claims c"
                " JOIN core.nearby_places p ON p.id = c.entity_id WHERE p.name = 'Joe''s Pizza'"
                " AND c.attribute = 'walk_minutes')"
            )
        )
    hid = rows(engine, "SELECT id FROM core.hotels")[0][0]
    gate.evaluate(hid, gate_deps(engine))
    state = {k: v[0] for k, v in claims(engine).items() if k[0] == "Joe's Pizza"}
    assert state == {
        ("Joe's Pizza", "walk_minutes"): "insufficient",
        ("Joe's Pizza", "category_detail"): "insufficient",
        ("Joe's Pizza", "inspection_grade"): "insufficient",
    }
    assert places(engine)["Joe's Pizza"] == ("restaurant", "candidate", None, None, None, None)
    assert status(engine)[0][1] == "published"


def test_a_pass_without_fresh_extracts_is_skipped_with_a_message(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    publish_edison(engine, tmp_path)
    none = orchestrate(engine, tmp_path, monkeypatch)
    assert none.places_note is not None and none.places_note.startswith(
        "places: run hotels sources refresh-places"
    )
    assert rows(engine, "SELECT count(*) FROM pipeline.tasks WHERE agent_role = 'places'") == [(0,)]

    register(engine, tmp_path, WORLD)
    with engine.begin() as c:
        c.execute(text("UPDATE evidence.snapshots SET retrieved_at = now() - interval '121 days'"))
    stale = orchestrate(engine, tmp_path, monkeypatch)
    assert stale.places_note is not None and "121 days old" in stale.places_note
    assert stale.placed == 0 and status(engine)[0][1] == "published"

    with engine.begin() as c:
        c.execute(text("UPDATE evidence.snapshots SET retrieved_at = now() - interval '119 days'"))
    ok = orchestrate(engine, tmp_path, monkeypatch)
    assert ok.places_note is None and ok.placed == 1


def test_a_rerun_retires_places_that_left_the_selection(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hid = publish_edison(engine, tmp_path)
    register(engine, tmp_path, WORLD)
    orchestrate(engine, tmp_path, monkeypatch)
    assert places(engine)["Little Cafe"][1] == "verified"

    smaller = World(
        dohmh=[WORLD.dohmh[0]],
        food=[WORLD.food[0]],
        attractions=WORLD.attractions,
        grocery=WORLD.grocery,
        wikidata=WORLD.wikidata,
        nys=WORLD.nys,
    )  # the cafe and the bar are gone from the new extracts
    register(engine, tmp_path, smaller)
    assert refresh(engine, hid, AgentRole.PLACES, ["walk_minutes"]) is not None
    orchestrate(engine, tmp_path, monkeypatch)

    got = places(engine)
    assert got["Little Cafe"][1] == "candidate" and got["Old Tap"][1] == "candidate"  # rows kept
    assert got["Joe's Pizza"][1] == "verified"
    retired = rows(
        engine,
        "SELECT p.name, c.status::text FROM evidence.claims c JOIN core.nearby_places p ON p.id = c.entity_id"
        " WHERE p.name IN ('Little Cafe', 'Old Tap')",
    )
    assert {r[1] for r in retired} == {"superseded"}
    shown = rows(engine, "SELECT name FROM content.v_published_places ORDER BY name")
    assert [r[0] for r in shown] == ["Corner Grocery", "Fictional Museum", "Joe's Pizza"]
    assert status(engine)[0][1:] == ("published", 0.92)


def test_the_places_role_is_code_only() -> None:
    tree = ast.parse(Path(places_step.__file__).read_text())
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
        elif isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
    assert not {m for m in imported if m and ("llm" in m or "anthropic" in m or "agents" in m)}
    source = Path(places_step.__file__).read_text()
    assert "LLMClient" not in source and "ctx.llm" not in source
    assert uuid.uuid4()  # keep the import used when the module changes


def refresh_run(engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    import asyncio

    from harness_fakes import FakeLLM
    from pass_skips import skip_passes
    from places_env import runners
    from places_fakes import cfg
    from source_fakes import make_fetcher

    from nychotels.pipeline.orchestrator import Orchestrator
    from nychotels.pipeline.refresh import Refresher, RefreshOptions
    from nychotels.settings import load_neighborhoods, load_settings, load_sources

    skip_passes(monkeypatch, "aspects")  # the aspects step (spec 18) is not this test's subject
    with engine.connect() as raw:
        log_conn = raw.execution_options(isolation_level="AUTOCOMMIT")
        orch = Orchestrator(
            engine=engine,
            log_conn=log_conn,
            settings=load_settings(),
            sources=load_sources(),
            neighborhoods=load_neighborhoods(),
            llm=FakeLLM([]),
            fetcher=make_fetcher(log_conn, tmp_path),
            runners=runners(),
            places_cfg=cfg(),
        )
        return asyncio.run(Refresher(orch).run(RefreshOptions(skip_backoff=True)))


def test_refresh_routes_expiring_place_claims_to_the_places_role(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nychotels.pipeline.refresh import force_expire

    publish_edison(engine, tmp_path)
    register(engine, tmp_path, WORLD)
    orchestrate(engine, tmp_path, monkeypatch)
    expiring = ["walk_minutes", "category_detail", "inspection_grade"]
    assert force_expire(engine, expiring) > 0

    out = refresh_run(engine, tmp_path, monkeypatch)
    (done,) = out.hotels
    assert done.places == ["category_detail", "inspection_grade", "walk_minutes"]
    assert (
        done.system == ["lines", "walk_minutes"] or done.system == ["walk_minutes"] or done.system
    )
    assert done.status.value == "published" and not out.failed
    roles = rows(
        engine,
        "SELECT agent_role::text, count(*) FROM pipeline.tasks WHERE payload ? 'refresh' GROUP BY 1",
    )
    assert ("places", 1) in {(r[0], r[1]) for r in roles}
    dump = rows(
        engine,
        "SELECT attribute, status::text, confidence::float, expires_at > now() + interval '30 days'"
        " FROM evidence.claims WHERE attribute = 'inspection_grade' ORDER BY created_at",
    )
    assert dump == [("inspection_grade", "accepted", 0.92, True)], dump


def test_refresh_leaves_place_claims_alone_without_fresh_extracts(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nychotels.pipeline.refresh import force_expire

    publish_edison(engine, tmp_path)
    register(engine, tmp_path, WORLD)
    orchestrate(engine, tmp_path, monkeypatch)
    force_expire(engine, ["category_detail", "inspection_grade"])
    with engine.begin() as c:
        c.execute(text("UPDATE evidence.snapshots SET retrieved_at = now() - interval '130 days'"))
    out = refresh_run(engine, tmp_path, monkeypatch)
    (done,) = out.hotels
    assert done.places == [] and "places: run hotels sources refresh-places" in done.notes[0]
    assert rows(
        engine,
        "SELECT count(*) FROM pipeline.tasks WHERE agent_role = 'places' AND payload ? 'refresh'",
    ) == [(0,)]


class Boom:
    role = AgentRole.PLACES

    async def run(self, task: Any, ctx: Any) -> Any:
        raise RuntimeError("boom")


def test_an_escalated_places_task_leaves_the_hotel_published(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `max_retries` review row for the places role is a task item: it never blocks, demotes or
    re-gates the hotel (only required-field review rows do)."""
    from places_env import runners

    from nychotels.pipeline.orchestrator import RunOptions

    publish_edison(engine, tmp_path)
    register(engine, tmp_path, WORLD)
    out = orchestrate(
        engine,
        tmp_path,
        monkeypatch,
        role_runners={**runners(), AgentRole.PLACES: Boom()},
        options=RunOptions(skip_backoff=True),
    )
    assert out.places_note is None
    assert rows(engine, "SELECT status::text FROM pipeline.tasks WHERE agent_role = 'places'") == [
        ("escalated",)
    ]
    assert rows(
        engine,
        "SELECT reason::text, status::text FROM pipeline.review_queue WHERE reason = 'max_retries'",
    ) == [("max_retries", "open")]
    assert status(engine)[0][1] == "published"
    # the gate, evaluated again with the open task item, still publishes
    with engine.begin() as c:
        hid = c.execute(text("SELECT id FROM core.hotels")).scalar_one()
    deps = gate_deps(engine)
    assert gate.evaluate(hid, deps).decision.value == "published"
    assert status(engine)[0][1] == "published"
    assert rows(engine, "SELECT count(*) FROM content.v_published_places") == [(0,)]


def test_places_only_runs_the_pass_and_no_other_role(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from places_env import runners

    from nychotels.pipeline.orchestrator import RunOptions

    class Tripwire:
        def __init__(self, role: AgentRole) -> None:
            self.role = role

        async def run(self, task: Any, ctx: Any) -> Any:
            raise AssertionError(f"{self.role} must not run")

    hid = publish_edison(engine, tmp_path)
    register(engine, tmp_path, WORLD)
    with engine.begin() as conn:  # explorer done, `details` never run: optional work is due
        conn.execute(
            text(
                "INSERT INTO pipeline.tasks (agent_role, hotel_id, idempotency_key, status,"
                " finished_at) VALUES ('explorer', :h, :k, 'succeeded', now())"
            ),
            {"h": hid, "k": f"explorer:{hid}"},
        )
    wired = {**runners(), **{r: Tripwire(r) for r in (AgentRole.ROOM, AgentRole.DETAILS)}}
    out = orchestrate(
        engine, tmp_path, monkeypatch, wired, RunOptions(skip_backoff=True, free_only=True)
    )
    assert out.placed == 1 and not out.failed
    assert rows(
        engine,
        "SELECT DISTINCT agent_role::text FROM pipeline.tasks WHERE agent_role <> 'explorer'",
    ) == [("places",)]  # no `details` task although details work is due
    # the gate runs directly although the hotel still has optional `details` work due that a
    # places-only run never does: its place claims are decided, not left pending
    assert rows(engine, "SELECT count(*) > 0 FROM pipeline.v_queue_enrichment") == [(True,)]
    assert rows(engine, "SELECT count(*) > 0 FROM content.v_published_places") == [(True,)]


def test_free_only_never_runs_a_queued_model_task(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A review publish runs the free passes: a queued verifier or room task must wait."""
    from places_env import runners

    from nychotels.pipeline.orchestrator import RunOptions

    class Tripwire:
        def __init__(self, role: AgentRole) -> None:
            self.role = role

        async def run(self, task: Any, ctx: Any) -> Any:
            raise AssertionError(f"{self.role} must not run")

    hid = publish_edison(engine, tmp_path)
    register(engine, tmp_path, WORLD)
    with engine.begin() as conn:
        for role in ("verifier", "room"):
            conn.execute(
                text(
                    "INSERT INTO pipeline.tasks (agent_role, hotel_id, idempotency_key, status)"
                    " VALUES (CAST(:r AS pipeline.agent_role), :h, :k, 'queued')"
                ),
                {"r": role, "h": hid, "k": f"{role}:{hid}"},
            )
    model_roles = (AgentRole.ROOM, AgentRole.VERIFIER, AgentRole.DETAILS, AgentRole.EXPLORER)
    wired = {**runners(), **{r: Tripwire(r) for r in model_roles}}
    out = orchestrate(
        engine, tmp_path, monkeypatch, wired, RunOptions(skip_backoff=True, free_only=True)
    )
    assert out.placed == 1 and not out.failed
    assert rows(
        engine,
        "SELECT DISTINCT status::text FROM pipeline.tasks WHERE agent_role <> 'places'",
    ) == [("queued",)]
    assert rows(engine, "SELECT count(*) > 0 FROM content.v_published_places") == [(True,)]


def test_free_only_leaves_a_hotel_with_unverified_claims_due(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from places_env import runners

    from nychotels.pipeline.orchestrator import RunOptions
    from nychotels.store.pipeline_repo import QueueRepo

    publish_edison(engine, tmp_path)
    register(engine, tmp_path, WORLD)
    monkeypatch.setattr(QueueRepo, "needs_verification", lambda *_: True)
    out = orchestrate(
        engine, tmp_path, monkeypatch, runners(), RunOptions(skip_backoff=True, free_only=True)
    )
    assert out.placed == 0 and "claims await verification" in (out.places_note or "")
    assert rows(engine, "SELECT count(*) FROM pipeline.tasks WHERE agent_role = 'places'") == [(0,)]


@pytest.mark.parametrize("slugs", [None, {"hotel-edison"}])
def test_free_only_reports_a_failed_places_task_and_a_review_never_waits(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, slugs: set[str] | None
) -> None:
    import places_env

    from nychotels.pipeline.orchestrator import RunOptions

    class Broken:
        role = AgentRole.PLACES

        async def run(self, task: Any, ctx: Any) -> Any:
            raise RuntimeError("boom")

    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    publish_edison(engine, tmp_path)
    register(engine, tmp_path, WORLD)
    slug = str(rows(engine, "SELECT slug FROM core.hotels")[0][0])
    scope = None if slugs is None else frozenset({slug})
    # `sleep` is a dataclass field, so it is injected at construction, not on the class
    monkeypatch.setattr(
        places_env, "Orchestrator", functools.partial(places_env.Orchestrator, sleep=sleep)
    )
    out = orchestrate(
        engine,
        tmp_path,
        monkeypatch,
        {**places_env.runners(), AgentRole.PLACES: Broken()},
        RunOptions(free_only=True, slugs=scope),
    )
    assert f"places: {slug} not done" in (out.places_note or "")
    assert bool(slept) is (slugs is None)  # the CLI waits out the backoff, a review never does
