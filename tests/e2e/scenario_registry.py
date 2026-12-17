"""End-to-end scenario registry and live spend ledger (spec 11).

A scenario is a pytest test in `tests/e2e/scenarios/<spec>_<name>.py` decorated with
`@scenario(name, mode=..., est_cost_usd=...)`. `replay` scenarios are ordinary tests (they run
in `make check`); `live` ones get the `live` marker, deselected unless `make e2e-live`.

Live scenarios with paid steps replay their last recording by default ($0, offline;
`tests/e2e/recording.py`). `make e2e-record` (NYCHOTELS_E2E_RECORD=1) runs them live and
re-records. The ledger (`var/e2e/spend.json`, reset when a live invocation starts) caps a
recording invocation: a scenario whose estimate plus spend so far exceeds the cap is refused before it
starts. Actual cost is what the scenario's agent runs recorded (`agent_runs.cost_usd`).
Later specs only add scenario files.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Literal

import pytest
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Connection, create_engine, make_url, text

REPO_ROOT = Path(__file__).resolve().parents[2]
E2E_DIR = REPO_ROOT / "var" / "e2e"
SPEND_FILE = E2E_DIR / "spend.json"
REPORT_FILE = E2E_DIR / "report.md"
CAP_ENV = "NYCHOTELS_E2E_CAP_USD"
RECORD_ENV = (
    "NYCHOTELS_E2E_RECORD"  # "1": paid steps run live and re-record (tests/e2e/recording.py)
)
DEFAULT_CAP_USD = 25.0
ATTR = "e2e_scenario"

type Mode = Literal["replay", "live"]


class Scenario(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    mode: Mode
    est_cost_usd: float = Field(ge=0)


REGISTRY: dict[str, Scenario] = {}


def scenario[F: Callable[..., object]](
    name: str, mode: Mode = "replay", est_cost_usd: float = 0
) -> Callable[[F], F]:
    """Register a scenario; `live` adds the `live` marker."""
    meta = Scenario(name=name, mode=mode, est_cost_usd=est_cost_usd)

    def deco(fn: F) -> F:
        if REGISTRY.get(name, meta) != meta:
            raise ValueError(f"duplicate e2e scenario name {name!r}")
        REGISTRY[name] = meta
        setattr(fn, ATTR, meta)
        return pytest.mark.live(fn) if mode == "live" else fn

    return deco


def recording() -> bool:
    """Live scenarios replay their recordings ($0) unless this invocation re-records."""
    return os.environ.get(RECORD_ENV) == "1"


def cap_usd() -> float:
    raw = os.environ.get(CAP_ENV)
    return float(raw) if raw else DEFAULT_CAP_USD


class Refused(Exception):
    """The scenario's estimate would take spend past the cap; it was not started."""


class Ledger:
    """Live spend for one invocation, persisted to `path` after every change."""

    def __init__(self, path: Path = SPEND_FILE, cap: float | None = None) -> None:
        self.path = path
        self.cap = cap_usd() if cap is None else cap

    def _read(self) -> dict[str, float]:
        if not self.path.is_file():
            return {}
        return dict(json.loads(self.path.read_text(encoding="utf-8"))["scenarios"])

    def _write(self, scenarios: dict[str, float]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        body = {"cap_usd": self.cap, "spent_usd": sum(scenarios.values()), "scenarios": scenarios}
        self.path.write_text(json.dumps(body, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    def reset(self) -> None:
        self._write({})

    def spent(self) -> float:
        return sum(self._read().values())

    def admit(self, s: Scenario) -> None:
        """Raise `Refused` when estimate + spend so far exceeds the cap."""
        spent = self.spent()
        if spent + s.est_cost_usd > self.cap:
            raise Refused(
                f"e2e scenario {s.name!r} refused: estimate ${s.est_cost_usd:.2f} + spent "
                f"${spent:.2f} exceeds cap ${self.cap:.2f} ({CAP_ENV})"
            )

    def add(self, name: str, usd: float) -> None:
        scenarios = self._read()
        scenarios[name] = scenarios.get(name, 0.0) + usd
        self._write(scenarios)


def runs_cost(conn: Connection, run_ids: Sequence[uuid.UUID]) -> float:
    """Cost the harness recorded for these agent runs."""
    if not run_ids:
        return 0.0
    total = conn.execute(
        text("SELECT coalesce(sum(cost_usd), 0) FROM pipeline.agent_runs WHERE id = ANY(:ids)"),
        {"ids": list(run_ids)},
    ).scalar_one()
    return float(total)


class E2ERun:
    """Per-scenario handle (fixture `e2e`): counts for the report and actual cost."""

    def __init__(self, meta: Scenario, ledger: Ledger | None) -> None:
        self.meta = meta
        self.ledger = ledger
        self.counts: dict[str, int] = {}
        self.sections: list[str] = []  # extra Markdown blocks for the report (counts only)
        self.cost_usd = 0.0

    def charge_runs(self, conn: Connection, run_ids: Sequence[uuid.UUID]) -> None:
        if not recording():  # a replay's runs carry the recorded cost, but nothing was spent
            return
        usd = runs_cost(conn, run_ids)
        self.cost_usd += usd
        if self.ledger is not None:
            self.ledger.add(self.meta.name, usd)


class Result(BaseModel):
    name: str
    mode: Mode
    outcome: str  # passed | failed | skipped | refused
    counts: dict[str, int]
    cost_usd: float
    sections: list[str] = []


def render_report(results: Sequence[Result], ledger: Ledger) -> str:
    """Counts and cost only: never page text."""
    lines = [
        "# E2E report",
        "",
        f"Spend ${ledger.spent():.4f} of cap ${ledger.cap:.2f}.",
        "",
        "| scenario | mode | result | counts | cost |",
        "|---|---|---|---|---|",
    ]
    for r in results:
        counts = ", ".join(f"{k}={v}" for k, v in r.counts.items()) or "-"
        lines.append(f"| {r.name} | {r.mode} | {r.outcome} | {counts} | ${r.cost_usd:.4f} |")
    for r in results:
        for block in r.sections:
            lines += ["", block.rstrip("\n")]
    return "\n".join(lines) + "\n"


N_HOTELS = 3  # paid live scenarios work at most this many hotels


def published_seed_slugs(conn: Connection) -> list[str]:
    """Published hotels of the `seed20` batch, in slug order: the only hotels paid scenarios
    13 and 14 may work (bulk-imported ones are not part of their recordings)."""
    query = (
        "SELECT slug FROM core.hotels WHERE status = 'published' AND seed_batch = 'seed20'"
        " ORDER BY slug"
    )
    return list(conn.execute(text(query)).scalars())


def web_url(owner_url: str, probe: str = "SELECT 1") -> str:
    """Site-build login for a copy (local only): its owner login switched to role app_web, so
    the build still reads published views only. Fails clearly if it does not connect."""
    url = (
        make_url(owner_url)
        .update_query_dict({"options": "-c role=app_web"})
        .render_as_string(hide_password=False)
    )
    eng = create_engine(url)
    try:
        with eng.connect() as c:
            c.execute(text(probe))
    except Exception as e:
        pytest.fail(f"no usable app_web connection: {type(e).__name__}", pytrace=False)
    finally:
        eng.dispose()
    return url
