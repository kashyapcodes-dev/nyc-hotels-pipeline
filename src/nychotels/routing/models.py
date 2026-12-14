"""Engine-neutral results and the two engine protocols the pipeline step depends on."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol

from pydantic import Field

from nychotels.domain.base import FrozenModel


class TransitResult(FrozenModel):
    minutes: int = Field(gt=0)
    transfers: int = Field(ge=0)
    route_summary: str


class CarResult(FrozenModel):
    minutes: int = Field(gt=0)


class RoutingError(RuntimeError):
    """An engine failed in a way other than "no route"."""


class EngineDown(RoutingError):
    """An engine did not answer its health check."""


class TransitEngine(Protocol):
    def ping(self) -> None: ...

    def plan(
        self, origin: tuple[float, float], dest: tuple[float, float], depart: datetime
    ) -> TransitResult | None:
        """Fastest transit itinerary, or None when there is no (non walk-only) route."""
        ...


class CarEngine(Protocol):
    def ping(self) -> None: ...

    def route(self, origin: tuple[float, float], dest: tuple[float, float]) -> CarResult | None:
        """Free-flow car time, or None when there is no route."""
        ...
