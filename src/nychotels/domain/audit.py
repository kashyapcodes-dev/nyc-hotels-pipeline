"""Audit vocabulary shared by the review code, the audit repo and the report (spec 12).

The enums mirror the CHECK constraints in db/migrations/005_audit_trail.sql.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, JsonValue


class ReasonTag(StrEnum):
    """Why a person had to act. Required on approve, correct, add_hint and reject_hotel."""

    AGENT_WRONG_VALUE = "agent_wrong_value"
    AGENT_RIGHT_INSUFFICIENT_SOURCES = "agent_right_insufficient_sources"
    STALE_SOURCE = "stale_source"
    NAME_VARIANT = "name_variant"
    SOURCE_CONFLICT = "source_conflict"
    NOT_FOUND_ONLINE = "not_found_online"
    OTHER = "other"


class AutoClass(StrEnum):
    """How the agents fell short on a field a human corrected (set by code, not the reviewer)."""

    AGENT_HAD_IT = "agent_had_it"  # a matching agent claim existed but was not accepted
    AGENT_WRONG = "agent_wrong"  # agent claims existed, none matching
    AGENT_MISSING = "agent_missing"  # no agent claim at all


class ReviewAction(StrEnum):
    APPROVE = "approve"
    CORRECT = "correct"
    ADD_HINT = "add_hint"
    REJECT_HOTEL = "reject_hotel"
    RETRY_TASK = "retry_task"
    DEACTIVATE_HINT = "deactivate_hint"


class ReviewEvent(BaseModel):
    """One human action, written in the transaction that resolves it."""

    model_config = ConfigDict(frozen=True)

    review_queue_id: uuid.UUID
    hotel_id: uuid.UUID | None
    attribute: str | None = None
    action: ReviewAction
    chosen_claim_id: uuid.UUID | None = None
    human_claim_id: uuid.UUID | None = None
    human_value: JsonValue = None
    rejected_claim_ids: list[uuid.UUID] = Field(default_factory=list[uuid.UUID])
    reason_tag: ReasonTag | None = None
    note: str | None = None
    auto_class: AutoClass | None = None
    closed_item_ids: list[uuid.UUID] = Field(default_factory=list[uuid.UUID])
    actor: str
    resolved_at: datetime | None = None  # None: now
    first_viewed_at: datetime | None = None
    backfilled: bool = False
