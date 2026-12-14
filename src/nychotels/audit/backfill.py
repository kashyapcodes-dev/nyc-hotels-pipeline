"""Best-effort history for databases that predate the audit trail (spec 12).

Idempotent: a claim with any event, and a closed review item with any review event, are
skipped. Rows are flagged `backfilled`; reason tag and first view are unknown (NULL).
Gate decisions already live in `pipeline.onboarding_decisions` and are not copied.
"""

from __future__ import annotations

import uuid

from pydantic import BaseModel, ConfigDict
from sqlalchemy import Engine

from nychotels.audit.classify import classify_human_value
from nychotels.domain.audit import ReviewAction, ReviewEvent
from nychotels.domain.fields import FIELDS, FieldSpec
from nychotels.store.audit_repo import AuditRepo

_ACTION = {
    "approved": ReviewAction.APPROVE,
    "corrected": ReviewAction.CORRECT,
    "rejected": ReviewAction.REJECT_HOTEL,
}


class BackfillReport(BaseModel):
    model_config = ConfigDict(frozen=True)

    claim_events: int
    review_events: int


def _spec(attribute: str) -> FieldSpec | None:
    return next((s for s in FIELDS.values() if s.attribute == attribute), None)


def backfill(engine: Engine) -> BackfillReport:
    with engine.begin() as conn:
        repo = AuditRepo(conn)
        claim_events = repo.backfill_claim_events()
        added = 0
        for item in repo.closed_items_without_event():
            status: str = item.status
            attribute: str | None = item.attribute
            action = _ACTION[status]
            if status == "approved" and attribute is None:
                action = ReviewAction.RETRY_TASK  # a task item: approved means retried
            human_id, human_value, auto = None, None, None
            spec = _spec(attribute) if attribute else None
            reviewer: str | None = item.resolved_by
            hotel_id: uuid.UUID | None = item.hotel_id
            if (
                attribute
                and spec
                and hotel_id
                and item.resolved_at
                and reviewer
                and action in (ReviewAction.APPROVE, ReviewAction.CORRECT)
            ):
                found = repo.human_claim_near(hotel_id, attribute, reviewer, item.resolved_at)
                if found is not None:
                    human_id, human_value = found
                    if action is ReviewAction.CORRECT:
                        agents = [v for _, v in repo.agent_claims(hotel_id, attribute)]
                        auto = classify_human_value(spec, human_value, agents)
            repo.add_review_event(
                ReviewEvent(
                    review_queue_id=item.id,
                    hotel_id=hotel_id,
                    attribute=attribute,
                    action=action,
                    human_claim_id=human_id,
                    human_value=human_value,
                    note=item.resolution_note,
                    auto_class=auto,
                    resolved_at=item.resolved_at,
                    actor=reviewer or "unknown",
                    backfilled=True,
                )
            )
            added += 1
    return BackfillReport(claim_events=claim_events, review_events=added)
