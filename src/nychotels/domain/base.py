"""Shared pydantic base classes: one definition of "frozen" for every value model.

`FrozenModel` is immutable. `StrictFrozenModel` also rejects unknown fields (config files,
domain value models). Subclass names, not these bases, feed schemas and cassette keys.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class FrozenModel(BaseModel):
    model_config = ConfigDict(frozen=True)


class StrictFrozenModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
