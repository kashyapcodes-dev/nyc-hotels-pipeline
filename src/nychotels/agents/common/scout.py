"""Scout: search + `fetch_page`, nothing else. Finds pages; never extracts or decides.

A scout answers with the URLs of pages it fetched. `run_scout` maps them to the snapshots
captured during that run (`PageLog`) and drops anything else, so the pages handed to an
extractor are exactly ones this run retrieved through the polite fetcher.

`guided_pages` adds a reviewer's links (architecture §6): fetched by code, up to 3 per hint,
through the same fetcher and rules, on top of the scout's pages. Links get no extra trust.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Sequence
from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict, Field

from nychotels.agents.common.fetch_page import PageLog, fetch_page_tool
from nychotels.agents.common.search import scout_search
from nychotels.domain.models import AgentRole, Guidance
from nychotels.domain.text import registrable_domain
from nychotels.harness.agent import Agent, AgentContext, AgentResult, Ok
from nychotels.harness.tools import ToolRegistry
from nychotels.settings import ModelRole
from nychotels.sources.ports import FetchPort, SnapshotReader
from nychotels.sources.search import SearchProvider
from nychotels.sources.snapshots import Snapshot


class PromptText(BaseModel):
    """A scout task the role renders itself (e.g. to wrap web-derived values)."""

    model_config = ConfigDict(frozen=True)

    text: str


class ScoutPage(BaseModel):
    model_config = ConfigDict(frozen=True)

    url: str = Field(description="URL of a page you fetched with fetch_page.")


class ScoutOutput(BaseModel):
    model_config = ConfigDict(frozen=True)

    pages: list[ScoutPage] = Field(description="Fetched pages worth extracting, best first.")


@dataclass(frozen=True)
class ScoutAgent(Agent[BaseModel, ScoutOutput]):
    def render_input(self, input: BaseModel) -> str:
        return input.text if isinstance(input, PromptText) else super().render_input(input)


@dataclass(frozen=True)
class ScoutSpec:
    """One role's scout: prompt, model role, limits."""

    name: str
    role: AgentRole
    model_role: ModelRole
    version: str
    prompt_version: str
    system: str
    max_turns: int = 12
    budget_usd: float = 0.60
    max_searches: int = 5  # server web search `max_uses` per request
    max_pages: int = 4  # pages handed to extractors
    show_tier: bool = False  # fetch_page reports each page's trust tier


class ScoutRun(BaseModel):
    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    result: AgentResult[ScoutOutput]
    pages: list[Snapshot]  # resolved, deduplicated, at most max_pages
    fetch_attempts: int = 0  # fetch_page calls (0: the scout never looked)


@dataclass(frozen=True)
class ScoutDeps:
    fetcher: FetchPort
    snapshots: SnapshotReader
    search: SearchProvider | None  # None = live server web search
    untrusted_max_chars: int


async def run_scout(
    spec: ScoutSpec,
    task: BaseModel,
    ctx: AgentContext,
    deps: ScoutDeps,
    *,
    excluded_domains: Collection[str] = (),
) -> ScoutRun:
    log = PageLog()
    search = scout_search(deps.search, max_uses=spec.max_searches)
    tools = ToolRegistry(
        [
            *search.client,
            fetch_page_tool(
                deps.fetcher,
                deps.snapshots,
                log,
                excluded_domains=excluded_domains,
                show_tier=spec.show_tier,
            ),
        ],
        untrusted_max_chars=deps.untrusted_max_chars,
    )
    agent = ScoutAgent(
        name=spec.name,
        role=spec.role,
        model_role=spec.model_role,
        version=spec.version,
        prompt_version=spec.prompt_version,
        system=spec.system,
        output_model=ScoutOutput,
        tools=tools,
        max_turns=spec.max_turns,
        budget_usd=spec.budget_usd,
        server_tools=search.server,
    )
    result = await agent.run(task, ctx)
    pages: list[Snapshot] = []
    if isinstance(result, Ok):
        for page in result.output.pages:
            snap = log.get(page.url)
            if snap is not None and all(p.id != snap.id for p in pages):
                pages.append(snap)
    return ScoutRun(result=result, pages=pages[: spec.max_pages], fetch_attempts=log.attempts)


def guidance_notes(guidance: Sequence[Guidance]) -> str | None:
    """The reviewer's notes, for a scout prompt only (extractors never see them)."""
    if not guidance:
        return None
    lines = [f"- ({g.attribute or 'all fields'}) {g.note}" for g in guidance]
    return "Reviewer's notes on where to look:\n" + "\n".join(lines)


async def guided_pages(
    guidance: Sequence[Guidance],
    scouted: Sequence[Snapshot],
    excluded: Collection[str],
    fetcher: FetchPort,
    run_id: uuid.UUID,
) -> tuple[list[Snapshot], list[str]]:
    """Reviewer links are fetched by code, so they are always read; same fetch rules."""
    pages = list(scouted)
    notes: list[str] = []
    urls = dict.fromkeys(url for g in guidance for url in g.urls[:3])
    for url in urls:
        own_domain = f"reviewer link skipped (the claims' own domain): {url}"
        if registrable_domain(url) in excluded:
            notes.append(own_domain)
            continue
        got = await fetcher.fetch(url, run_id=run_id)
        if not isinstance(got, Snapshot):
            notes.append(f"reviewer link not fetched ({got.reason}): {url}")
        elif got.domain in excluded:
            notes.append(own_domain)
        elif all(p.id != got.id for p in pages):
            pages.append(got)
    return pages, notes


@dataclass(frozen=True)
class ScoutContext:
    """What a role's gather/verify function runs with: agent plumbing and the scout's tools."""

    agent: AgentContext
    deps: ScoutDeps
