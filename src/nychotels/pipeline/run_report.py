"""What a run or refresh accumulates, in one place (shared by `hotels run` and `hotels refresh`).

`RunReport` is the mutable accumulator the orchestrator, the passes and the refresher write to:
rejections counted by reason (and by detail, for reasons that carry a code such as a fee shape),
gate decisions, per-pass reports, failures. `RunState` is the run-scoped bookkeeping the passes
share (run id, scope, which tasks this run queued). `RunSummary` is the immutable result the CLI
prints; its `unknown_brands` and `fee_shapes` are derived from the report's rejection counters.
"""

from __future__ import annotations

import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from opentelemetry.trace import Span
from pydantic import Field

from nychotels.domain.base import FrozenModel
from nychotels.domain.ids import canonical_json
from nychotels.domain.models import AgentRole, Decision
from nychotels.domain.scope import Scope
from nychotels.pipeline import gate
from nychotels.pipeline.airports import HotelReport
from nychotels.pipeline.aspects import AspectsReport
from nychotels.pipeline.roles import TaskOutcome
from nychotels.pipeline.summaries import SummaryReport

UNKNOWN_BRAND = "unknown_brand"  # brand claims rejected: not in config/brands.yaml (spec 13)
UNSUPPORTED_FEE_SHAPE = "unsupported_fee_shape"  # spec 17; the detail is the shape code


class HotelDecision(FrozenModel):
    """What the gate decided, without database ids (so a replay can be compared)."""

    slug: str
    decision: Decision
    confidence: float
    accepted: list[tuple[str, str, str]]  # entity type, attribute, value as JSON
    failing: list[str]


class RunSummary(FrozenModel):
    pipeline_run_id: uuid.UUID
    gathered: int  # hotels whose explorer task succeeded
    verified: int  # hotels whose verifier task succeeded
    roomed: int = 0  # hotels whose room task succeeded (spec 14)
    placed: int = 0  # hotels whose places task succeeded (spec 15)
    places_note: str | None = None  # why the places pass was skipped
    airports: list[HotelReport] = Field(default_factory=list[HotelReport])  # spec 16
    airports_note: str | None = None  # why the airports pass was skipped
    published: int
    needs_review: int
    rejected: int
    escalated: int  # tasks that gave up
    cost_usd: float
    unknown_brands: int = 0  # brand claims rejected: not in config/brands.yaml (spec 13)
    fee_shapes: dict[str, int] = Field(default_factory=dict[str, int])  # spec 17, by shape
    budget_exhausted: bool = False
    stopped_by: str | None = None  # which cap: run, batch or total (spec 23)
    decisions: list[HotelDecision] = Field(default_factory=list[HotelDecision])
    failed: dict[str, str] = Field(default_factory=dict[str, str])  # slug -> error type
    aspects: list[AspectsReport] = Field(default_factory=list[AspectsReport])  # spec 18
    aspects_recomputed: int = 0  # hotels whose aspects the free recompute refreshed
    summaries: list[SummaryReport] = Field(default_factory=list[SummaryReport])
    traces: dict[str, str] = Field(default_factory=dict[str, str])  # slug -> trace id

    @property
    def cost_per_published(self) -> float | None:
        return self.cost_usd / self.published if self.published else None


@dataclass
class RunReport:
    """Everything a run or refresh counts or collects; turned into a summary at the end."""

    rejections: Counter[str] = field(default_factory=Counter[str])  # by reject reason
    rejection_details: defaultdict[str, Counter[str]] = field(
        default_factory=lambda: defaultdict(Counter[str])
    )  # reason -> detail -> count
    succeeded: set[tuple[uuid.UUID, AgentRole]] = field(
        default_factory=set[tuple[uuid.UUID, AgentRole]]
    )
    escalated: int = 0
    decisions: dict[str, HotelDecision] = field(default_factory=dict[str, HotelDecision])
    failed: dict[str, str] = field(default_factory=dict[str, str])
    traces: dict[str, str] = field(default_factory=dict[str, str])
    summaries: list[SummaryReport] = field(default_factory=list[SummaryReport])
    aspects: list[AspectsReport] = field(default_factory=list[AspectsReport])
    aspects_recomputed: int = 0
    places_note: str | None = None
    airports: list[HotelReport] = field(default_factory=list[HotelReport])
    airports_note: str | None = None

    def record_rejections(self, outcome: TaskOutcome) -> None:
        for r in outcome.rejections:
            self.rejections[r.reason] += 1
            self.rejection_details[r.reason][r.detail] += 1

    @property
    def unknown_brands(self) -> int:
        return self.rejections[UNKNOWN_BRAND]

    @property
    def fee_shapes(self) -> dict[str, int]:
        """Fee claims rejected for a shape the model does not hold (spec 17), by shape code."""
        return dict(self.rejection_details.get(UNSUPPORTED_FEE_SHAPE, {}))

    def summary(
        self,
        run_id: uuid.UUID,
        cost_usd: float,
        exhausted: bool,
        stopped: str | None = None,
    ) -> RunSummary:
        decided = [d.decision for d in self.decisions.values()]
        return RunSummary(
            pipeline_run_id=run_id,
            gathered=sum(r is AgentRole.EXPLORER for _, r in self.succeeded),
            verified=sum(r is AgentRole.VERIFIER for _, r in self.succeeded),
            roomed=sum(r is AgentRole.ROOM for _, r in self.succeeded),
            placed=sum(r is AgentRole.PLACES for _, r in self.succeeded),
            places_note=self.places_note,
            airports=self.airports,
            airports_note=self.airports_note,
            published=decided.count(Decision.PUBLISHED),
            needs_review=decided.count(Decision.QUEUED_FOR_REVIEW),
            rejected=decided.count(Decision.REJECTED),
            escalated=self.escalated,
            cost_usd=cost_usd,
            unknown_brands=self.unknown_brands,
            fee_shapes=self.fee_shapes,
            budget_exhausted=exhausted,
            stopped_by=stopped,
            decisions=sorted(self.decisions.values(), key=lambda d: d.slug),
            failed=self.failed,
            aspects=self.aspects,
            aspects_recomputed=self.aspects_recomputed,
            summaries=self.summaries,
            traces=self.traces,
        )


@dataclass
class RunState:
    """Run-scoped bookkeeping the passes share. `enqueued` guards against re-offered work."""

    run_id: uuid.UUID
    scope: Scope
    replay: bool = False  # tags the traces
    free_only: bool = False  # only the free passes: no model call
    report: RunReport = field(default_factory=RunReport)
    enqueued: set[tuple[uuid.UUID, AgentRole]] = field(
        default_factory=set[tuple[uuid.UUID, AgentRole]]
    )
    spans: dict[uuid.UUID, tuple[Span, Span]] = field(
        default_factory=dict[uuid.UUID, tuple[Span, Span]]
    )


def hotel_decision(slug: str, result: gate.GateResult) -> HotelDecision:
    return HotelDecision(
        slug=slug,
        decision=result.decision,
        confidence=result.confidence,
        # neighborhood ids are database-assigned: compare presence, not the number
        accepted=sorted(
            (
                a.entity_type.value,
                a.attribute,
                "" if a.attribute == "neighborhood_id" else canonical_json(a.value),
            )
            for a in result.accepted
        ),
        failing=result.failing,
    )
