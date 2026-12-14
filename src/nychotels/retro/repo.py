"""`ops.retro_findings`: insert, list and the owner's decisions. Retro's only domain-adjacent
write. Transitions: open -> accepted (optional commit) or open -> dismissed (note required); an
accepted finding without a commit may get one once; nothing else changes. The DB trigger enforces
the same (decided rows are never deleted, content columns never change)."""

from __future__ import annotations

import json
import re
import uuid
from typing import Any

from sqlalchemy import Connection, text

from nychotels.agents.retro.schemas import Category, EvalCaseSkeleton
from nychotels.retro.models import Finding, Status, StoredFinding

MIN_ID_CHARS = 8
_COLS = (
    "id, batch, category, title, recommendation, evidence, eval_case_skeleton, status,"
    " decided_at, note, applied_commit, created_at"
)


class RetroError(ValueError):
    """A refused request (bad id, forbidden transition); the message is for the owner."""


def _stored(r: Any) -> StoredFinding:
    return StoredFinding(
        id=r.id,
        batch=r.batch,
        category=Category(r.category),
        title=r.title,
        recommendation=r.recommendation,
        signal_ids=list(r.evidence["signal_ids"]),
        trace_ids=list(r.evidence["trace_ids"]),
        eval_case_skeleton=None
        if r.eval_case_skeleton is None
        else EvalCaseSkeleton.model_validate(r.eval_case_skeleton),
        status=Status(r.status),
        decided_at=r.decided_at,
        note=r.note,
        applied_commit=r.applied_commit,
        created_at=r.created_at,
    )


def count(conn: Connection, batch: str) -> int:
    return conn.execute(
        text("SELECT count(*) FROM ops.retro_findings WHERE batch = :b"), {"b": batch}
    ).scalar_one()


def delete_open(conn: Connection, batch: str) -> int:
    """`run --force`: drop the batch's open findings. Decided ones stay (a trigger insists)."""
    return conn.execute(
        text("DELETE FROM ops.retro_findings WHERE batch = :b AND status = 'open'"), {"b": batch}
    ).rowcount


def insert(
    conn: Connection, batch: str, findings: list[Finding], agent_run_id: uuid.UUID | None
) -> list[uuid.UUID]:
    ids: list[uuid.UUID] = []
    for f in findings:
        skeleton = f.eval_case_skeleton
        ids.append(
            conn.execute(
                text(
                    "INSERT INTO ops.retro_findings (batch, category, title, recommendation,"
                    " evidence, eval_case_skeleton, agent_run_id)"
                    " VALUES (:batch, :category, :title, :rec, CAST(:evidence AS jsonb),"
                    " CAST(:skeleton AS jsonb), :run) RETURNING id"
                ),
                {
                    "batch": batch,
                    "category": f.category.value,
                    "title": f.title,
                    "rec": f.recommendation,
                    "evidence": json.dumps({"signal_ids": f.signal_ids, "trace_ids": f.trace_ids}),
                    "skeleton": None if skeleton is None else skeleton.model_dump_json(),
                    "run": agent_run_id,
                },
            ).scalar_one()
        )
    return ids


def list_findings(
    conn: Connection, batch: str | None = None, status: Status | None = None
) -> list[StoredFinding]:
    rows = conn.execute(
        text(
            f"SELECT {_COLS} FROM ops.retro_findings"
            " WHERE (CAST(:b AS text) IS NULL OR batch = :b)"
            " AND (CAST(:s AS text) IS NULL OR status = :s) ORDER BY batch, created_at, id"
        ),
        {"b": batch, "s": status.value if status else None},
    ).all()
    return [_stored(r) for r in rows]


def resolve(conn: Connection, prefix: str) -> StoredFinding:
    """The one finding whose id starts with `prefix` (at least 8 hex characters)."""
    p = prefix.strip().lower()
    if len(p) < MIN_ID_CHARS or not re.fullmatch(r"[0-9a-f-]+", p):
        raise RetroError(f"id prefix must be at least {MIN_ID_CHARS} hex characters")
    rows = conn.execute(
        text(f"SELECT {_COLS} FROM ops.retro_findings WHERE id::text LIKE :p"), {"p": p + "%"}
    ).all()
    if not rows:
        raise RetroError(f"no finding with id starting {p}")
    if len(rows) > 1:
        raise RetroError(f"id prefix {p} is ambiguous ({len(rows)} findings)")
    return _stored(rows[0])


def accept(conn: Connection, prefix: str, commit: str | None = None) -> StoredFinding:
    """Record the owner's decision; accepting applies nothing."""
    f = resolve(conn, prefix)
    sha = (commit or "").strip() or None
    if f.status is Status.OPEN:
        conn.execute(
            text(
                "UPDATE ops.retro_findings SET status = 'accepted', decided_at = now(),"
                " applied_commit = :c WHERE id = :i AND status = 'open'"
            ),
            {"c": sha, "i": f.id},
        )
    elif f.status is Status.ACCEPTED and f.applied_commit is None and sha:
        conn.execute(
            text(
                "UPDATE ops.retro_findings SET applied_commit = :c"
                " WHERE id = :i AND applied_commit IS NULL"
            ),
            {"c": sha, "i": f.id},
        )
    else:
        raise RetroError(f"finding {str(f.id)[:8]} is already {f.status.value}")
    return resolve(conn, str(f.id))


def dismiss(conn: Connection, prefix: str, note: str) -> StoredFinding:
    if not note.strip():
        raise RetroError("dismiss needs a non-empty --note")
    f = resolve(conn, prefix)
    if f.status is not Status.OPEN:
        raise RetroError(f"finding {str(f.id)[:8]} is already {f.status.value}")
    conn.execute(
        text(
            "UPDATE ops.retro_findings SET status = 'dismissed', decided_at = now(), note = :n"
            " WHERE id = :i AND status = 'open'"
        ),
        {"n": note.strip(), "i": f.id},
    )
    return resolve(conn, str(f.id))
