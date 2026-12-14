"""E2E spend ledger (spec 11): refuses a scenario that would exceed the cap; writes spend.json."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from e2e.scenario_registry import CAP_ENV, Ledger, Refused, Result, Scenario, cap_usd, render_report


def _live(name: str, est: float) -> Scenario:
    return Scenario(name=name, mode="live", est_cost_usd=est)


def test_refuses_a_scenario_over_the_cap(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path / "spend.json", cap=5.0)
    ledger.reset()
    ledger.admit(_live("a", 3.0))
    ledger.add("a", 3.5)
    ledger.admit(_live("b", 1.5))  # 3.5 + 1.5 == cap: allowed
    with pytest.raises(Refused, match="refused"):
        ledger.admit(_live("c", 1.6))
    body = json.loads((tmp_path / "spend.json").read_text())
    assert body == {"cap_usd": 5.0, "spent_usd": 3.5, "scenarios": {"a": 3.5}}


def test_reset_clears_spend(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path / "spend.json", cap=1.0)
    ledger.add("a", 0.9)
    ledger.reset()
    assert ledger.spent() == 0
    ledger.admit(_live("b", 1.0))


def test_cap_defaults_to_25_and_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(CAP_ENV, raising=False)
    assert cap_usd() == 25.0
    monkeypatch.setenv(CAP_ENV, "2.5")
    assert cap_usd() == 2.5


def test_report_has_counts_and_cost(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path / "spend.json", cap=25.0)
    ledger.reset()
    text = render_report(
        [Result(name="x", mode="live", outcome="passed", counts={"kept": 3}, cost_usd=0.0)],
        ledger,
    )
    assert "| x | live | passed | kept=3 | $0.0000 |" in text
