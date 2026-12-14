"""Audit inserts and reads (spec 12). Append-only: this module never updates or deletes.

`audit.claim_events` is written by a DB trigger, not here; this repo writes review views and
review events, backfills best-effort history, and reads the `ops` views for the report.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import JsonValue
from sqlalchemy import Connection, bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID

from nychotels.domain.audit import ReviewEvent
from nychotels.domain.base import FrozenModel


class OpsView(StrEnum):
    """The `ops` schema views the report reads (value = view name). The only names `report` can
    put in SQL."""

    BATCH_KPIS = "v_batch_kpis"
    FIELD_INTERVENTIONS = "v_field_interventions"
    DOMAIN_CORRECTIONS = "v_domain_corrections"


class ClosedItem(FrozenModel):
    """A resolved review-queue item that has no `audit.review_events` row yet (backfill)."""

    id: uuid.UUID
    hotel_id: uuid.UUID | None
    attribute: str | None
    status: str
    resolved_by: str | None
    resolution_note: str | None
    corrected_value: JsonValue
    resolved_at: datetime | None
    reason: str


class AuditRepo:
    def __init__(self, conn: Connection) -> None:
        self.conn = conn

    # ----------------------------------------------------------------- writes
    def log_view(self, item_id: uuid.UUID, hotel_id: uuid.UUID | None, actor: str) -> None:
        self.conn.execute(
            text(
                "INSERT INTO audit.review_views (review_queue_id, hotel_id, actor)"
                " VALUES (:i, :h, :a)"
            ),
            {"i": item_id, "h": hotel_id, "a": actor},
        )

    def first_viewed_at(self, item_id: uuid.UUID) -> datetime | None:
        return self.conn.execute(
            text("SELECT min(viewed_at) FROM audit.review_views WHERE review_queue_id = :i"),
            {"i": item_id},
        ).scalar_one()

    def add_review_event(self, e: ReviewEvent) -> None:
        stmt = text(
            """INSERT INTO audit.review_events
               (review_queue_id, hotel_id, attribute, action, chosen_claim_id, human_claim_id,
                human_value, rejected_claim_ids, reason_tag, note, auto_class, first_viewed_at,
                resolved_at, closed_item_ids, actor, backfilled)
               VALUES (:item, :hotel, :attribute, :action, :chosen, :human, :value, :rejected,
                :tag, :note, :auto, :first, coalesce(:at, now()), :closed, :actor, :backfilled)"""
        ).bindparams(
            bindparam("value", type_=JSONB),
            bindparam("rejected", type_=ARRAY(UUID(as_uuid=True))),
            bindparam("closed", type_=ARRAY(UUID(as_uuid=True))),
        )
        first = e.first_viewed_at or self.first_viewed_at(e.review_queue_id)
        self.conn.execute(
            stmt,
            {
                "item": e.review_queue_id,
                "hotel": e.hotel_id,
                "attribute": e.attribute,
                "action": e.action.value,
                "chosen": e.chosen_claim_id,
                "human": e.human_claim_id,
                "value": e.human_value,
                "rejected": e.rejected_claim_ids,
                "tag": e.reason_tag.value if e.reason_tag else None,
                "note": e.note,
                "auto": e.auto_class.value if e.auto_class else None,
                "first": first,
                "at": e.resolved_at,
                "closed": e.closed_item_ids,
                "actor": e.actor,
                "backfilled": e.backfilled,
            },
        )

    # --------------------------------------------------------------- backfill
    def backfill_claim_events(self) -> int:
        """One event per claim that has none: new_status = its current status."""
        return self.conn.execute(
            text(
                """INSERT INTO audit.claim_events
                   (claim_id, hotel_id, attribute, new_status, new_confidence, actor, at, backfilled)
                   SELECT c.id, c.hotel_id, c.attribute, c.status, c.confidence, 'backfill',
                          c.updated_at, true
                   FROM evidence.claims c
                   WHERE NOT EXISTS (SELECT 1 FROM audit.claim_events e WHERE e.claim_id = c.id)"""
            )
        ).rowcount

    def closed_items_without_event(self) -> list[ClosedItem]:
        rows = self.conn.execute(
            text(
                """SELECT q.id, q.hotel_id, q.detail->>'attribute' AS attribute, q.status::text AS status,
                          q.resolved_by, q.resolution_note, q.corrected_value, q.resolved_at, q.reason::text AS reason
                   FROM pipeline.review_queue q
                   WHERE q.status <> 'open'
                     AND NOT EXISTS (SELECT 1 FROM audit.review_events e WHERE e.review_queue_id = q.id)
                   ORDER BY q.resolved_at, q.id"""
            )
        )
        return [ClosedItem.model_validate(r._mapping) for r in rows]

    def human_claim_near(
        self, hotel_id: uuid.UUID, attribute: str, reviewer: str, before: datetime
    ) -> tuple[uuid.UUID, Any] | None:
        """The reviewer's latest claim on the field at or before the resolution (best effort)."""
        row = self.conn.execute(
            text(
                """SELECT id, value FROM evidence.claims
                   WHERE hotel_id = :h AND attribute = :a AND asserted_by = :r AND created_at <= :t
                   ORDER BY created_at DESC LIMIT 1"""
            ),
            {"h": hotel_id, "a": attribute, "r": reviewer, "t": before},
        ).one_or_none()
        return None if row is None else (row.id, row.value)

    def agent_claims(self, hotel_id: uuid.UUID, attribute: str) -> list[tuple[uuid.UUID, Any]]:
        rows = self.conn.execute(
            text(
                """SELECT id, value FROM evidence.claims
                   WHERE hotel_id = :h AND attribute = :a AND asserted_by IS NULL
                   ORDER BY created_at, id"""
            ),
            {"h": hotel_id, "a": attribute},
        )
        return [(r.id, r.value) for r in rows]

    # ----------------------------------------------------------------- report
    def report(self, view: OpsView, batch: str | None = None) -> list[dict[str, Any]]:
        """Rows of one `ops` view, optionally one batch (batch KPIs only)."""
        sql = f"SELECT * FROM ops.{OpsView(view).value}"
        params: dict[str, Any] = {}
        if batch is not None and view is OpsView.BATCH_KPIS:
            sql += " WHERE seed_batch = :b"
            params["b"] = batch
        order = {
            OpsView.BATCH_KPIS: "seed_batch",
            OpsView.FIELD_INTERVENTIONS: "attribute",
        }.get(view, "overridden_claims DESC, domain")
        return [
            dict(r._mapping) for r in self.conn.execute(text(f"{sql} ORDER BY {order}"), params)
        ]
