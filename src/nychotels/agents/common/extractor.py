"""Extractor: one snapshot in, typed values out. **No tools.**

It reads exactly one page, delivered inside an `untrusted.wrap()` block, and returns the
role's typed output model (the explorer's is generated from `FieldSpec`s). It cannot search, fetch or write;
a hostile page can at worst make it report a wrong value, which `evidence/record.py` then
checks against the same snapshot and a verifier checks against another domain.
"""

from __future__ import annotations

from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict

from nychotels.domain.models import AgentRole
from nychotels.harness import untrusted
from nychotels.harness.agent import Agent
from nychotels.harness.tools import ToolRegistry
from nychotels.settings import ModelRole


class PageInput(BaseModel):
    model_config = ConfigDict(frozen=True)

    task: str  # trusted, role-specific: which hotel, which fields (no page text)
    page_url: str
    page_text: str  # untrusted; wrapped when rendered


@dataclass(frozen=True)
class ExtractorAgent[OutputT: BaseModel](Agent[PageInput, OutputT]):
    untrusted_max_chars: int = 40_000

    def render_input(self, input: PageInput) -> str:
        page = untrusted.wrap(input.page_text, input.page_url, max_chars=self.untrusted_max_chars)
        return f"{input.task}\n\nPage URL: {input.page_url}\n{page}"


@dataclass(frozen=True)
class ExtractorSpec[OutputT: BaseModel]:
    name: str
    role: AgentRole
    model_role: ModelRole
    version: str
    prompt_version: str
    system: str
    output_model: type[OutputT]
    budget_usd: float = 0.20


def make_extractor[OutputT: BaseModel](
    spec: ExtractorSpec[OutputT], *, untrusted_max_chars: int
) -> ExtractorAgent[OutputT]:
    return ExtractorAgent(
        name=spec.name,
        role=spec.role,
        model_role=spec.model_role,
        version=spec.version,
        prompt_version=spec.prompt_version,
        system=spec.system,
        output_model=spec.output_model,
        tools=ToolRegistry([], untrusted_max_chars=untrusted_max_chars),
        max_turns=2,  # one answer, one repair
        budget_usd=spec.budget_usd,
        untrusted_max_chars=untrusted_max_chars,
    )
