"""Task-queue helpers: build a task's payload and queue work directly (outside the views).

`payload` is the task's whole context (architecture §5). `requeue` repeats a role's finished
work; `refresh` renews accepted fields (spec 13); `enqueue_once` queues a pass's task unless one
is already live. The queue views turn into tasks in the orchestrator; nothing here decides what
is due.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any

from pydantic import JsonValue
from sqlalchemy import Connection, Engine

from nychotels.domain.models import AgentRole, ClaimStatus, Guidance, HotelStatus
from nychotels.pipeline.payloads import (
    DetailsPayload,
    ExplorerPayload,
    RefreshPayload,
    TaskPayload,
)
from nychotels.store.evidence_repo import ClaimReader, ClaimWriter
from nychotels.store.hotel_repo import HotelRepo, HotelRow
from nychotels.store.pipeline_repo import TaskRepo
from nychotels.store.review_repo import HintRepo


def _identity(conn: Connection, hotel: HotelRow, attribute: str) -> str | None:
    """The accepted value of an identity field, else the explorer's first live claim."""
    claims = ClaimReader(conn).live_for(hotel.id, attribute)
    accepted = [c for c in claims if c.status is ClaimStatus.ACCEPTED]
    agent = [c for c in claims if c.author_role is AgentRole.EXPLORER]
    best = (accepted or agent or [None])[0]
    return None if best is None else str(best.value)


def payload(
    conn: Connection,
    hotel: HotelRow,
    role: AgentRole,
    *,
    recheck: bool = False,
    refresh: RefreshPayload | None = None,
) -> dict[str, JsonValue]:
    """The task's whole context (architecture §5). Explorer, details and verifier tasks carry
    the hotel's active reviewer hints (§6); deactivated hints drop out. Details (spec 13) and
    room (spec 14) tasks get the name, the accepted (else seed) address and the
    accepted-or-claimed official URL. `recheck` and `refresh` add their key only when set."""
    extra: dict[str, Any] = {}
    if recheck:
        extra["recheck"] = True
    if refresh is not None:
        extra["refresh"] = refresh
    guidance = [
        Guidance(attribute=h.attribute, note=h.note, urls=h.urls)
        for h in HintRepo(conn).for_hotel(hotel.id)
    ]
    body: TaskPayload
    if role is AgentRole.EXPLORER:
        body = ExplorerPayload(
            name=hotel.name, seed_address=hotel.seed_address, guidance=guidance, **extra
        )
    elif role in (AgentRole.DETAILS, AgentRole.ROOM):
        accepted_address = [
            c
            for c in ClaimReader(conn).live_for(hotel.id, "address_line1")
            if c.status is ClaimStatus.ACCEPTED
        ]
        body = DetailsPayload(
            name=hotel.name,
            address=str(accepted_address[0].value) if accepted_address else hotel.seed_address,
            official_url=_identity(conn, hotel, "official_url"),
            guidance=guidance,
            **extra,
        )
    elif role is AgentRole.VERIFIER:
        body = TaskPayload(guidance=guidance, **extra)
    else:
        body = TaskPayload(**extra)
    return body.to_json()


def requeue(engine: Engine, hotel_id: uuid.UUID, role: AgentRole) -> uuid.UUID | None:
    """Repeat a role's finished work: retire its live claims and queue the task directly
    (the queue views would skip it). A `verifier` requeue retires nothing: it re-checks
    every live unaccepted explorer claim (narrowed to the hints' fields). None when that
    task is already live."""
    with engine.begin() as conn:
        hotels = HotelRepo(conn)
        hotel = hotels.get(hotel_id)
        tasks = TaskRepo(conn)
        if any(t.agent_role is role for t in tasks.live_for(hotel_id)):
            return None
        body = payload(conn, hotel, role, recheck=role is AgentRole.VERIFIER)
        if role is AgentRole.VERIFIER:
            hotels.reopen(hotel_id, HotelStatus.VERIFYING)
        else:
            ClaimWriter(conn).supersede_for_role(hotel_id, role)
            hotels.reopen(hotel_id, HotelStatus.ENRICHING)
        return tasks.enqueue(hotel_id, role, body, None)


def refresh(
    engine: Engine,
    hotel_id: uuid.UUID,
    role: AgentRole,
    attributes: Sequence[str],
    *,
    claim_ids: Sequence[uuid.UUID] = (),
    pipeline_run_id: uuid.UUID | None = None,
) -> uuid.UUID | None:
    """Renew accepted fields (spec 13): queue `role` directly for these fields only, with
    payload `refresh`. Nothing is retired and the hotel's status is left alone: the accepted
    claim stays accepted until the gate accepts a replacement (which supersedes it). A
    `verifier` with `claim_ids` re-checks those accepted claims for fresh evidence. None when
    that role already has a live task. `requeue` is unchanged."""
    with engine.begin() as conn:
        hotel = HotelRepo(conn).get(hotel_id)
        tasks = TaskRepo(conn)
        if any(t.agent_role is role for t in tasks.live_for(hotel_id)):
            return None
        ask = RefreshPayload(attributes=sorted(set(attributes)), claim_ids=list(claim_ids))
        body = payload(conn, hotel, role, refresh=ask)
        return tasks.enqueue(hotel_id, role, body, pipeline_run_id)


def enqueue_once(
    engine: Engine,
    hotel: HotelRow,
    role: AgentRole,
    run_id: uuid.UUID,
    enqueued: set[tuple[uuid.UUID, AgentRole]],
) -> None:
    """Queue this hotel's `role` task unless one is live, once per run (`enqueued` guards)."""
    if (hotel.id, role) in enqueued:
        return
    with engine.begin() as conn:
        tasks = TaskRepo(conn)
        if not any(t.agent_role is role for t in tasks.live_for(hotel.id)):
            tasks.enqueue(hotel.id, role, payload(conn, hotel, role), run_id)
        enqueued.add((hotel.id, role))
