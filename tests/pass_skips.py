"""Test helper: leave some registry passes out of `hotels run` and `hotels refresh`."""

from __future__ import annotations

import pytest

from nychotels.pipeline import orchestrator as orch_mod
from nychotels.pipeline import refresh as refresh_mod
from nychotels.pipeline.passes import PASSES


def skip_passes(monkeypatch: pytest.MonkeyPatch, *names: str) -> None:
    kept = tuple(p for p in PASSES if p.name not in names)
    monkeypatch.setattr(orch_mod, "PASSES", kept)
    monkeypatch.setattr(refresh_mod, "PASSES", kept)
