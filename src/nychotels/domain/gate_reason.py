"""Typed gate reasons: what `onboarding_decisions.reasons` holds, written by `pipeline/gate.py`
and read back by `obs/explain.py` and the evals.

One model per reason shape, told apart by `outcome`. `to_json()` gives exactly the JSON the gate
has always stored (same keys, same omissions); `StoredReason` reads stored rows back (DecisionRow).
"""

from __future__ import annotations

import uuid
from typing import Annotated, Literal

from pydantic import Field, JsonValue

from nychotels.domain.base import FrozenModel


class RejectReason(FrozenModel):
    """A hard reject (outside the area, duplicate of a published hotel)."""

    rule_id: str
    outcome: Literal["rejected"] = "rejected"
    of: uuid.UUID | None = None  # the published hotel this one duplicates

    def to_json(self) -> dict[str, JsonValue]:
        return self.model_dump(mode="json", exclude_none=True)


class PromotedReason(FrozenModel):
    """The hotel's own domain became an official domain."""

    rule_id: str
    domain: str
    outcome: Literal["promoted"] = "promoted"

    def to_json(self) -> dict[str, JsonValue]:
        return self.model_dump(mode="json")


class UnacceptedReason(FrozenModel):
    """An optional field dropped after a failed refresh (spec 13)."""

    entity_type: str
    attribute: str
    rule_id: str
    claim_id: uuid.UUID
    outcome: Literal["unaccepted"] = "unaccepted"

    def to_json(self) -> dict[str, JsonValue]:
        return self.model_dump(mode="json")


class FieldReason(FrozenModel):
    """What decided one field: the winning (or best) claim's scoring rule and thresholds."""

    entity_type: str
    attribute: str
    rule_id: str
    confidence: float | None
    threshold: float
    independent_sources: int
    min_sources: int
    claim_id: uuid.UUID | None
    outcome: Literal["accepted", "failed", "optional_not_accepted"]

    def to_json(self) -> dict[str, JsonValue]:
        return self.model_dump(mode="json")  # nulls (no claim) are stored


GateReason = RejectReason | PromotedReason | UnacceptedReason | FieldReason
# for fields that read stored JSON: pydantic picks the model by `outcome`
StoredReason = Annotated[GateReason, Field(discriminator="outcome")]
