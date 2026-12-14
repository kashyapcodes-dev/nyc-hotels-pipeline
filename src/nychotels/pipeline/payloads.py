"""Typed `tasks.payload` (architecture §5): what the queue writes and the runners read.

Each role's payload is one model; the role (not a tag in the JSON) says which. Writers build the
model with only the keys that role carries and `to_json()` dumps just those (`exclude_unset`,
so a deliberate null such as `official_url: None` stays and an absent key stays absent). Readers
`model_validate` the stored dict: every field has a default, so older rows parse.
"""

from __future__ import annotations

import uuid

from pydantic import Field, JsonValue, StrictBool

from nychotels.domain.base import FrozenModel
from nychotels.domain.models import Guidance


class RefreshPayload(FrozenModel):
    """`tasks.payload['refresh']` (spec 13): the fields a refresh task works on, and for a
    verifier recheck the accepted claims to re-check. Its presence marks a refresh task."""

    attributes: list[str]
    claim_ids: list[uuid.UUID] = Field(default_factory=list[uuid.UUID])


class TaskPayload(FrozenModel):
    """Keys any task may carry (verifier tasks carry only these): reviewer hints, a refresh
    marker, a verifier recheck. Unset keys are never written."""

    guidance: list[Guidance] = Field(default_factory=list[Guidance])
    refresh: RefreshPayload | None = None
    recheck: StrictBool = False

    def to_json(self) -> dict[str, JsonValue]:
        return self.model_dump(mode="json", exclude_unset=True)


class ExplorerPayload(TaskPayload):
    """Explorer task: the hotel's name and seed address."""

    name: str | None = None
    seed_address: str | None = None


class DetailsPayload(TaskPayload):
    """Details and room tasks: the name, the accepted (else seed) address, the official URL."""

    name: str | None = None
    address: str | None = None
    official_url: str | None = None
