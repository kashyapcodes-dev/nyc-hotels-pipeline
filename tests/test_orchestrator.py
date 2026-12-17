"""Queue, worker, gate writes and orchestrator on a real database with real commits (the
transaction boundaries are the point). Agents are replaced by small fake runners."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from conftest import db_url_for_tests, recreate_database
from evidence_fakes import EDISON, RoutedLLM
from source_fakes import make_fetcher
from sqlalchemy import Connection, Engine, text

from nychotels.domain.models import (
    AgentRole,
    AgentRunStart,
    EntityType,
    NewClaim,
    SeedHotel,
)
from nychotels.harness.llm_cli import UsageLimitError
from nychotels.obs.explain import explain, render
from nychotels.pipeline import gate
from nychotels.pipeline import orchestrator as orch_mod
from nychotels.pipeline.claim_tally import ClaimTally
from nychotels.pipeline.code_runner import CodeRunner
from nychotels.pipeline.orchestrator import Orchestrator, RunOptions
from nychotels.pipeline.passes import PASSES
from nychotels.pipeline.roles import RoleRunner, RunnerContext, TaskInput, TaskOutcome
from nychotels.pipeline.run_report import RunSummary
from nychotels.pipeline.taskqueue import requeue
from nychotels.settings import Settings, load_neighborhoods, load_settings, load_sources
from nychotels.sources.neighborhoods import seed_neighborhoods
from nychotels.sources.places import SnapshotsMissing
from nychotels.store.db import init_db
from nychotels.store.evidence_repo import ClaimRepo
from nychotels.store.hotel_repo import HotelRepo, RoomTypeRepo

QUOTE = "Hotel Edison, 228 West 47th Street, New York, NY 10036"


@pytest.fixture
def engine_run() -> Iterator[Engine]:
    engine = recreate_database(db_url_for_tests("_run"))
    init_db(engine)
    yield engine
    engine.dispose()


def one(engine: Engine, sql: str, **params: Any) -> Any:
    with engine.connect() as c:
        return c.execute(text(sql), params).scalar_one()


def rows(engine: Engine, sql: str) -> list[tuple[Any, ...]]:
    with engine.connect() as c:
        return [tuple(r) for r in c.execute(text(sql))]


def execute(engine: Engine, sql: str) -> None:
    with engine.begin() as c:
        c.execute(text(sql))


def add_hotel(engine: Engine, seed: SeedHotel = EDISON) -> uuid.UUID:
    with engine.begin() as c:
        seed_neighborhoods(c)
        return HotelRepo(c).add_seeded(seed).id


def add_batch_hotel(engine: Engine, name: str, batch: str) -> uuid.UUID:
    """A seeded hotel loaded with `seed load --batch` (spec 23 tests)."""
    with engine.begin() as c:
        seed_neighborhoods(c)
        return (
            HotelRepo(c)
            .add_seeded(SeedHotel(name=name, address=f"1 {name} Street, New York"), batch)
            .id
        )


type Act = Callable[[TaskInput, RunnerContext], Awaitable[TaskOutcome]]


async def succeed(task: TaskInput, ctx: RunnerContext) -> TaskOutcome:
    return TaskOutcome(ok=True)


async def fail(task: TaskInput, ctx: RunnerContext) -> TaskOutcome:
    return TaskOutcome(ok=False, retryable=True, error="nope")


def start_run(ctx: RunnerContext, task: TaskInput, role: AgentRole) -> uuid.UUID:
    return ctx.run_log().start(
        AgentRunStart(
            agent_role=role,
            agent_version="t",
            prompt_version="t",
            model="none",
            trace_id="0" * 32,
            pipeline_run_id=ctx.pipeline_run_id,
            task_id=task.task_id,
            hotel_id=task.hotel_id,
        )
    )


async def claim_name(task: TaskInput, ctx: RunnerContext) -> TaskOutcome:
    """One quoted `name` claim, written the way a real runner writes."""
    run = start_run(ctx, task, AgentRole.EXPLORER)
    snap = ctx.fetcher.store.put(
        f"https://claim-test.com/{task.hotel_id}",
        f"<p>{QUOTE}</p>",
        "html",
        robots_allowed=True,
        run_id=run,
    )
    ctx.recorder().record_claim(
        NewClaim(
            hotel_id=task.hotel_id,
            entity_type=EntityType.HOTEL,
            entity_id=task.hotel_id,
            attribute="name",
            value="Hotel Edison",
            snapshot_id=snap.id,
            evidence_excerpt=QUOTE,
            agent_run_id=run,
        )
    )
    return TaskOutcome(ok=True, claims_written=1)


async def check_nothing_found(task: TaskInput, ctx: RunnerContext) -> TaskOutcome:
    """What the real verifier does at least: one row per claim it was given."""
    run = start_run(ctx, task, AgentRole.VERIFIER)
    claims = ClaimRepo(ctx.conn, ctx.fetcher.store.text).to_verify(task.hotel_id, recheck=False)
    for c in claims:
        ctx.recorder().record_check(c.id, run, None, None, None, "nothing found")
    return TaskOutcome(ok=True)


@dataclass
class Fake:
    role: AgentRole
    act: Act
    calls: list[TaskInput] = field(default_factory=list[TaskInput])

    async def run(self, task: TaskInput, ctx: RunnerContext) -> TaskOutcome:
        self.calls.append(task)
        return await self.act(task, ctx)


def fakes(
    explorer: Act = succeed,
    system: Act = succeed,
    verifier: Act = check_nothing_found,
    details: Act = succeed,
) -> dict[AgentRole, RoleRunner]:
    made = [
        Fake(AgentRole.EXPLORER, explorer),
        Fake(AgentRole.SYSTEM, system),
        Fake(AgentRole.DETAILS, details),
        Fake(AgentRole.VERIFIER, verifier),
    ]
    return {f.role: f for f in made}


def run_pipeline(
    engine: Engine,
    tmp_path: Path,
    runners: dict[AgentRole, RoleRunner],
    *,
    settings: Settings | None = None,
    options: RunOptions | None = None,
) -> RunSummary:
    with engine.connect() as raw:
        log_conn = raw.execution_options(isolation_level="AUTOCOMMIT")
        return asyncio.run(
            Orchestrator(
                engine=engine,
                log_conn=log_conn,
                settings=settings or load_settings(),
                sources=load_sources(),
                neighborhoods=load_neighborhoods(),
                llm=RoutedLLM({}),
                fetcher=make_fetcher(log_conn, tmp_path),
                runners=runners,
            ).run(options or RunOptions(skip_backoff=True))
        )


def tasks(engine: Engine) -> list[tuple[Any, ...]]:
    return rows(
        engine,
        "SELECT agent_role::text, status::text, attempts FROM pipeline.tasks ORDER BY created_at",
    )


def test_one_task_per_role_then_the_gate_and_a_rerun_does_nothing(
    engine_run: Engine, tmp_path: Path
) -> None:
    add_hotel(engine_run)
    runners = fakes(explorer=claim_name)
    summary = run_pipeline(engine_run, tmp_path, runners)

    assert [t[:2] for t in tasks(engine_run)] == [
        ("explorer", "succeeded"),
        ("system", "succeeded"),
        ("details", "succeeded"),
        ("verifier", "succeeded"),
    ]
    assert (summary.gathered, summary.verified, summary.needs_review) == (1, 1, 1)
    assert one(engine_run, "SELECT status::text FROM core.hotels") == "needs_review"

    counts = (
        "SELECT (SELECT count(*) FROM evidence.claims), (SELECT count(*) FROM pipeline.tasks), "
        "(SELECT count(*) FROM pipeline.onboarding_decisions), "
        "(SELECT count(*) FROM pipeline.review_queue)"
    )
    before = rows(engine_run, counts)
    again = run_pipeline(engine_run, tmp_path, runners)
    assert rows(engine_run, counts) == before and again.decisions == []


def test_resume_after_a_crash_reclaims_the_expired_lease(
    engine_run: Engine, tmp_path: Path
) -> None:
    add_hotel(engine_run)

    async def crash(task: TaskInput, ctx: RunnerContext) -> TaskOutcome:
        await claim_name(task, ctx)
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        run_pipeline(engine_run, tmp_path, fakes(explorer=crash))
    assert tasks(engine_run) == [("explorer", "running", 1)]
    assert one(engine_run, "SELECT count(*) FROM evidence.claims") == 0  # rolled back
    assert one(engine_run, "SELECT count(*) FROM pipeline.agent_runs") == 1  # survives

    execute(engine_run, "UPDATE pipeline.tasks SET lease_expires_at = now() - interval '1 s'")
    run_pipeline(engine_run, tmp_path, fakes(explorer=claim_name))
    assert tasks(engine_run)[0] == ("explorer", "succeeded", 2)
    assert one(engine_run, "SELECT count(*) FROM evidence.claims") == 1


def test_third_failure_escalates_and_the_verifier_escalation_still_reaches_the_gate(
    engine_run: Engine, tmp_path: Path
) -> None:
    add_hotel(engine_run)
    summary = run_pipeline(engine_run, tmp_path, fakes(explorer=claim_name, verifier=fail))

    assert tasks(engine_run)[-1] == ("verifier", "escalated", 3)
    assert summary.escalated == 1 and summary.needs_review == 1
    reasons = [r[0] for r in rows(engine_run, "SELECT reason::text FROM pipeline.review_queue")]
    assert "max_retries" in reasons
    # never checked: scored insufficient by the gate
    assert one(engine_run, "SELECT status::text FROM evidence.claims") == "insufficient"


def test_one_hotel_crashing_does_not_fail_the_run(engine_run: Engine, tmp_path: Path) -> None:
    add_hotel(engine_run)
    bad = add_hotel(engine_run, SeedHotel(name="Zed Hotel", address="1 W 40th St"))

    async def explode_on_zed(task: TaskInput, ctx: RunnerContext) -> TaskOutcome:
        if task.hotel_id == bad:
            raise RuntimeError("boom")
        return TaskOutcome(ok=True)

    summary = run_pipeline(engine_run, tmp_path, fakes(explorer=explode_on_zed))
    assert summary.escalated == 1 and summary.needs_review == 2 and not summary.failed
    # an escalated explorer means no system step, and the gate still runs
    assert [t[0] for t in tasks(engine_run)].count("system") == 1


def kill_backend(engine: Engine, conn: Connection) -> None:
    """End `conn`'s server session, as a killed session or restarted Postgres would."""
    pid = conn.execute(text("SELECT pg_backend_pid()")).scalar_one()
    execute(engine, f"SELECT pg_terminate_backend({pid})")


def test_ac1_ac2_a_log_session_dropped_in_a_task_costs_no_other_hotel(
    engine_run: Engine, tmp_path: Path
) -> None:
    add_hotel(engine_run)
    add_hotel(engine_run, SeedHotel(name="Zed Hotel", address="1 W 40th St"))
    killed: list[uuid.UUID] = []

    async def kill_log_conn_once(task: TaskInput, ctx: RunnerContext) -> TaskOutcome:
        if not killed:
            assert ctx.log_conn is not None
            killed.append(task.hotel_id)
            kill_backend(engine_run, ctx.log_conn)
        start_run(ctx, task, AgentRole.EXPLORER)  # real runners log through it
        return TaskOutcome(ok=True)

    summary = run_pipeline(engine_run, tmp_path, fakes(explorer=kill_log_conn_once))

    assert not summary.failed
    explorers = dict(
        (r[0], r[1:])
        for r in rows(
            engine_run,
            "SELECT hotel_id, status::text, attempts, last_error FROM pipeline.tasks"
            " WHERE agent_role = 'explorer'",
        )
    )
    status, attempts, error = explorers.pop(killed[0])
    assert (status, attempts) == ("succeeded", 2)  # failed once, retried on a live session
    assert error.startswith("OperationalError")
    assert [v[:2] for v in explorers.values()] == [("succeeded", 1)]
    errors = rows(engine_run, "SELECT coalesce(last_error, '') FROM pipeline.tasks")
    assert not any("PendingRollbackError" in e for (e,) in errors)


def test_ac1_a_log_session_dropped_outside_a_task_fails_only_that_hotel(
    engine_run: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_hotel(engine_run)
    add_hotel(engine_run, SeedHotel(name="Zed Hotel", address="1 W 40th St"))
    log_conns: list[Connection] = []
    gated: list[uuid.UUID] = []
    evaluate = gate.evaluate

    async def remember_log_conn(task: TaskInput, ctx: RunnerContext) -> TaskOutcome:
        assert ctx.log_conn is not None
        log_conns.append(ctx.log_conn)
        start_run(ctx, task, AgentRole.EXPLORER)
        return TaskOutcome(ok=True)

    def die_in_first_gate(hotel_id: uuid.UUID, deps: gate.GateDeps) -> gate.GateResult:
        gated.append(hotel_id)
        if len(gated) == 1:
            kill_backend(engine_run, log_conns[0])
            log_conns[0].execute(text("SELECT 1"))
        return evaluate(hotel_id, deps)

    monkeypatch.setattr(orch_mod.gate, "evaluate", die_in_first_gate)
    summary = run_pipeline(engine_run, tmp_path, fakes(explorer=remember_log_conn))

    first = one(engine_run, "SELECT slug FROM core.hotels WHERE id = :i", i=gated[0])
    assert summary.failed == {first: "OperationalError"}
    assert [t[1:] for t in tasks(engine_run) if t[0] == "explorer"] == [("succeeded", 1)] * 2


@pytest.mark.parametrize("where", ["after a task's last write", "in the gate"])
def test_ac1_a_log_session_that_dies_idle_fails_nothing(
    engine_run: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    add_hotel(engine_run)
    add_hotel(engine_run, SeedHotel(name="Zed Hotel", address="1 W 40th St"))
    log_conns: list[Connection] = []
    pids: list[int] = []
    killed: list[bool] = []
    evaluate = gate.evaluate

    def kill_once() -> None:  # nothing runs on the log connection here: it dies unnoticed
        if not killed:
            killed.append(True)
            execute(engine_run, f"SELECT pg_terminate_backend({pids[0]})")

    async def log_then_die(task: TaskInput, ctx: RunnerContext) -> TaskOutcome:
        assert ctx.log_conn is not None
        log_conns.append(ctx.log_conn)
        start_run(ctx, task, AgentRole.EXPLORER)
        pids.append(ctx.log_conn.execute(text("SELECT pg_backend_pid()")).scalar_one())
        if where == "after a task's last write":
            kill_once()
        return TaskOutcome(ok=True)

    async def log_only(task: TaskInput, ctx: RunnerContext) -> TaskOutcome:
        start_run(ctx, task, AgentRole.SYSTEM)
        return TaskOutcome(ok=True)

    def die_in_gate(hotel_id: uuid.UUID, deps: gate.GateDeps) -> gate.GateResult:
        if where == "in the gate":
            kill_once()
        return evaluate(hotel_id, deps)

    monkeypatch.setattr(orch_mod.gate, "evaluate", die_in_gate)
    summary = run_pipeline(engine_run, tmp_path, fakes(explorer=log_then_die, system=log_only))

    assert killed and not summary.failed
    done = [t[1:] for t in tasks(engine_run) if t[0] in ("explorer", "system")]
    assert done == [("succeeded", 1)] * 4


def test_ac1_place_extracts_are_read_after_the_log_session_died_idle(
    engine_run: Engine, tmp_path: Path
) -> None:
    with engine_run.connect() as raw:
        log_conn = raw.execution_options(isolation_level="AUTOCOMMIT")
        orch = Orchestrator(
            engine=engine_run,
            log_conn=log_conn,
            settings=load_settings(),
            sources=load_sources(),
            neighborhoods=load_neighborhoods(),
            llm=RoutedLLM({}),
            fetcher=make_fetcher(log_conn, tmp_path),
        )
        kill_backend(engine_run, log_conn)

        assert isinstance(orch.places_snapshots(), SnapshotsMissing)


@pytest.mark.parametrize("then", ["uses the log connection", "fails on its own"])
def test_ac2_a_runner_keeps_its_error_when_the_log_session_dies_in_its_step(
    engine_run: Engine, tmp_path: Path, then: str
) -> None:
    add_hotel(engine_run)
    add_hotel(engine_run, SeedHotel(name="Zed Hotel", address="1 W 40th St"))
    killed: list[bool] = []

    class Dies(CodeRunner):
        role = AgentRole.EXPLORER
        version = "t"
        retryable_failure = True

        async def step(self, task: TaskInput, ctx: RunnerContext, t: ClaimTally) -> str | None:
            if killed:
                return None
            killed.append(True)
            assert ctx.log_conn is not None
            kill_backend(engine_run, ctx.log_conn)
            if then == "uses the log connection":
                ctx.log_conn.execute(text("SELECT 1"))
            raise RuntimeError("the real error")

    summary = run_pipeline(engine_run, tmp_path, fakes() | {AgentRole.EXPLORER: Dies()})

    assert not summary.failed
    expected = "OperationalError" if then == "uses the log connection" else "RuntimeError"
    errors = rows(
        engine_run,
        "SELECT last_error FROM pipeline.tasks WHERE last_error IS NOT NULL",
    )
    assert [e.split(":")[0] for (e,) in errors] == [expected]
    runs = rows(
        engine_run,
        "SELECT status::text, coalesce(error, '') FROM pipeline.agent_runs"
        " WHERE agent_version = 't' AND agent_role = 'explorer' ORDER BY started_at",
    )
    assert [status for status, _ in runs] == ["failed", "succeeded", "succeeded"]
    assert runs[0][1].startswith(expected)


def test_usage_limit_stops_the_run_and_does_not_burn_an_attempt(
    engine_run: Engine, tmp_path: Path
) -> None:
    add_hotel(engine_run)

    async def limit(task: TaskInput, ctx: RunnerContext) -> TaskOutcome:
        raise UsageLimitError("You've hit your 5-hour limit")

    with pytest.raises(UsageLimitError):
        run_pipeline(engine_run, tmp_path, fakes(explorer=limit))
    assert tasks(engine_run) == [("explorer", "queued", 0)]


def test_budget_stop_leaves_the_task_queued_for_the_next_run(
    engine_run: Engine, tmp_path: Path
) -> None:
    add_hotel(engine_run)
    s = load_settings()
    broke = s.model_copy(update={"budgets": s.budgets.model_copy(update={"run_usd": 0.0})})
    summary = run_pipeline(engine_run, tmp_path, fakes(), settings=broke)
    assert summary.budget_exhausted and tasks(engine_run) == [("explorer", "queued", 0)]
    assert not run_pipeline(engine_run, tmp_path, fakes()).budget_exhausted
    assert tasks(engine_run)[0] == ("explorer", "succeeded", 1)


def test_requeue_retires_claims_and_runs_the_role_again(engine_run: Engine, tmp_path: Path) -> None:
    hid = add_hotel(engine_run)
    run_pipeline(engine_run, tmp_path, fakes(explorer=claim_name))

    assert requeue(engine_run, hid, AgentRole.VERIFIER) is not None
    assert requeue(engine_run, hid, AgentRole.VERIFIER) is None  # already live
    assert one(engine_run, "SELECT status::text FROM core.hotels") == "verifying"
    runners = fakes()
    run_pipeline(engine_run, tmp_path, runners)
    verifier = runners[AgentRole.VERIFIER]
    assert isinstance(verifier, Fake) and verifier.calls[0].payload == {
        "recheck": True,
        "guidance": [],
    }

    assert requeue(engine_run, hid, AgentRole.EXPLORER) is not None
    assert one(engine_run, "SELECT status::text FROM evidence.claims") == "superseded"
    assert one(engine_run, "SELECT status::text FROM core.hotels") == "enriching"


# --------------------------------------------------------------------------- #
# gate writes
# --------------------------------------------------------------------------- #
def human_claim(engine: Engine, tmp_path: Path, hid: uuid.UUID, **kw: Any) -> None:
    """A correction by a person: accepted directly once the gate sees it."""
    with engine.begin() as conn:
        store = make_fetcher(conn, tmp_path).store
        quote = kw.pop("quote", QUOTE)
        snap = store.put(
            f"https://person-test.com/{kw.pop('page', uuid.uuid4())}",
            f"<p>{quote}</p>",
            "html",
            robots_allowed=True,
        )
        claim = NewClaim.model_validate(
            {
                "hotel_id": hid,
                "entity_type": EntityType.HOTEL,
                "entity_id": hid,
                "snapshot_id": snap.id,
                "evidence_excerpt": quote,
                "asserted_by": "tester",
                **kw,
            }
        )
        ClaimRepo(conn, store.text).add(claim)


def evaluate(engine: Engine, hid: uuid.UUID) -> gate.GateResult:
    return gate.evaluate(
        hid,
        gate.GateDeps(
            engine=engine,
            scoring=load_settings().scoring,
            sources=load_sources(),
            neighborhoods=load_neighborhoods(),
        ),
    )


def test_official_url_item_is_missing_deduped_and_closed_when_the_hotel_publishes(
    engine_run: Engine, tmp_path: Path
) -> None:
    hid = add_hotel(engine_run)
    human_claim(engine_run, tmp_path, hid, attribute="name", value="Hotel Edison", page="b")
    first = evaluate(engine_run, hid)
    evaluate(engine_run, hid)
    assert "official_url" not in first.failing  # optional: not a reason the hotel is stuck
    url_items = (
        "SELECT reason::text, claim_id IS NULL FROM pipeline.review_queue "
        "WHERE status = 'open' AND detail->>'attribute' = 'official_url'"
    )
    assert rows(engine_run, url_items) == [("missing", True)]  # one, not two


def test_gate_projects_supersedes_closes_reviews_and_logs(
    engine_run: Engine, tmp_path: Path
) -> None:
    hid = add_hotel(engine_run)
    human_claim(engine_run, tmp_path, hid, attribute="name", value="Hotel Edison", page="b")
    evaluate(engine_run, hid)
    open_rows = (
        "SELECT detail->>'attribute' FROM pipeline.review_queue WHERE status = 'open' ORDER BY 1"
    )
    first = [r[0] for r in rows(engine_run, open_rows)]
    assert "name" not in first and "address_line1" in first

    human_claim(engine_run, tmp_path, hid, attribute="address_line1", value="228 West 47th Street")
    # same confidence and tier as the old name claim: the source URL breaks the tie
    human_claim(
        engine_run,
        tmp_path,
        hid,
        attribute="name",
        value="The Edison",
        quote="The Edison",
        page="a",
    )
    evaluate(engine_run, hid)
    evaluate(engine_run, hid)

    assert [r[0] for r in rows(engine_run, open_rows)] == [
        a for a in first if a != "address_line1"
    ]  # no duplicates
    assert rows(
        engine_run,
        "SELECT status::text, resolved_by FROM pipeline.review_queue "
        "WHERE detail->>'attribute' = 'address_line1'",
    ) == [("approved", "gate")]
    assert rows(engine_run, "SELECT name, address_line1 FROM core.hotels") == [
        ("The Edison", "228 West 47th Street")
    ]
    assert rows(
        engine_run,
        "SELECT status::text, superseded_by IS NOT NULL FROM evidence.claims "
        "WHERE value = '\"Hotel Edison\"'",
    ) == [("superseded", True)]
    assert one(engine_run, "SELECT count(*) FROM pipeline.onboarding_decisions") == 3

    with engine_run.connect() as conn:
        report = explain(conn, "hotel-edison")
    assert report.decision is not None and report.status == "needs_review"
    by_field = {f.attribute: f for f in report.fields}
    assert (by_field["name"].status, by_field["name"].rule_id) == ("accepted", "human")
    assert (by_field["geo"].status, by_field["geo"].rule_id) == ("no_claim", "no_claim")
    assert "228 West 47th Street" in render(report)


def test_gate_apply_is_atomic(
    engine_run: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hid = add_hotel(engine_run)
    human_claim(engine_run, tmp_path, hid, attribute="name", value="Hotel Edison")

    def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("disk full")

    monkeypatch.setattr(gate.PublicationRepo, "append_decision", boom)
    with pytest.raises(RuntimeError):
        evaluate(engine_run, hid)
    assert one(engine_run, "SELECT status::text FROM evidence.claims") == "pending"
    assert one(engine_run, "SELECT status::text FROM core.hotels") == "discovered"


def test_queued_only_works_just_the_hotels_with_a_live_task(
    engine_run: Engine, tmp_path: Path
) -> None:
    queued = add_hotel(engine_run)
    add_hotel(engine_run, SeedHotel(name="The Pierre", address="2 E 61st St, New York, NY 10065"))
    assert requeue(engine_run, queued, AgentRole.EXPLORER) is not None
    runners = fakes()

    run_pipeline(
        engine_run, tmp_path, runners, options=RunOptions(skip_backoff=True, queued_only=True)
    )
    assert rows(
        engine_run,
        "SELECT h.slug, t.agent_role::text FROM pipeline.tasks t JOIN core.hotels h "
        "ON h.id = t.hotel_id ORDER BY 1, 2",
    ) == [("hotel-edison", "details"), ("hotel-edison", "explorer"), ("hotel-edison", "system")]
    assert one(engine_run, "SELECT status::text FROM core.hotels WHERE slug = 'the-pierre'") == (
        "discovered"
    )

    # every task done: nothing is queued any more, so a --queued run selects nobody
    again = run_pipeline(
        engine_run, tmp_path, runners, options=RunOptions(skip_backoff=True, queued_only=True)
    )
    assert again.gathered == 0


# --------------------------------------------------------------------------- #
# Room pass (spec 14)
# --------------------------------------------------------------------------- #
def test_room_pass_keeps_hotels_published_runs_verifier_and_gate_and_isolates_failures(
    engine_run: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from room_fakes import FakeHotel, overlay, publish

    # summaries (spec 09) and aspects are not this test's subject
    monkeypatch.setattr(
        orch_mod, "PASSES", tuple(p for p in PASSES if p.name not in {"summary", "aspects"})
    )
    good = FakeHotel("good-hotel", "Good Hotel", "1 West 30th Street", "goodhotel.example")
    bad = FakeHotel("bad-hotel", "Bad Hotel", "2 West 31st Street", "badhotel.example")
    sources = overlay(good.host, bad.host)
    ids = {h.slug: publish(engine_run, tmp_path, h, sources) for h in (good, bad)}
    seen: list[tuple[str, str, str]] = []  # (role, slug, hotel status when the role ran)

    def status_of(ctx: RunnerContext, hotel: uuid.UUID) -> tuple[str, str]:
        r = ctx.conn.execute(
            text("SELECT slug, status::text FROM core.hotels WHERE id = :h"), {"h": hotel}
        ).one()
        return r.slug, r.status

    quote = "Deluxe King: 310 sq ft with 1 King Bed, sleeps 2."

    async def room(task: TaskInput, ctx: RunnerContext) -> TaskOutcome:
        slug, status = status_of(ctx, task.hotel_id)
        seen.append(("room", slug, status))
        if slug == bad.slug:
            raise RuntimeError("boom")
        run = start_run(ctx, task, AgentRole.ROOM)
        snap = ctx.fetcher.store.put(good.rooms_url, f"<p>{quote}</p>", "html", robots_allowed=True)
        room_id = RoomTypeRepo(ctx.conn).add_candidate(task.hotel_id, "Deluxe King")
        ctx.recorder().record_claim(
            NewClaim(
                hotel_id=task.hotel_id,
                entity_type=EntityType.ROOM_TYPE,
                entity_id=room_id,
                attribute="name",
                value="Deluxe King",
                snapshot_id=snap.id,
                evidence_excerpt=quote,
                agent_run_id=run,
            )
        )
        return TaskOutcome(ok=True, claims_written=1)

    async def verifier(task: TaskInput, ctx: RunnerContext) -> TaskOutcome:
        slug, status = status_of(ctx, task.hotel_id)
        seen.append(("verifier", slug, status))
        return await check_nothing_found(task, ctx)

    async def details(task: TaskInput, ctx: RunnerContext) -> TaskOutcome:
        """An earlier pass of the same run: a pending claim the verifier then checks."""
        run = start_run(ctx, task, AgentRole.DETAILS)
        snap = ctx.fetcher.store.put(
            good.rooms_url, "<p>Good Hotel has 120 rooms.</p>", "html", robots_allowed=True
        )
        ctx.recorder().record_claim(
            NewClaim(
                hotel_id=task.hotel_id,
                entity_type=EntityType.HOTEL,
                entity_id=task.hotel_id,
                attribute="room_count",
                value="120",
                snapshot_id=snap.id,
                evidence_excerpt="Good Hotel has 120 rooms.",
                agent_run_id=run,
            )
        )
        return TaskOutcome(ok=True, claims_written=1)

    execute(
        engine_run,
        "INSERT INTO pipeline.tasks (agent_role, hotel_id, idempotency_key, status, finished_at)"
        f" VALUES ('explorer', '{ids[good.slug]}', 'x:good', 'succeeded', now())",
    )
    runners = fakes(verifier=verifier, details=details)
    runners[AgentRole.ROOM] = Fake(AgentRole.ROOM, room)
    summary = run_pipeline(engine_run, tmp_path, runners, settings=None)
    # the verifier ran again after the room pass (the earlier details pass used it too)
    assert [r for r, s, _ in seen if r == "verifier" and s == "good-hotel"] == ["verifier"] * 2
    assert (
        one(
            engine_run,
            "SELECT count(*) FROM evidence.verifications v JOIN evidence.claims c ON c.id = v.claim_id"
            " WHERE c.entity_type = 'room_type'",
        )
        == 1
    )
    assert not summary.failed
    # the room task ran for both; the crash was isolated to its own hotel
    assert {s for r, s, _ in seen if r == "room"} == {"bad-hotel", "good-hotel"}
    assert {st for _, _, st in seen} == {"published"}  # never marked verifying
    assert ("verifier", "good-hotel", "published") in seen
    assert not any(r == "verifier" and s == "bad-hotel" for r, s, _ in seen)
    assert rows(engine_run, "SELECT slug, status::text FROM core.hotels ORDER BY slug") == [
        ("bad-hotel", "published"),
        ("good-hotel", "published"),
    ]
    room_tasks = rows(
        engine_run,
        "SELECT h.slug, t.status::text FROM pipeline.tasks t JOIN core.hotels h ON h.id = t.hotel_id"
        " WHERE t.agent_role = 'room' ORDER BY 1",
    )
    assert room_tasks == [
        ("bad-hotel", "escalated"),
        ("good-hotel", "succeeded"),
    ]  # 3 crashes escalate
    # the gate ran on the hotel whose room claim was checked
    assert (
        one(
            engine_run,
            "SELECT count(*) FROM pipeline.onboarding_decisions WHERE hotel_id = :h"
            " AND created_at > now() - interval '1 minute'",
            h=ids[good.slug],
        )
        >= 1
    )
