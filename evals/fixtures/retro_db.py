"""Retro fixture loader (spec 22): spec 12 audit rows for fictional batches in a throwaway DB.

One helper for the `retro_grounding` suite, the retro unit tests and the replay e2e. It writes raw
SQL as the owner (setup only; no product path does) and plants known patterns in batch `fx1`
(`fx0` is the earlier batch, for the KPI comparison):

- source domain `wrong.example`: 5 agent `official_url` claims overridden by human claims;
- field `postal_code`: 4 human claims, every one `agent_had_it`;
- 3 escalated explorer tasks; 3 expensive verifier runs among 8 cheap ones.

Fixed ids and trace ids, so the signals (and so the model request) are the same on every run.
`SECRET_*` strings sit in the places the retro module must never read; tests assert they never
reach a signal or a prompt.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import Connection, text

NAMESPACE = uuid.UUID("5e1f0c6a-19c4-4d8e-9a19-0000000c4a72")
BATCH = "fx1"
PREVIOUS = "fx0"
SECRET_NOTE = "SECRET-NOTE-TEXT"
SECRET_VALUE = "https://secret-value.example/private-path"
SECRET_NAME = "Quillfeather Arms"


def _id(*parts: object) -> uuid.UUID:
    return uuid.uuid5(NAMESPACE, "/".join(str(p) for p in parts))


def trace(name: str) -> str:
    return _id("trace", name).hex


def _q(conn: Connection, sql: str, **params: object) -> None:
    conn.execute(text(sql), params)


def _hotel(conn: Connection, slug: str, batch: str, status: str, created: datetime) -> uuid.UUID:
    hid = _id("hotel", slug)
    _q(
        conn,
        "INSERT INTO core.hotels (id, slug, dedupe_key, name, status, seed_batch, created_at)"
        " VALUES (:i, :s, :s, :n, :st, :b, :c)",
        i=hid, s=slug, n=f"{SECRET_NAME} {slug}", st=status, b=batch, c=created,
    )  # fmt: skip
    return hid


def _run(conn: Connection, name: str, role: str, hotel: uuid.UUID, cost: float = 0.01,
         task: uuid.UUID | None = None) -> uuid.UUID:  # fmt: skip
    rid = _id("run", name)
    _q(
        conn,
        "INSERT INTO pipeline.agent_runs (id, agent_role, agent_version, prompt_version, model,"
        " hotel_id, task_id, trace_id, status, cost_usd, error)"
        " VALUES (:i, CAST(:r AS pipeline.agent_role), 'v0', 'p0', 'fixture-model', :h, :t, :tr,"
        " 'succeeded', :c, :e)",
        i=rid, r=role, h=hotel, t=task, tr=trace(name), c=cost, e=SECRET_NOTE,
    )  # fmt: skip
    return rid


def _claim(conn: Connection, name: str, hotel: uuid.UUID, attribute: str, domain: str,
           run: uuid.UUID) -> uuid.UUID:  # fmt: skip
    cid = _id("claim", name)
    _q(
        conn,
        "INSERT INTO evidence.sources (url, domain, source_type, trust_tier)"
        " VALUES (:u, :d, 'official_site', 1) ON CONFLICT DO NOTHING",
        u=f"https://{domain}/{name}", d=domain,
    )  # fmt: skip
    snap = conn.execute(
        text(
            "INSERT INTO evidence.snapshots (source_id) SELECT id FROM evidence.sources"
            " WHERE url = :u RETURNING id"
        ),
        {"u": f"https://{domain}/{name}"},
    ).scalar_one()
    _q(
        conn,
        "INSERT INTO evidence.claims (id, hotel_id, entity_type, entity_id, attribute, value,"
        " snapshot_id, agent_run_id, evidence_excerpt)"
        " VALUES (:i, :h, 'hotel', :h, :a, CAST(:v AS jsonb), :s, :r, :x)",
        i=cid, h=hotel, a=attribute, v=json.dumps(SECRET_VALUE), s=snap, r=run, x=SECRET_VALUE,
    )  # fmt: skip
    return cid


def _event(conn: Connection, name: str, hotel: uuid.UUID, attribute: str, action: str,
           auto_class: str, reason: str, chosen: uuid.UUID | None,
           rejected: list[uuid.UUID]) -> None:  # fmt: skip
    _q(
        conn,
        "INSERT INTO audit.review_events (review_queue_id, hotel_id, attribute, action,"
        " chosen_claim_id, human_claim_id, rejected_claim_ids, reason_tag, note, auto_class,"
        " first_viewed_at, resolved_at, actor)"
        " VALUES (:q, :h, :a, :act, :ch, :hc, :rej, :rt, :n, :ac, :fv, :ra, 'reviewer1')",
        q=_id("queue", name), h=hotel, a=attribute, act=action, ch=chosen, hc=_id("human", name),
        rej=rejected, rt=reason, n=SECRET_NOTE, ac=auto_class,
        fv=datetime(2026, 11, 1, 12, 0, tzinfo=UTC),
        ra=datetime(2026, 11, 1, 12, 4, tzinfo=UTC),
    )  # fmt: skip


def load_retro_fixture(conn: Connection) -> None:
    """Insert batches `fx0` (2 hotels) and `fx1` (6 hotels) with the planted patterns."""
    t0 = datetime(2026, 10, 1, tzinfo=UTC)
    old = [_hotel(conn, f"fx0-{i}", PREVIOUS, "published", t0) for i in range(2)]
    for h in old:
        _run(conn, f"old-{h}", "explorer", h)
    hotels = [
        _hotel(conn, f"fx1-{i}", BATCH, "published" if i < 5 else "needs_review",
               t0 + timedelta(days=30))
        for i in range(6)
    ]  # fmt: skip
    for i, h in enumerate(hotels):
        run = _run(conn, f"explore-{i}", "explorer", h)
        if i < 5:  # official_url from wrong.example, overridden by a human
            claim = _claim(conn, f"url-{i}", h, "official_url", "wrong.example", run)
            _event(conn, f"url-{i}", h, "official_url", "correct", "agent_wrong",
                   "agent_wrong_value", None, [claim])  # fmt: skip
        if i < 4:  # postal_code: the agent had it, a human approved
            claim = _claim(conn, f"zip-{i}", h, "postal_code", "right.example", run)
            _event(conn, f"zip-{i}", h, "postal_code", "approve", "agent_had_it",
                   "agent_right_insufficient_sources", claim, [])  # fmt: skip
    for i in range(3):  # escalated explorer tasks, one failed run each
        task = _id("task", i)
        _q(
            conn,
            "INSERT INTO pipeline.tasks (id, agent_role, hotel_id, idempotency_key, status,"
            " attempts) VALUES (:i, 'explorer', :h, :k, 'escalated', 3)",
            i=task, h=hotels[i], k=f"explorer:{hotels[i]}",
        )  # fmt: skip
        _run(conn, f"failed-{i}", "explorer", hotels[i], task=task)
    for i in range(11):  # verifier runs: 8 cheap, 3 expensive
        _run(conn, f"verify-{i}", "verifier", hotels[i % 6], cost=0.01 if i < 8 else 0.50)
