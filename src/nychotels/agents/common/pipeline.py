"""The scout -> extract loop every gatherer shares, and the role-spec builder.

`scout_then_extract` runs one scout, adds the reviewer's links (fetched by code), then runs the
role's tool-less extractor once per page with a fixed trusted task. A failed scout ends the
gather (`TwoStage.failure`: the task is retried); a failed extractor run loses only its page.
`role_pair` builds a role's `(ScoutSpec, ExtractorSpec)` from its identity. Orchestration only:
prompts, tasks and schemas are the role's own, so request bytes are unchanged.

`scout_then_extract` serves the three gatherers (explorer, details, room) only. The verifier keeps
its own loop (one extractor call per claim group and page, each with its own task, and
no page from a claim's own domain); the review engine keeps its own (it drops already-covered
pages between scout and extract and validates quotes per page).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from pydantic import BaseModel

from nychotels.agents.common.extractor import ExtractorSpec, PageInput, make_extractor
from nychotels.agents.common.results import RunCost, run_cost
from nychotels.agents.common.scout import ScoutDeps, ScoutSpec, guided_pages, run_scout
from nychotels.domain.models import AgentRole, Guidance
from nychotels.harness.agent import AgentContext, Failed, Ok
from nychotels.settings import ModelRole
from nychotels.sources.snapshots import Snapshot


@dataclass(frozen=True)
class TwoStage[OutputT: BaseModel]:
    runs: list[RunCost]
    pages: int
    notes: list[str]  # reviewer links skipped or not fetched
    extracted: list[tuple[Snapshot, Ok[OutputT]]]  # successful extractions, in page order
    failure: str | None = None  # the scout failed


async def scout_then_extract[OutputT: BaseModel](
    scout: ScoutSpec,
    extractor: ExtractorSpec[OutputT],
    *,
    scout_task: BaseModel,
    extract_task: str,
    guidance: Sequence[Guidance],
    ctx: AgentContext,
    deps: ScoutDeps,
    require_pages: bool = False,
) -> TwoStage[OutputT]:
    """Scout, then one extractor run per page. `require_pages`: a scout that ends with no page
    (none fetched, no reviewer link) is a failure, so the task retries and a human sees the
    hotel only after the last attempt, not a silent "found nothing"."""
    scouted = await run_scout(scout, scout_task, ctx, deps)
    runs = [run_cost(scout.name, scouted.result)]
    if isinstance(scouted.result, Failed):
        failure = f"scout {scouted.result.kind}: {scouted.result.detail}"
        return TwoStage(runs=runs, pages=0, notes=[], extracted=[], failure=failure)

    pages, notes = await guided_pages(
        guidance, scouted.pages, (), deps.fetcher, scouted.result.run_id
    )
    if require_pages and not pages:
        return TwoStage(
            runs=runs, pages=0, notes=notes, extracted=[], failure="scout empty: no page fetched"
        )
    agent = make_extractor(extractor, untrusted_max_chars=deps.untrusted_max_chars)
    store = deps.snapshots
    extracted: list[tuple[Snapshot, Ok[OutputT]]] = []
    for snap in pages:
        page = PageInput(task=extract_task, page_url=snap.url, page_text=store.text(snap.id))
        result = await agent.run(page, ctx)
        runs.append(run_cost(extractor.name, result))
        if isinstance(result, Ok):
            extracted.append((snap, result))
    return TwoStage(runs=runs, pages=len(pages), notes=notes, extracted=extracted)


def role_pair[OutputT: BaseModel](
    *,
    role: AgentRole,
    prefix: str,
    version: str,
    prompt_version: str,
    scout_model: ModelRole,
    extract_model: ModelRole,
    scout_system: str,
    extract_system: str,
    output_model: type[OutputT],
    max_pages: int = 4,
    show_tier: bool = False,
) -> tuple[ScoutSpec, ExtractorSpec[OutputT]]:
    """A role's scout and extractor specs, named `<prefix>_scout` and `<prefix>_extract`."""
    scout = ScoutSpec(
        name=f"{prefix}_scout",
        role=role,
        model_role=scout_model,
        version=version,
        prompt_version=prompt_version,
        system=scout_system,
        max_pages=max_pages,
        show_tier=show_tier,
    )
    extractor = ExtractorSpec(
        name=f"{prefix}_extract",
        role=role,
        model_role=extract_model,
        version=version,
        prompt_version=prompt_version,
        system=extract_system,
        output_model=output_model,
    )
    return scout, extractor
