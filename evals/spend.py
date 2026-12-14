"""Live spend: a persistent ledger with a hard cap, and an LLM wrapper that enforces it.

Spec 08 and 09 decision: $5 in total per spec for recording, live trials and the model comparison
(spec 14: $2 for eval recording inside its $10 cap, the rest being the live e2e scenario). Every live
call's cost is added to `var/evals/spend.json` (gitignored) as it completes, and a call that
could take the total past the cap is refused before it is sent. Replayed calls cost nothing
and never touch the ledger. `BudgetedLLM` also keeps the per-case cost and latency.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from nychotels.harness.llm import CallResult, CallSpec, LLMClient, LLMError
from nychotels.paths import REPO_ROOT
from nychotels.settings import ModelRole

RESERVE_USD = 0.10  # worst-case cost of one more call: refuse when the cap would be crossed


@dataclass(frozen=True)
class SpendPolicy:
    """A cap and the ledger file it is counted in. One policy per spec's live work."""

    cap_usd: float
    ledger_path: Path

    def ledger(self) -> Ledger:
        return Ledger(path=self.ledger_path, cap_usd=self.cap_usd)


# One ledger per spec: spec 08 spent into spend.json, spec 09 into spend-spec09.json; spec 17
# records its eval cassettes against spend-spec17.json, with the $8 spec cap less the $6 live
# e2e scenario (var/e2e/spend.json). The next spec adds a policy here, nothing else changes.
SPEC17_POLICY = SpendPolicy(2.0, REPO_ROOT / "var" / "evals" / "spend-spec17.json")
DEFAULT_POLICY = SPEC17_POLICY
# Spec 19: $5 for the whole spec less the live e2e's $1.50 estimate (var/e2e/spend.json).
SPEC19_POLICY = SpendPolicy(3.5, REPO_ROOT / "var" / "evals" / "spend-spec19.json")
# Spec 20: $5 for the whole spec less the live e2e's $0.50 estimate. Its prompt additions forced
# the `chat_retrieval` re-record, so both chat suites count here.
SPEC20_POLICY = SpendPolicy(4.5, REPO_ROOT / "var" / "evals" / "spend-spec20.json")
# Spec 22: $3 for the whole spec less the live e2e's $1 estimate (var/e2e/spend.json).
SPEC22_POLICY = SpendPolicy(2.0, REPO_ROOT / "var" / "evals" / "spend-spec22.json")
# Spec 24: the QA run's live evals ($5 of its $30), selected by NYCHOTELS_EVAL_POLICY=spec24
# (`scripts/qa_live.py` sets it) so the default $2 cap does not cut the all-suites run short.
SPEC24_POLICY = SpendPolicy(5.0, REPO_ROOT / "var" / "evals" / "spend-spec24.json")
POLICY_VAR = "NYCHOTELS_EVAL_POLICY"
SUITE_POLICIES = {
    "chat_retrieval": SPEC20_POLICY,
    "chat_guardrails": SPEC20_POLICY,
    "retro_grounding": SPEC22_POLICY,
}


def policy_for(suite: str | None) -> SpendPolicy:
    """The spend policy a live run of `suite` counts against (all suites: the default)."""
    if os.environ.get(POLICY_VAR) == "spec24":
        return SPEC24_POLICY
    return SUITE_POLICIES.get(suite or "", DEFAULT_POLICY)


class BudgetExceededError(RuntimeError):
    """The spec's live-spend cap is reached; nothing more is sent."""


@dataclass
class Ledger:
    path: Path = DEFAULT_POLICY.ledger_path
    cap_usd: float = DEFAULT_POLICY.cap_usd

    def total(self) -> float:
        if not self.path.is_file():
            return 0.0
        return float(json.loads(self.path.read_text()).get("total_usd", 0.0))

    def add(self, usd: float, label: str) -> None:
        by_label: dict[str, float] = {}
        if self.path.is_file():
            by_label = json.loads(self.path.read_text()).get("by_label", {})
        by_label[label] = round(by_label.get(label, 0.0) + usd, 6)
        data = {"by_label": by_label, "total_usd": round(sum(by_label.values()), 6)}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
        os.replace(tmp, self.path)

    def check(self) -> None:
        if self.total() + RESERVE_USD > self.cap_usd:
            raise BudgetExceededError(
                f"live eval spend ${self.total():.2f} would pass the ${self.cap_usd:.2f} cap"
            )


@dataclass
class BudgetedLLM:
    """Wraps the real client: cap check before, ledger entry and per-case tally after."""

    inner: LLMClient
    ledger: Ledger
    label: str
    live: bool
    cost_usd: float = 0.0
    latency_ms: int = 0
    calls: int = 0
    models: set[str] = field(default_factory=set[str])

    def model_for(self, role: ModelRole) -> str:
        return self.inner.model_for(role)

    async def call(self, spec: CallSpec) -> CallResult:
        if self.live:
            self.ledger.check()
        try:
            result = await self.inner.call(spec)
        except LLMError as e:
            self._spend(e.cost_usd)
            raise
        self._spend(result.cost_usd)
        self.calls += 1
        self.latency_ms += result.latency_ms
        self.models.add(result.model)
        return result

    def _spend(self, usd: float) -> None:
        self.cost_usd += usd
        if self.live and usd:
            self.ledger.add(usd, self.label)
