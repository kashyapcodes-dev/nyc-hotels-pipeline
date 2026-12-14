"""Review value types (spec 07): the error, what an action did, and one item as a reviewer
sees it. Pure data; no database access."""

from __future__ import annotations

from pydantic import Field

from nychotels.domain.base import FrozenModel
from nychotels.domain.models import AgentRole, Decision, EntityType
from nychotels.store.review_repo import HintRow, ReviewClaim, ReviewItemRow


class ReviewError(ValueError):
    """The action was refused; nothing was written."""


class Regated(FrozenModel):
    """Another hotel the gate re-ran for because a domain was promoted."""

    slug: str
    decision: Decision


class Resolution(FrozenModel):
    """What an action did, for the UI to show."""

    message: str
    decision: Decision | None = None
    failing: list[str] = Field(default_factory=list[str])
    regated: list[Regated] = Field(default_factory=list[Regated])
    requeued: AgentRole | None = None
    refused_links: list[str] = Field(default_factory=list[str])


class ItemView(FrozenModel):
    """One review item with what a reviewer needs to decide."""

    item: ReviewItemRow
    entity_type: EntityType | None
    claims: list[ReviewClaim]
    hints: list[HintRow]
    correctable: bool  # an explorer field: a typed value may be entered
    summary: str  # one line: why a person is needed and what to check
