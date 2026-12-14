"""`hotels eval compare --role R --models a,b`: the same live suite once per model.

Swaps the model of one role (the others keep their configured model) and runs that role's
suites live (default `verifier_planted_false`; role `chat`: `chat_retrieval` and
`chat_guardrails`, counted in the spec 20 ledger), one trial per model by default. Prints pass rate, cost and
latency per model, and saves them. It decides nothing: the owner picks defaults.
"""

from __future__ import annotations

import json
from collections.abc import Sequence

from pydantic import BaseModel, ConfigDict

from evals import runner
from evals.runner import EvalOptions, Mode, Report
from evals.spend import Ledger, policy_for
from nychotels.settings import ModelRole, Settings, load_settings

DEFAULT_SUITES = ("verifier_planted_false",)
ROLE_SUITES = {ModelRole.CHAT: ("chat_retrieval", "chat_guardrails")}


class ModelResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    model: str
    suite: str
    pass_rate: float
    passed: int
    cases: int
    cost_usd: float
    mean_latency_s: float  # LLM time per case
    failing: list[str]


class Comparison(BaseModel):
    model_config = ConfigDict(frozen=True)

    role: str
    suites: tuple[str, ...]
    trials: int
    results: list[ModelResult]
    aborted: str | None = None


def with_model(settings: Settings, role: ModelRole, model: str) -> Settings:
    """`settings` with one role on another model. A model other than the configured one gets
    no server-side refusal fallback (like the `haiku` profile); `[pricing]` must list it."""
    current = settings.models[role]
    swapped = current.model_copy(
        update={
            "model": model,
            "server_fallback": current.server_fallback and model == current.model,
        }
    )
    candidate = settings.model_copy(update={"models": {**settings.models, role: swapped}})
    if model not in candidate.pricing:
        raise ValueError(f"no [pricing] entry for {model!r} in config/settings.toml")
    return candidate


def compare(
    role: str, models: Sequence[str], *, trials: int = 1, ledger: Ledger | None = None
) -> Comparison:
    model_role = ModelRole(role)
    suites = ROLE_SUITES.get(model_role, DEFAULT_SUITES)
    base = load_settings()
    results: list[ModelResult] = []
    aborted: str | None = None
    for model in models:
        opts = EvalOptions(
            suites=suites,
            mode=Mode.LIVE,
            trials=trials,
            settings=with_model(base, model_role, model),
            label=f"compare:{model}",
            ledger=ledger or policy_for(suites[0]).ledger(),
        )
        report = runner.run(opts)
        results.extend(_results(model, report))
        if report.aborted:
            aborted = report.aborted
            break
    return Comparison(role=role, suites=suites, trials=trials, results=results, aborted=aborted)


def _results(model: str, report: Report) -> list[ModelResult]:
    out: list[ModelResult] = []
    for suite in report.suites:
        cases = suite.cases
        total = sum(c.trials for c in cases)
        passed = sum(c.passed_trials for c in cases)
        latency = sum(c.latency_ms for c in cases)
        out.append(
            ModelResult(
                model=model,
                suite=suite.suite,
                pass_rate=passed / total if total else 0.0,
                passed=passed,
                cases=total,
                cost_usd=round(sum(c.cost_usd for c in cases), 4),
                mean_latency_s=round(latency / 1000 / total, 2) if total else 0.0,
                failing=[c.key for c in cases if not c.passed],
            )
        )
    return out


def render(c: Comparison) -> str:
    out = [
        f"# Model comparison: {c.role} on {', '.join(c.suites)} (live, {c.trials} trial(s) per case)",
        "",
        "| model | suite | pass rate | cost | LLM time per case |",
        "|---|---|---|---|---|",
    ]
    for r in c.results:
        out.append(
            f"| {r.model} | {r.suite} | {r.passed}/{r.cases} ({r.pass_rate:.0%}) | ${r.cost_usd:.4f}"
            f" | {r.mean_latency_s:.1f}s |"
        )
    for r in c.results:
        if r.failing:
            out.append(f"\n{r.model} ({r.suite}) failed: {', '.join(r.failing)}")
    if c.aborted:
        out.append(f"\nABORTED: {c.aborted}")
    out.append("\nReport only: defaults in config/settings.toml are unchanged.")
    return "\n".join(out)


def save(c: Comparison) -> str:
    path = runner.RESULTS_DIR / f"compare-{c.role}.json"
    path.write_text(json.dumps(c.model_dump(mode="json"), indent=2) + "\n")
    return str(path)
