"""Retro value models beyond the agent's own: validated findings and stored rows."""

from __future__ import annotations

import datetime as dt
import uuid
from enum import StrEnum
from typing import Literal

from nychotels.agents.retro.schemas import Category, EvalCaseSkeleton
from nychotels.domain.base import FrozenModel


class Status(StrEnum):
    OPEN = "open"
    ACCEPTED = "accepted"
    DISMISSED = "dismissed"


type RejectReason = Literal["unknown_signal_id", "no_signal", "bad_skeleton"]


class Finding(FrozenModel):
    """A finding that passed validation, ready to store. `trace_ids` are code-derived."""

    category: Category
    title: str
    recommendation: str
    signal_ids: list[str]
    trace_ids: list[str]
    eval_case_skeleton: EvalCaseSkeleton | None = None


class StoredFinding(FrozenModel):
    id: uuid.UUID
    batch: str
    category: Category
    title: str
    recommendation: str
    signal_ids: list[str]
    trace_ids: list[str]
    eval_case_skeleton: EvalCaseSkeleton | None
    status: Status
    decided_at: dt.datetime | None
    note: str | None
    applied_commit: str | None
    created_at: dt.datetime
