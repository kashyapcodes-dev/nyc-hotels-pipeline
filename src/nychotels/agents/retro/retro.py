"""The retro agent: `RetroInput(batch, signals) -> RetroOutput(findings)`. Tool-less, no web.
One `agent_runs` row per run, `hotel_id` null. The signals go in a delimited data block (they are
code-computed aggregates, but are still treated as data). Output is unvalidated: `retro/validate.py`
decides which findings survive."""

from __future__ import annotations

from dataclasses import dataclass

from nychotels.agents.retro.prompts import PROMPT_VERSION, SYSTEM
from nychotels.agents.retro.schemas import RetroInput, RetroOutput
from nychotels.domain.models import AgentRole
from nychotels.harness import untrusted
from nychotels.harness.agent import Agent
from nychotels.harness.tools import ToolRegistry
from nychotels.settings import ModelRole

AGENT_VERSION = "retro-1"


@dataclass(frozen=True)
class _Retro(Agent[RetroInput, RetroOutput]):
    untrusted_max_chars: int = 40_000

    def render_input(self, input: RetroInput) -> str:
        lines = "\n".join(
            f"{s.id} | kind {s.kind} | subject {s.subject} | {s.metric} = {s.value} | {s.detail}"
            for s in input.signals
        )
        block = untrusted.wrap(lines, "batch signals", max_chars=self.untrusted_max_chars)
        return f"Batch: {input.batch}\n\nSignals:\n{block}\n\nPropose findings."


def build(budget_usd: float, untrusted_max_chars: int) -> Agent[RetroInput, RetroOutput]:
    return _Retro(
        name="retro",
        role=AgentRole.RETRO,
        model_role=ModelRole.RETRO,
        version=AGENT_VERSION,
        prompt_version=PROMPT_VERSION,
        system=SYSTEM,
        output_model=RetroOutput,
        tools=ToolRegistry([], untrusted_max_chars=untrusted_max_chars),
        max_turns=2,
        budget_usd=budget_usd,
        untrusted_max_chars=untrusted_max_chars,
    )
