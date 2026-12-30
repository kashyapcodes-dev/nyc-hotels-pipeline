"""Spec 13 refresh: the reverify view (window and skip rules), the TTL clock and stale
deferral, and `Refresher` end to end with fake runners on a really published hotel:
recheck renews, recheck contradicts -> regather -> demote. Plus the force-expire guard."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import respx
from conftest import db_url_for_tests, recreate_database
from evidence_fakes import RoutedLLM
from refresh_fakes import DETAILS, PAGE, STATION, gate_deps, published_hotel
from source_fakes import make_fetcher
from sqlalchemy import Connection, Engine, text

from nychotels.domain.models import AgentRole, AgentRunStart, EntityType, Verdict
from nychotels.pipeline import gate
from nychotels.pipeline import refresh as refresh_mod
from nychotels.pipeline.orchestrator import Orchestrator
from nychotels.pipeline.refresh import (
    NotThrowawayError,
    Refresher,
    RefreshOptions,
    RefreshSummary,
    force_expire,
)
from nychotels.pipeline.roles import RoleRunner, RunnerContext, TaskInput, TaskOutcome, refresh_of
from nychotels.pipeline.scoring import STALE_SUFFIX, Evidence, ScoringClaim, clock_start, score
from nychotels.pipeline.system_step import SystemRunner
from nychotels.pipeline.taskqueue import refresh
from nychotels.settings import load_neighborhoods, load_settings, load_sources
from nychotels.store.evidence_repo import ClaimRepo
from nychotels.store.pipeline_repo import QueueRepo


@pytest.fixture
def engine_refresh() -> Iterator[Engine]:
    engine = recreate_database(db_url_for_tests("_refresh"))
    from nychotels.store.db import init_db

    init_db(engine)
    yield engine
    engine.dispose()


def one(engine: Engine, sql: str, **params: Any) -> Any:
    with engine.connect() as c:
        return c.execute(text(sql), params).scalar_one()


def execute(engine: Engine, sql: str, **params: Any) -> None:
    with engine.begin() as c:
        c.execute(text(sql), params)


def due(engine: Engine, window: int = 14) -> list[str]:
    with engine.begin() as c:
        return [r.attribute for r in QueueRepo(c).reverify(window)]


def age(engine: Engine, attributes: tuple[str, ...] = DETAILS) -> int:
    """`--force-expire` without the database-name guard (the guard has its own test)."""
    with engine.begin() as c:
        return ClaimRepo(c, lambda snapshot_id: "").force_expire(list(attributes), None)


# --------------------------------------------------------------------------- #
# v_queue_reverify
# --------------------------------------------------------------------------- #
def test_reverify_window_13_days_in_15_days_out(engine_refresh: Engine, tmp_path: Path) -> None:
    _hid, ids = published_hotel(engine_refresh, tmp_path)
    assert due(engine_refresh) == []  # fresh: nothing expires within 14 days
    move = "UPDATE evidence.claims SET expires_at = now() + make_interval(days => :d) WHERE id = :c"
    execute(engine_refresh, move, d=13, c=ids["room_count"])
    execute(engine_refresh, move, d=15, c=ids["pets_allowed"])
    assert due(engine_refresh) == ["room_count"]
    assert sorted(due(engine_refresh, window=20)) == ["pets_allowed", "room_count"]


def test_reverify_skips_hotels_with_live_work_or_a_recent_refresh(
    engine_refresh: Engine, tmp_path: Path
) -> None:
    hid, _ = published_hotel(engine_refresh, tmp_path)
    age(engine_refresh, ("room_count",))
    assert due(engine_refresh) == ["room_count"]

    task = refresh(engine_refresh, hid, AgentRole.VERIFIER, ["room_count"])
    assert task is not None
    assert refresh(engine_refresh, hid, AgentRole.VERIFIER, ["room_count"]) is None  # live
    assert due(engine_refresh) == []  # live verifier task
    execute(
        engine_refresh,
        "UPDATE pipeline.tasks SET status = 'succeeded', finished_at = now() WHERE id = :t",
        t=task,
    )
    assert due(engine_refresh) == []  # refreshed within 7 days
    execute(
        engine_refresh,
        "UPDATE pipeline.tasks SET finished_at = now() - interval '8 days' WHERE id = :t",
        t=task,
    )
    assert due(engine_refresh) == ["room_count"]
    assert one(engine_refresh, "SELECT status::text FROM core.hotels") == "published"


def test_refresh_task_retires_nothing_and_keeps_the_status(
    engine_refresh: Engine, tmp_path: Path
) -> None:
    hid, ids = published_hotel(engine_refresh, tmp_path)
    task = refresh(
        engine_refresh, hid, AgentRole.VERIFIER, ["room_count"], claim_ids=[ids["room_count"]]
    )
    assert task is not None
    assert one(engine_refresh, "SELECT status::text FROM core.hotels") == "published"
    accepted = "SELECT count(*) FROM evidence.claims WHERE status = 'accepted'"
    assert one(engine_refresh, accepted) == 10
    payload = one(engine_refresh, "SELECT payload FROM pipeline.tasks WHERE id = :t", t=task)
    assert payload["refresh"] == {
        "attributes": ["room_count"],
        "claim_ids": [str(ids["room_count"])],
    }


# --------------------------------------------------------------------------- #
# TTL clock and stale deferral (pure)
# --------------------------------------------------------------------------- #
NOW = datetime.now(UTC)


def test_ttl_clock_runs_from_the_newest_supporting_check() -> None:
    old, fresh = NOW - timedelta(days=170), NOW - timedelta(days=1)
    checks = [
        Evidence(verdict=Verdict.SUPPORTS, domain="a.com", tier=1, observed_at=old),
        Evidence(verdict=Verdict.SUPPORTS, domain="b.com", tier=1, observed_at=fresh),
        Evidence(verdict=Verdict.CONTRADICTS, domain="c.com", tier=1, observed_at=NOW),
    ]
    assert clock_start(old, checks) == fresh  # a contradiction renews nothing
    assert clock_start(old, []) == old


def test_stale_penalty_is_deferred_while_refreshing() -> None:
    observed = NOW - timedelta(days=400)
    support = [
        Evidence(verdict=Verdict.SUPPORTS, domain=d, tier=1, excerpt="x", observed_at=observed)
        for d in ("a.com", "b.com")
    ]
    claim = ScoringClaim(
        id=uuid.uuid4(),
        entity_type=EntityType.HOTEL,
        entity_id=uuid.uuid4(),
        attribute="room_count",
        value=810,
        domain="c.com",
        tier=1,
        excerpt="810 rooms",
        author=AgentRole.DETAILS,
        observed_at=observed,
        checks=support,
    )
    kw: dict[str, Any] = {
        "ttl_days": {(EntityType.HOTEL, "room_count"): 365},
        "now": NOW,
        "settings": load_settings().scoring,
    }
    [stale] = score([claim], **kw)
    [deferred] = score([claim], **kw, deferred_stale={"room_count"})
    assert stale.rule_id.endswith(STALE_SUFFIX) and not deferred.rule_id.endswith(STALE_SUFFIX)
    assert deferred.confidence > stale.confidence


# --------------------------------------------------------------------------- #
# Refresher end to end
# --------------------------------------------------------------------------- #
FRESH_PAGE = PAGE.replace("810 rooms", "{rooms} rooms")


def checker(rooms: int) -> Any:
    """A verifier fake: one fresh page on a new domain per claim; room_count as `rooms`."""

    async def act(task: TaskInput, ctx: RunnerContext) -> TaskOutcome:
        ask = refresh_of(task)
        assert ask is not None and ask.claim_ids  # refresh mode with the accepted claims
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
        body = FRESH_PAGE.format(rooms=rooms)
        snap = ctx.fetcher.store.put(
            f"https://www.tripadvisor.com/{uuid.uuid4()}", body, "html", robots_allowed=True
        )
        claims = ClaimRepo(ctx.conn, ctx.fetcher.store.text).by_ids(task.hotel_id, ask.claim_ids)
        for c in claims:
            value, quote = c.value, c.evidence_excerpt
            if c.attribute == "room_count":
                value, quote = rooms, f"Hotel Edison has {rooms} rooms."
            ctx.recorder().record_check(c.id, run, value, quote, snap.id, "fresh look")
        return TaskOutcome(ok=True, run_ids=[run])

    return act


@pytest.fixture
def calls() -> list[TaskInput]:
    return []


def runners(verifier: Any, calls: list[TaskInput]) -> dict[AgentRole, RoleRunner]:
    class Fake:
        def __init__(self, role: AgentRole, act: Any) -> None:
            self.role, self.act = role, act

        async def run(self, task: TaskInput, ctx: RunnerContext) -> TaskOutcome:
            calls.append(task)
            return await self.act(task, ctx)

    async def nothing(task: TaskInput, ctx: RunnerContext) -> TaskOutcome:
        return TaskOutcome(ok=True)

    made = [
        Fake(AgentRole.VERIFIER, verifier),
        Fake(AgentRole.DETAILS, nothing),
        Fake(AgentRole.EXPLORER, nothing),
        Fake(AgentRole.SYSTEM, nothing),
    ]
    return {f.role: f for f in made}  # type: ignore[misc]


def refresher(
    engine: Engine, log_conn: Connection, tmp_path: Path, made: dict[AgentRole, RoleRunner]
) -> Refresher:
    return Refresher(
        Orchestrator(
            engine=engine,
            log_conn=log_conn,
            settings=load_settings(),
            sources=load_sources(),
            neighborhoods=load_neighborhoods(),
            llm=RoutedLLM({}),
            fetcher=make_fetcher(log_conn, tmp_path),
            runners=made,
        )
    )


def run_refresh(
    engine: Engine, tmp_path: Path, made: dict[AgentRole, RoleRunner]
) -> RefreshSummary:
    with engine.connect() as raw:
        log_conn = raw.execution_options(isolation_level="AUTOCOMMIT")
        run = refresher(engine, log_conn, tmp_path, made).run(RefreshOptions(skip_backoff=True))
        return asyncio.run(run)


def expiry(engine: Engine, claim_id: uuid.UUID) -> datetime:
    return one(engine, "SELECT expires_at FROM evidence.claims WHERE id = :c", c=claim_id)


def test_recheck_renews_without_regathering(
    engine_refresh: Engine, tmp_path: Path, calls: list[TaskInput]
) -> None:
    _hid, ids = published_hotel(engine_refresh, tmp_path)
    assert age(engine_refresh) == len(DETAILS)
    before = expiry(engine_refresh, ids["room_count"])

    summary = run_refresh(engine_refresh, tmp_path, runners(checker(810), calls))

    [h] = summary.hotels
    assert (h.slug, h.rechecked, h.renewed, h.regathered) == ("hotel-edison", 4, 4, [])
    assert [t.agent_role for t in calls] == [AgentRole.VERIFIER]  # no gatherer ran
    assert expiry(engine_refresh, ids["room_count"]) > before + timedelta(days=300)
    assert one(engine_refresh, "SELECT status::text FROM core.hotels") == "published"
    assert one(engine_refresh, "SELECT room_count FROM core.hotels") == 810
    assert due(engine_refresh) == []


def test_recheck_contradicts_regathers_then_drops_only_that_field(
    engine_refresh: Engine, tmp_path: Path, calls: list[TaskInput]
) -> None:
    _hid, ids = published_hotel(engine_refresh, tmp_path)
    age(engine_refresh)

    summary = run_refresh(engine_refresh, tmp_path, runners(checker(1200), calls))

    [h] = summary.hotels
    assert (h.renewed, h.regathered) == (3, ["room_count"])
    roles = [t.agent_role for t in calls]
    assert roles == [AgentRole.VERIFIER, AgentRole.DETAILS]  # nothing new to verify
    regather = refresh_of(calls[1])
    assert regather is not None and regather.attributes == ["room_count"]
    # optional field: dropped, the hotel stays published, the reason is on the record
    status = "SELECT status::text FROM evidence.claims WHERE id = :c"
    assert one(engine_refresh, status, c=ids["room_count"]) == "superseded"
    assert one(engine_refresh, status, c=ids["pets_allowed"]) == "accepted"
    assert one(engine_refresh, "SELECT room_count FROM core.hotels") is None
    assert one(engine_refresh, "SELECT status::text FROM core.hotels") == "published"
    reason = one(
        engine_refresh,
        """SELECT count(*) FROM pipeline.onboarding_decisions d,
                  jsonb_array_elements(d.reasons) r
            WHERE r->>'rule_id' = :code AND r->>'attribute' = 'room_count'""",
        code=gate.NOT_RENEWED,
    )
    assert reason >= 1
    with engine_refresh.connect() as c:
        view = c.execute(text("SELECT room_count, pets_allowed FROM content.v_published_hotels"))
        assert tuple(view.one()) == (None, "yes")


@pytest.mark.parametrize("stage", ["claim loop", "pass"])
def test_ac1_a_dropped_log_session_is_recovered_after_the_hotel_fails(
    engine_refresh: Engine,
    tmp_path: Path,
    calls: list[TaskInput],
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
) -> None:
    published_hotel(engine_refresh, tmp_path)
    age(engine_refresh)

    with engine_refresh.connect() as raw:
        log_conn = raw.execution_options(isolation_level="AUTOCOMMIT")

        def die(*args: object, **kwargs: object) -> Any:
            pid = log_conn.execute(text("SELECT pg_backend_pid()")).scalar_one()
            execute(engine_refresh, "SELECT pg_terminate_backend(:p)", p=pid)
            log_conn.execute(text("SELECT 1"))

        class DyingPass:
            refreshable = True

            async def prepare(self, *args: object) -> None: ...

            def due(self, *args: object, **kwargs: object) -> list[SimpleNamespace]:
                return [SimpleNamespace(slug="hotel-edison")]

            async def run_hotel(self, *args: object) -> None:
                die()

        if stage == "claim loop":
            monkeypatch.setattr(refresh_mod.gate, "evaluate", die)
            monkeypatch.setattr(refresh_mod, "PASSES", ())
        else:
            monkeypatch.setattr(refresh_mod, "PASSES", (DyingPass(),))
        run = refresher(engine_refresh, log_conn, tmp_path, runners(checker(810), calls))
        summary = asyncio.run(run.run(RefreshOptions(skip_backoff=True)))

        assert summary.failed == {"hotel-edison": "OperationalError"}
        assert log_conn.execute(text("SELECT 1")).scalar_one() == 1


def test_gate_defers_stale_while_a_refresh_task_is_live(
    engine_refresh: Engine, tmp_path: Path
) -> None:
    hid, ids = published_hotel(engine_refresh, tmp_path)
    execute(
        engine_refresh,
        "UPDATE evidence.claims SET observed_at = now() - interval '400 days',"
        " expires_at = now() - interval '35 days' WHERE id = :c",
        c=ids["name"],
    )
    execute(
        engine_refresh,
        "UPDATE evidence.verifications SET created_at = now() - interval '400 days'"
        " WHERE claim_id = :c",
        c=ids["name"],
    )
    assert refresh(engine_refresh, hid, AgentRole.VERIFIER, ["name"]) is not None
    deferred = gate.evaluate(hid, gate_deps(engine_refresh))
    assert deferred.decision.value == "published"
    execute(
        engine_refresh,
        "UPDATE pipeline.tasks SET status = 'escalated', finished_at = now() - interval '8 days'",
    )
    stale = gate.evaluate(hid, gate_deps(engine_refresh))
    assert "name" in stale.failing  # no refresh running: the stale penalty applies


# --------------------------------------------------------------------------- #
# --force-expire guard
# --------------------------------------------------------------------------- #
def test_force_expire_refuses_a_database_that_is_not_throwaway(engine_refresh: Engine) -> None:
    assert not (engine_refresh.url.database or "").endswith(("_e2e", "_test"))
    with pytest.raises(NotThrowawayError, match="throwaway"):
        force_expire(engine_refresh, ["room_count"])


def test_force_expire_runs_on_the_test_database(engine: Engine) -> None:
    assert force_expire(engine, ["room_count"]) == 0  # nothing accepted there


@respx.mock(assert_all_called=False)
def test_ac9_refresh_drops_a_station_that_left_the_top_three(
    respx_mock: respx.MockRouter, engine_refresh: Engine, tmp_path: Path
) -> None:
    geosearch = '{"features":[{"geometry":{"coordinates":[-73.98612,40.75934]},"properties":{}}]}'
    nominatim = '[{"lat":"40.759340","lon":"-73.986120","display_name":"Hotel Edison"}]'
    headers = {"content-type": "application/json"}
    respx_mock.get(url__startswith="https://geosearch.planninglabs.nyc/v2/search").respond(
        200, text=geosearch, headers=headers
    )
    respx_mock.get(url__startswith="https://nominatim.openstreetmap.org/search").respond(
        200, text=nominatim, headers=headers
    )
    # published with a station the datasets no longer rank in the top three
    hid, _ids = published_hotel(engine_refresh, tmp_path)
    age(engine_refresh, ("walk_minutes", "lines"))

    run_refresh(engine_refresh, tmp_path, {AgentRole.SYSTEM: SystemRunner()})

    view = "SELECT subway_stations FROM content.v_published_hotels WHERE id = :h"
    names = [s["name"] for s in one(engine_refresh, view, h=hid)]
    assert names and STATION not in names
    for sql in (
        "SELECT nearest_subway->>'name' = :n FROM content.v_published_hotels WHERE id = :h",
        "SELECT count(*) > 0 FROM content.v_public_provenance WHERE hotel_id = :h"
        " AND place_name = :n",
    ):
        assert one(engine_refresh, sql, h=hid, n=STATION) is False
