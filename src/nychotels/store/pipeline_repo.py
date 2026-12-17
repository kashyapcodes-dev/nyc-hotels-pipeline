"""Pipeline repositories: agent runs, pipeline runs, tasks and the queue views (the `pipeline` schema).

Each repository takes an open SQLAlchemy Connection; the caller owns the transaction.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum

from pydantic import JsonValue
from sqlalchemy import (
    Connection,
    delete,
    func,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import insert

from nychotels.domain.base import FrozenModel
from nychotels.domain.models import (
    AgentRole,
    AgentRunEnd,
    AgentRunStart,
    EntityType,
    PlaceKind,
    RunStatus,
    RunTrigger,
    TaskStatus,
)
from nychotels.store.db import recover
from nychotels.store.models import (
    AgentRun,
    PipelineRun,
    Task,
)
from nychotels.store.windows import with_refresh_window, with_review_window


class AgentRunRepo:
    """pipeline.agent_runs. Satisfies the harness `RunLog` protocol (structurally: store
    does not import harness)."""

    def __init__(self, conn: Connection) -> None:
        self.conn = conn

    def start(self, run: AgentRunStart) -> uuid.UUID:
        return self.conn.execute(
            insert(AgentRun).values(**run.model_dump()).returning(AgentRun.id)
        ).scalar_one()

    def role(self, run_id: uuid.UUID) -> AgentRole | None:
        return self.conn.execute(
            select(AgentRun.agent_role).where(AgentRun.id == run_id)
        ).scalar_one_or_none()

    def finish(self, run_id: uuid.UUID, end: AgentRunEnd) -> None:
        """Close a running row. Also called while an error propagates, so a session lost during
        the run is replaced first: the write must not replace that error or leave the row
        `running`."""
        recover(self.conn)
        updated = self.conn.execute(
            update(AgentRun)
            .where(AgentRun.id == run_id, AgentRun.status == RunStatus.RUNNING)
            .values(**end.model_dump(), ended_at=func.now())
        ).rowcount
        if updated != 1:
            raise ValueError(f"agent run {run_id} is not running")


class PipelineRunRepo:
    def __init__(self, conn: Connection) -> None:
        self.conn = conn

    def start(
        self, trigger: RunTrigger, git_sha: str | None, config: dict[str, JsonValue]
    ) -> uuid.UUID:
        return self.conn.execute(
            insert(PipelineRun)
            .values(trigger=trigger, git_sha=git_sha, config=config)
            .returning(PipelineRun.id)
        ).scalar_one()

    def finish(self, run_id: uuid.UUID) -> None:
        self.conn.execute(
            update(PipelineRun).where(PipelineRun.id == run_id).values(finished_at=func.now())
        )

    def spent_usd(self, run_id: uuid.UUID) -> float:
        total = self.conn.execute(
            select(func.coalesce(func.sum(AgentRun.cost_usd), 0)).where(
                AgentRun.pipeline_run_id == run_id
            )
        ).scalar_one()
        return float(total)

    def batch_spend(self) -> dict[str, float]:
        """`ops.v_batch_spend` (spec 23): agent_runs cost per seed batch; a batch with no runs is absent."""
        rows = self.conn.execute(text("SELECT seed_batch, cost_usd FROM ops.v_batch_spend"))
        return {b: float(c) for b, c in rows}


class TaskRow(FrozenModel):
    id: uuid.UUID
    hotel_id: uuid.UUID
    agent_role: AgentRole
    payload: dict[str, JsonValue]
    status: TaskStatus
    attempts: int
    run_after: datetime
    lease_expires_at: datetime | None


_TASK_COLS = (
    Task.id,
    Task.hotel_id,
    Task.agent_role,
    Task.payload,
    Task.status,
    Task.attempts,
    Task.run_after,
    Task.lease_expires_at,
)


class TaskRepo:
    """pipeline.tasks. Claim, complete and fail go through the SQL queue functions."""

    def __init__(self, conn: Connection) -> None:
        self.conn = conn

    def enqueue(
        self,
        hotel_id: uuid.UUID,
        role: AgentRole,
        payload: dict[str, JsonValue],
        pipeline_run_id: uuid.UUID | None,
    ) -> uuid.UUID | None:
        """Insert a `queued` task; None when this (role, hotel) already has a live one."""
        stmt = (
            insert(Task)
            .values(
                hotel_id=hotel_id,
                agent_role=role,
                payload=payload,
                pipeline_run_id=pipeline_run_id,
                idempotency_key=f"{role}:{hotel_id}",
            )
            .on_conflict_do_nothing(
                index_elements=["idempotency_key"],
                index_where=text("status IN ('queued', 'running')"),
            )
            .returning(Task.id)
        )
        return self.conn.execute(stmt).scalar_one_or_none()

    def live_for(self, hotel_id: uuid.UUID) -> list[TaskRow]:
        """Queued and running tasks of a hotel, in the order they will be claimed."""
        query = (
            select(*_TASK_COLS)
            .where(
                Task.hotel_id == hotel_id,
                Task.status.in_([TaskStatus.QUEUED, TaskStatus.RUNNING]),
            )
            .order_by(Task.run_after, Task.created_at)
        )
        return [TaskRow.model_validate(r._mapping) for r in self.conn.execute(query)]

    def claim(self, role: AgentRole, worker: str, hotel_id: uuid.UUID) -> uuid.UUID | None:
        """`claim_next_task` for one hotel (also reclaims expired leases). Needs a real
        transaction: tasks of other hotels it hands out first are put back before commit."""
        others: list[uuid.UUID] = []
        claimed: uuid.UUID | None = None
        while claimed is None:
            row = self.conn.execute(
                text(
                    "SELECT id, hotel_id FROM pipeline.claim_next_task("
                    "CAST(:role AS pipeline.agent_role), :worker)"
                ),
                {"role": role.value, "worker": worker},
            ).one()
            if row.id is None:
                break
            if row.hotel_id == hotel_id:
                claimed = row.id
            else:
                others.append(row.id)
        for task_id in others:
            self.release(task_id)
        return claimed

    def now(self) -> datetime:
        """The database's clock, which sets `run_after` and leases."""
        return self.conn.execute(select(func.now())).scalar_one()

    def get(self, task_id: uuid.UUID) -> TaskRow:
        row = self.conn.execute(select(*_TASK_COLS).where(Task.id == task_id)).one()
        return TaskRow.model_validate(row._mapping)

    def release(self, task_id: uuid.UUID) -> None:
        """Hand back a claimed task that was never run: no attempt is counted."""
        self.conn.execute(
            update(Task)
            .where(Task.id == task_id, Task.status == TaskStatus.RUNNING)
            .values(
                status=TaskStatus.QUEUED,
                attempts=Task.attempts - 1,
                locked_by=None,
                lease_expires_at=None,
            )
        )

    def drop_queued(self, hotel_id: uuid.UUID) -> int:
        """Withdraw a hotel's unstarted tasks (it was rejected). Agent runs of earlier
        attempts keep their rows and cost (`task_id` set null)."""
        return self.conn.execute(
            delete(Task).where(Task.hotel_id == hotel_id, Task.status == TaskStatus.QUEUED)
        ).rowcount

    def complete(self, task_id: uuid.UUID) -> None:
        self.conn.execute(text("SELECT pipeline.complete_task(:t)"), {"t": task_id})

    def fail(self, task_id: uuid.UUID, error: str) -> TaskStatus:
        """Backoff, or `escalated` plus a review row after the last attempt."""
        status = self.conn.execute(
            text("SELECT pipeline.fail_task(:t, :e)"), {"t": task_id, "e": error}
        ).scalar_one()
        return TaskStatus(status)

    def make_ready(self, hotel_id: uuid.UUID) -> None:
        """Skip backoff (replay: nothing to wait for)."""
        self.conn.execute(
            update(Task)
            .where(Task.hotel_id == hotel_id, Task.status == TaskStatus.QUEUED)
            .values(run_after=func.now())
        )


class ReverifyRow(FrozenModel):
    """One accepted claim due for refresh (`pipeline.v_queue_reverify`)."""

    hotel_id: uuid.UUID
    slug: str
    claim_id: uuid.UUID
    entity_type: EntityType
    entity_id: uuid.UUID
    attribute: str
    owner_role: AgentRole
    expires_at: datetime
    place_kind: PlaceKind | None = None  # set for a nearby_place claim (spec 15)


class QueueView(StrEnum):
    """The per-hotel `v_queue_*` views `QueueRepo.hotels` reads (value = the view)."""

    ROOM = "pipeline.v_queue_room"  # spec 14
    PLACES = "pipeline.v_queue_places"  # spec 15
    SUMMARY = "pipeline.v_queue_summary"  # spec 09
    ASPECTS = "pipeline.v_queue_aspects"  # spec 18


class QueueRepo:
    """The `v_queue_*` views: what work exists."""

    def __init__(self, conn: Connection) -> None:
        self.conn = conn

    def enrichment_roles(self, hotel_id: uuid.UUID) -> set[AgentRole]:
        """Gatherer roles with work for this hotel (the caller orders them)."""
        rows = self.conn.execute(
            text("SELECT agent_role::text FROM pipeline.v_queue_enrichment WHERE hotel_id = :h"),
            {"h": hotel_id},
        ).scalars()
        return {AgentRole(r) for r in rows}

    def reverify(self, window_days: int, hotel_id: uuid.UUID | None = None) -> list[ReverifyRow]:
        """`v_queue_reverify` (spec 13) with the window set for this transaction, by hotel
        slug then field."""
        with_refresh_window(self.conn, window_days)
        sql = (
            "SELECT q.hotel_id, h.slug, q.claim_id, q.entity_type::text AS entity_type,"
            " q.entity_id, q.attribute, q.owner_role::text AS owner_role, q.expires_at,"
            " q.place_kind"
            " FROM pipeline.v_queue_reverify q JOIN core.hotels h ON h.id = q.hotel_id"
            + (" WHERE q.hotel_id = :h" if hotel_id is not None else "")
            + " ORDER BY h.slug, q.attribute, q.claim_id"
        )
        rows = self.conn.execute(text(sql), {"h": hotel_id})
        return [ReverifyRow.model_validate(r._mapping) for r in rows]

    def needs_verification(self, hotel_id: uuid.UUID) -> bool:
        return self._has("pipeline.v_queue_verification", hotel_id)

    def ready_for_gate(self, hotel_id: uuid.UUID) -> bool:
        return self._has("pipeline.v_queue_gate", hotel_id)

    def hotels(self, view: QueueView, *, days: int | None = None) -> list[uuid.UUID]:
        """Published hotels in a per-hotel queue view, by slug (narrow with
        `HotelRepo.scoped`). `days`:
        the review window for `SUMMARY` (the view defaults to 730 without it), the age in days
        for `ASPECTS` (required: never run, or last succeeded run older than that)."""
        sql = (
            f"SELECT q.hotel_id, h.slug FROM {view.value} q JOIN core.hotels h ON h.id = q.hotel_id"
        )
        params: dict[str, int] = {}
        if view is QueueView.ASPECTS:
            if days is None:
                raise ValueError("the aspects queue needs `days`")
            sql += (
                " WHERE q.last_run_at IS NULL OR q.last_run_at < now() - make_interval(days => :d)"
            )
            params = {"d": days}
        elif view is QueueView.SUMMARY and days is not None:
            with_review_window(self.conn, days)
        rows = self.conn.execute(text(sql + " ORDER BY h.slug"), params).all()
        return [r.hotel_id for r in rows]

    def _has(self, view: str, hotel_id: uuid.UUID) -> bool:
        found = self.conn.execute(
            text(f"SELECT 1 FROM {view} WHERE hotel_id = :h LIMIT 1"), {"h": hotel_id}
        ).scalar_one_or_none()
        return found is not None
