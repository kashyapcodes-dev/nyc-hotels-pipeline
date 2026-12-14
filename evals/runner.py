"""Eval runner: cases in, graded results out (spec 08).

Cases run the real pipeline code (verifier/explorer runner, `record_check`, `gate.evaluate`)
against a throwaway Postgres database, with the fake web (`evals/fixtures/web.py`) in place of
the internet. Only the LLM differs between modes:

- replay (default): the committed cassette `tests/cassettes/evals/<suite>/<case>/`; free, no key.
- live: the real API, `--trials` times (default 3); costs money, counts against the $5 cap.
- record: live once, and the cassette is replaced (only when the case ran to the end).

A suite passes when its pass rate meets `thresholds.toml`. At threshold 1.0 a case counts only
if it passed every trial (pass^k); below that the rate is the mean over cases and trials.
Each case runs inside an `eval.case` span.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
import tomllib
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from pydantic import ConfigDict

from evals.cases import THRESHOLDS
from evals.env import CASSETTE_ROOT, CaseRun, CaseSetupError, Mode
from evals.spend import BudgetedLLM, BudgetExceededError, Ledger
from evals.suites import (
    EvalCase,
    cassette_dir,
    coverage,
    get_suite,
    load_suite,
    suite_settings,
    suites,
)
from nychotels.domain.base import FrozenModel
from nychotels.domain.roles import DbRole
from nychotels.harness.cassette import Cassette, CassetteMiss, CassetteMode
from nychotels.harness.llm import LLMClient
from nychotels.harness.tracing import set_attrs, span
from nychotels.paths import PROJECT_ROOT
from nychotels.settings import Settings
from nychotels.store.db import ephemeral_database

__all__ = ["CASSETTE_ROOT", "CaseSetupError", "cassette_dir", "coverage"]  # re-exported

RESULTS_DIR = PROJECT_ROOT / "evals" / "results"
DEFAULT_LIVE_TRIALS = 3


class CaseResult(FrozenModel):
    key: str
    trial: int
    passed: bool
    problems: list[str]
    cost_usd: float = 0.0
    latency_ms: int = 0


class CaseSummary(FrozenModel):
    key: str
    trials: int
    passed_trials: int
    problems: list[str]  # of the first failing trial
    cost_usd: float
    latency_ms: int

    @property
    def passed(self) -> bool:
        return self.passed_trials == self.trials


class SuiteSummary(FrozenModel):
    suite: str
    trials: int
    threshold: float
    pass_rate: float
    ok: bool
    cases: list[CaseSummary]

    @property
    def cost_usd(self) -> float:
        return sum(c.cost_usd for c in self.cases)


class Report(FrozenModel):
    mode: Mode
    trials: int
    suites: list[SuiteSummary]
    aborted: str | None = None  # why the run stopped early (e.g. the spend cap)

    @property
    def ok(self) -> bool:
        return self.aborted is None and all(s.ok for s in self.suites)

    @property
    def cost_usd(self) -> float:
        return sum(s.cost_usd for s in self.suites)


class EvalOptions(FrozenModel):
    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    suites: tuple[str, ...] | None = None
    mode: Mode = Mode.REPLAY
    trials: int | None = None  # replay and record: 1; live: 3
    settings: Settings | None = None
    label: str = "eval"  # ledger label for live spend
    ledger: Ledger = Ledger()

    @property
    def n_trials(self) -> int:
        if self.trials is not None:
            return self.trials
        return DEFAULT_LIVE_TRIALS if self.mode is Mode.LIVE else 1


def thresholds() -> dict[str, float]:
    raw = tomllib.loads(THRESHOLDS.read_text())["suites"]
    return {name: float(v["min_pass_rate"]) for name, v in raw.items()}


# --------------------------------------------------------------------------- #
# One case
# --------------------------------------------------------------------------- #
def _llm_for(
    case: EvalCase, opts: EvalOptions, settings: Settings, stage: Path | None
) -> BudgetedLLM:
    live = opts.mode is not Mode.REPLAY
    cassette: Cassette | None = None
    if opts.mode is Mode.REPLAY:
        cassette = Cassette(CassetteMode.REPLAY, cassette_dir(case, Mode.REPLAY))
    elif opts.mode is Mode.RECORD:
        if stage is None:
            raise ValueError("record mode needs a staging directory")
        cassette = Cassette(CassetteMode.RECORD, stage)
    return BudgetedLLM(
        inner=LLMClient(settings, cassette=cassette),
        ledger=opts.ledger,
        label=opts.label,
        live=live,
    )


async def run_case(case: EvalCase, opts: EvalOptions, trial: int = 1) -> CaseResult:
    """Run one case once. Never raises for a failing case; only the spend cap escapes."""
    with span("eval.case", suite=case.suite, case=case.id, trial=trial, mode=opts.mode.value) as s:
        result = await _run_case(case, opts, trial)
        set_attrs(s, passed=result.passed, cost_usd=result.cost_usd)
        return result


async def _run_case(case: EvalCase, opts: EvalOptions, trial: int) -> CaseResult:
    suite = get_suite(case.suite)
    if suite.offline or getattr(case, "offline", False):  # a case may be code-only too
        problems = suite.grade(case, await suite.observe(case, None))
        return CaseResult(key=case.key, trial=trial, passed=not problems, problems=problems)

    settings = opts.settings or suite_settings(case.suite)
    if opts.mode is Mode.REPLAY and not cassette_dir(case, Mode.REPLAY).is_dir():
        problems = [f"no cassette at {cassette_dir(case)}: record it with --record"]
        return CaseResult(key=case.key, trial=trial, passed=False, problems=problems)

    with tempfile.TemporaryDirectory() as tmp:
        stage = Path(tmp) / "cassette"
        bodies = Path(tmp) / "bodies"
        llm = _llm_for(case, opts, settings, stage)
        problems: list[str]
        recordable = True
        try:
            with ephemeral_database(
                settings.runtime.db_url(DbRole.OWNER), f"_eval_{os.getpid()}"
            ) as engine:
                observed = await suite.observe(case, CaseRun(settings, llm, engine, bodies))
                problems = suite.grade(case, observed)
        except BudgetExceededError:
            raise
        except CassetteMiss as e:
            problems = [f"cassette miss for agent {e.agent!r}: record it again with --record"]
            recordable = False
        except Exception as e:  # a broken case or pipeline crash fails this case only
            problems = [f"crashed: {type(e).__name__}: {e}"]
            recordable = False
        finally:
            await llm.inner.close()
        if opts.mode is Mode.RECORD and recordable and stage.is_dir():
            target = cassette_dir(case)
            shutil.rmtree(target, ignore_errors=True)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(stage, target)
    return CaseResult(
        key=case.key,
        trial=trial,
        passed=not problems,
        problems=problems,
        cost_usd=round(llm.cost_usd, 6),
        latency_ms=llm.latency_ms,
    )


# --------------------------------------------------------------------------- #
# Suites
# --------------------------------------------------------------------------- #
def summarize(suite: str, results: Sequence[CaseResult], trials: int, floor: float) -> SuiteSummary:
    by_case: dict[str, list[CaseResult]] = {}
    for r in results:
        by_case.setdefault(r.key, []).append(r)
    cases = [
        CaseSummary(
            key=key,
            trials=len(rs),
            passed_trials=sum(r.passed for r in rs),
            problems=next((r.problems for r in rs if not r.passed), []),
            cost_usd=round(sum(r.cost_usd for r in rs), 6),
            latency_ms=sum(r.latency_ms for r in rs),
        )
        for key, rs in by_case.items()
    ]
    if floor >= 1.0:  # pass^k: a case counts only if every trial passed
        rate = sum(c.passed for c in cases) / len(cases) if cases else 0.0
    else:
        total = sum(c.trials for c in cases)
        rate = sum(c.passed_trials for c in cases) / total if total else 0.0
    return SuiteSummary(
        suite=suite, trials=trials, threshold=floor, pass_rate=rate, ok=rate >= floor, cases=cases
    )


async def run_suites(opts: EvalOptions) -> Report:
    names = list(opts.suites) if opts.suites else suites()
    declared = thresholds()
    floors = {
        name: getattr(get_suite(name), "min_pass_rate", None) or declared[name] for name in names
    }
    n = opts.n_trials
    done: list[SuiteSummary] = []
    for name in names:
        results: list[CaseResult] = []
        try:
            for case in load_suite(name):
                trials = 1 if get_suite(name).offline or getattr(case, "offline", False) else n
                for trial in range(1, trials + 1):
                    results.append(await run_case(case, opts, trial))
        except BudgetExceededError as e:
            if results:
                done.append(summarize(name, results, n, floors[name]))
            return Report(mode=opts.mode, trials=n, suites=done, aborted=str(e))
        done.append(summarize(name, results, n, floors[name]))
    return Report(mode=opts.mode, trials=n, suites=done)


def run(opts: EvalOptions) -> Report:
    return asyncio.run(run_suites(opts))


# --------------------------------------------------------------------------- #
# Reports
# --------------------------------------------------------------------------- #
def render(report: Report) -> str:
    live = report.mode is not Mode.REPLAY
    out = [f"# Eval report ({report.mode.value}, {report.trials} trial(s))", ""]
    head = "| suite | pass rate | threshold | result |"
    out += [head + (" cost |" if live else ""), "|---|---|---|---|" + ("---|" if live else "")]
    for s in report.suites:
        row = f"| {s.suite} | {s.pass_rate:.0%} | {s.threshold:.0%} | {'ok' if s.ok else 'FAIL'} |"
        out.append(row + (f" ${s.cost_usd:.4f} |" if live else ""))
    for s in report.suites:
        failed = [c for c in s.cases if not c.passed]
        if not failed:
            continue
        out += ["", f"## {s.suite}: failing cases"]
        for c in failed:
            out.append(f"- {c.key} ({c.passed_trials}/{c.trials} trials)")
            out += [f"  - {p}" for p in c.problems]
    notes = [n for n in (coverage(s.suite) for s in report.suites) if n]
    if notes:
        out += ["", "Coverage not fully recorded:", *[f"- {n}" for n in notes]]
    if report.aborted:
        out += ["", f"ABORTED: {report.aborted}"]
    if live:
        out += ["", f"Total live cost: ${report.cost_usd:.4f}"]
    return "\n".join(out)


def write_summary(report: Report) -> Path:
    """Replay -> `results/latest.json` (deterministic: no dates, costs or timings, so a
    re-run changes nothing unless a result changed). Live and record -> one file per suite,
    `results/live/<suite>.json`, with cost, latency and date; a run replaces only the suites
    it ran, so another spec's live baseline is never overwritten. Returns the file written
    (live: the directory)."""
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    replay = report.mode is Mode.REPLAY

    def suite_json(s: SuiteSummary) -> dict[str, object]:
        return {
            "suite": s.suite,
            "pass_rate": round(s.pass_rate, 4),
            "threshold": s.threshold,
            "ok": s.ok,
            "cases": [
                {
                    "case": c.key,
                    "passed": c.passed,
                    "trials": c.trials,
                    "passed_trials": c.passed_trials,
                    **({} if replay else {"cost_usd": c.cost_usd, "latency_ms": c.latency_ms}),
                }
                for c in s.cases
            ],
        }

    if replay:
        path = RESULTS_DIR / "latest.json"
        data: dict[str, object] = {"mode": report.mode.value, "trials": report.trials}
        data["aborted"] = report.aborted
        data["suites"] = [suite_json(s) for s in report.suites]
        path.write_text(json.dumps(data, indent=2) + "\n")
        return path
    live_dir = RESULTS_DIR / "live"
    live_dir.mkdir(exist_ok=True)
    for s in report.suites:
        data = {
            "mode": report.mode.value,
            "trials": report.trials,
            "date": datetime.now(UTC).strftime("%Y-%m-%d"),
            "cost_usd": round(s.cost_usd, 4),
            "aborted": report.aborted,
            **suite_json(s),
        }
        (live_dir / f"{s.suite}.json").write_text(json.dumps(data, indent=2) + "\n")
    return live_dir
