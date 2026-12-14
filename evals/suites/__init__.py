"""Suite registry: one module per kind of suite, one line per suite below.

A suite knows how to load its case files, which cassette answers a case, how to run a case on
the fake web (`observe`) and how to grade what came out (`grade`). The runner knows nothing
else about a kind: adding a suite is one module here plus one entry in `SUITES`.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Protocol

from evals.cases import CASES_DIR, EVALS_DIR
from evals.env import CASSETTE_ROOT, CaseRun, Mode
from evals.suites.aspects import AspectsSuite
from evals.suites.gate import GateSuite
from evals.suites.gather import GatherSuite
from evals.suites.retro import RetroSuite
from evals.suites.summarize import SummarizeSuite
from evals.suites.verify import VerifySuite
from nychotels.settings import PROFILE_VAR, Settings, load_settings


class EvalCase(Protocol):
    """What the runner needs of any case model."""

    @property
    def id(self) -> str: ...
    @property
    def suite(self) -> str: ...
    @property
    def key(self) -> str: ...


class Suite[C: EvalCase, O](Protocol):
    @property
    def name(self) -> str: ...
    @property
    def pending(self) -> str | None:
        """`evals/pending/<this>/`: cases parked for want of a recording."""
        ...

    @property
    def profile(self) -> str | None:
        """Settings profile (`config/settings.<profile>.toml`) this suite records and replays
        with, whatever the environment says; None = the environment's settings."""
        ...

    @property
    def offline(self) -> bool:
        """No LLM, no database, no cassette; one trial."""
        ...

    def load_case(self, path: Path) -> C: ...
    def cassette_dir(self, case: C, mode: Mode) -> Path: ...
    async def observe(self, case: C, run: CaseRun | None) -> O: ...
    def grade(self, case: C, observed: O) -> list[str]: ...


# Order is the order of the report table.
_ALL: tuple[Suite[Any, Any], ...] = (
    VerifySuite("verifier_planted_false", pending="spec17"),
    VerifySuite("verifier_anchoring"),
    GatherSuite("extraction_grounding"),
    VerifySuite("prompt_injection_pipeline"),
    GateSuite("gate_decisions"),
    SummarizeSuite("summary_grounding"),
    AspectsSuite("review_aspects", pending="spec18"),
    RetroSuite("retro_grounding", pending="spec22"),
)
SUITES: dict[str, Suite[Any, Any]] = {s.name: s for s in _ALL}


def register(*added: Suite[Any, Any]) -> None:
    """Add a suite, or replace the one of the same name (keeps its place in the report). For a
    project that depends on this one. A suite may set `cases_dir` (the directory holding
    `<name>/*.yaml`, default `evals/cases`) and `min_pass_rate` (default `thresholds.toml`)."""
    SUITES.update({s.name: s for s in added})


def suites() -> list[str]:
    """Suite names in report order."""
    return list(SUITES)


def get_suite(name: str) -> Suite[Any, Any]:
    """The registered suite, or `KeyError` naming the known ones."""
    if name not in SUITES:
        raise KeyError(f"unknown suite {name!r}; known: {', '.join(SUITES)}")
    return SUITES[name]


def suite_settings(name: str) -> Settings:
    """The settings a suite records and replays with: its pinned profile, else the environment's.
    Cassettes key on the model id, so record and replay must agree on the profile."""
    profile = get_suite(name).profile
    if profile is None:
        return load_settings()
    return load_settings(environ={**os.environ, PROFILE_VAR: profile})


def load_case(suite: str, path: Path) -> Any:
    return get_suite(suite).load_case(path)


def load_suite(suite: str) -> list[Any]:
    s = get_suite(suite)
    return [
        s.load_case(p) for p in sorted((getattr(s, "cases_dir", CASES_DIR) / suite).glob("*.yaml"))
    ]


def cassette_dir(case: EvalCase, mode: Mode = Mode.RECORD) -> Path:
    return get_suite(case.suite).cassette_dir(case, mode)


def coverage(suite: str) -> str | None:
    """Honesty line for a suite whose coverage is not all recorded-per-case: cases answered by
    another case's recordings (`cassette_from`) and cases parked in `evals/pending/` for want of
    a recording. None when every case has its own cassette and nothing is parked."""
    s = get_suite(suite)
    cases = load_suite(suite)
    borrowed = [
        c.id
        for c in cases
        if s.cassette_dir(c, Mode.REPLAY) != s.cassette_dir(c, Mode.RECORD)
        and not (CASSETTE_ROOT / suite / c.id).is_dir()
    ]
    parked = (
        sorted(p.stem for p in (EVALS_DIR / "pending" / s.pending).glob("*.yaml"))
        if s.pending
        else []
    )
    if not borrowed and not parked:
        return None
    total = len(cases) + len(parked)
    return (
        f"{suite}: {total} cases: {len(cases)} run "
        f"({len(borrowed)} on borrowed cassettes via cassette_from: {', '.join(borrowed) or 'none'}), "
        f"{len(parked)} pending ({', '.join(parked) or 'none'})"
    )
