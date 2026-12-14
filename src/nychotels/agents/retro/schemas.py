"""Retro agent input and output. The input is signal records only (code-computed aggregates:
no page text, claim value, hotel name or note); the output is unvalidated findings."""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import Field

from nychotels.domain.base import FrozenModel


class Category(StrEnum):
    PROMPT = "prompt"
    SOURCE_TIER = "source_tier"
    COMPARATOR = "comparator"
    THRESHOLD = "threshold"
    EVAL_CASE = "eval_case"
    OTHER = "other"


type SignalKind = Literal[
    "kpi",
    "domain_override",
    "field_class",
    "field_reason",
    "escalations",
    "cost_outlier",
    "eval",
]


class Signal(FrozenModel):
    """One code-computed aggregate. `id` is derived from kind + subject + batch (stable)."""

    id: str
    kind: SignalKind
    subject: str  # a domain, attribute, role or suite name; never a hotel
    metric: str
    value: float | None
    detail: str
    trace_ids: list[str] = Field(default_factory=list[str])  # up to 5 sample agent-run traces


class EvalCaseSkeleton(FrozenModel):
    """A failure pattern in fictional terms (fictional hotel, `*.example` domains)."""

    suite: str
    name: str
    pattern: str


class RawFinding(FrozenModel):
    """What the model proposes. Nothing here is trusted until `retro/validate.py` accepts it."""

    category: Category
    title: str = Field(max_length=100)
    recommendation: str = Field(max_length=600)
    signal_ids: list[str]
    eval_case_skeleton: EvalCaseSkeleton | None = None


class RetroInput(FrozenModel):
    batch: str
    signals: list[Signal]


class RetroOutput(FrozenModel):
    findings: list[RawFinding]
