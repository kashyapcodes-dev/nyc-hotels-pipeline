"""Raw-SQL builders for DB tests (tests may write SQL; application code may not)."""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from sqlalchemy import Connection, CursorResult, text
from sqlalchemy.exc import DBAPIError


def q(conn: Connection, sql: str, **params: Any) -> CursorResult[Any]:
    return conn.execute(text(sql), params)


def raises(conn: Connection, sql: str, match: str, **params: Any) -> None:
    with pytest.raises(DBAPIError, match=match), conn.begin_nested():
        q(conn, sql, **params)


def make_hotel(conn: Connection, slug: str = "test-hotel", status: str = "enriching") -> uuid.UUID:
    return q(
        conn,
        """INSERT INTO core.hotels (slug, dedupe_key, name, status)
           VALUES (:slug, :slug, 'Test Hotel', :status) RETURNING id""",
        slug=slug,
        status=status,
    ).scalar_one()


def make_run(conn: Connection, role: str, hotel_id: uuid.UUID | None = None) -> uuid.UUID:
    return q(
        conn,
        """INSERT INTO pipeline.agent_runs (agent_role, agent_version, prompt_version, model, trace_id, hotel_id)
           VALUES (:role, 'v0', 'p0', 'test-model', :trace, :hid) RETURNING id""",
        role=role,
        trace=uuid.uuid4().hex,
        hid=hotel_id,
    ).scalar_one()


def make_snapshot(
    conn: Connection, url: str, domain: str, source_type: str = "official_site", tier: int = 1
) -> int:
    sid = q(
        conn,
        """INSERT INTO evidence.sources (url, domain, source_type, trust_tier)
           VALUES (:u, :d, :t, :tier) RETURNING id""",
        u=url,
        d=domain,
        t=source_type,
        tier=tier,
    ).scalar_one()
    return q(
        conn, "INSERT INTO evidence.snapshots (source_id) VALUES (:s) RETURNING id", s=sid
    ).scalar_one()


def make_claim(
    conn: Connection,
    hotel_id: uuid.UUID,
    run_id: uuid.UUID,
    snap_id: int,
    attribute: str = "name",
    value: Any = "Test Hotel",
    entity_type: str = "hotel",
    entity_id: uuid.UUID | None = None,
    status: str = "pending",
) -> uuid.UUID:
    return q(
        conn,
        """INSERT INTO evidence.claims
             (hotel_id, entity_type, entity_id, attribute, value, snapshot_id, agent_run_id,
              evidence_excerpt, status)
           VALUES (:h, :et, :e, :a, CAST(:v AS jsonb), :s, :r, 'quote', :st) RETURNING id""",
        h=hotel_id,
        et=entity_type,
        e=entity_id or hotel_id,
        a=attribute,
        v=json.dumps(value),
        s=snap_id,
        r=run_id,
        st=status,
    ).scalar_one()


def verify(
    conn: Connection,
    claim_id: uuid.UUID,
    run_id: uuid.UUID,
    snap_id: int | None,
    verdict: str = "supports",
) -> uuid.UUID:
    return q(
        conn,
        """INSERT INTO evidence.verifications
             (claim_id, agent_run_id, evidence_snapshot_id, verdict, evidence_excerpt, confidence, rationale)
           VALUES (:c, :r, :s, :v, CASE WHEN CAST(:s AS bigint) IS NULL THEN NULL ELSE 'q' END, 0.85, 'x')
           RETURNING id""",
        c=claim_id,
        r=run_id,
        s=snap_id,
        v=verdict,
    ).scalar_one()


def make_task(
    conn: Connection, hotel_id: uuid.UUID, role: str, status: str = "succeeded"
) -> uuid.UUID:
    return q(
        conn,
        """INSERT INTO pipeline.tasks (agent_role, hotel_id, idempotency_key, status, finished_at)
           VALUES (:r, :h, :k, :s, CASE WHEN :done THEN now() END)
           RETURNING id""",
        r=role,
        h=hotel_id,
        k=f"{role}:{hotel_id}",
        s=status,
        done=status in ("succeeded", "escalated"),
    ).scalar_one()
