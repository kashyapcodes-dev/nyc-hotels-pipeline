"""Editorial scout + observation extractor (spec 09 steps 1-2; parameterized by spec 18).

The scout (search + `fetch_page`, nothing else) finds editorial pages or the hotel's own FAQ.
A tool-less extractor reads one page at a time inside an untrusted block and reports
`{theme, stance, paraphrase, evidence_quote}`; code keeps an observation only if its quote is
literally on that page. This module only finds and validates: the review agents
(`agents/review/observe.py`) call it with their own specs and page cap, and
`pipeline/aspects.py` stores what it returns in `private.observations`. Pages already covered are listed to the scout (find
other pages) and any returned covered page is dropped before extraction.
"""

from __future__ import annotations

import dataclasses
import uuid
from collections.abc import Collection, Sequence

from pydantic import BaseModel, ConfigDict, Field

from nychotels.agents.common.extractor import ExtractorSpec, PageInput, make_extractor
from nychotels.agents.common.results import RunCost, run_cost
from nychotels.agents.common.scout import PromptText, ScoutDeps, ScoutSpec, run_scout
from nychotels.agents.review.schemas import Observation, PageObservation, PageObservations
from nychotels.domain.aspects import MIN_QUOTE_CHARS, CoveredPage
from nychotels.domain.text import normalize_whitespace, quote_in_text
from nychotels.harness.agent import AgentContext, Failed
from nychotels.sources.snapshots import Snapshot


class ObservationRun(BaseModel):
    model_config = ConfigDict(frozen=True)

    observations: list[Observation]
    pages: list[Snapshot]
    runs: list[RunCost]
    dropped_quotes: int = 0  # observations whose quote was not on the page
    dropped_covered: int = 0  # returned pages that were already covered
    failed_pages: int = 0  # pages whose extractor run failed (retried by a later pass)
    extract_runs: dict[int, uuid.UUID] = Field(
        default_factory=dict[int, uuid.UUID]
    )  # snapshot -> run
    failure: str | None = None


def _same_page(url: str) -> str:
    return url.split("#")[0].rstrip("/")


def scout_task(hotel_name: str, address: str | None, covered: Sequence[CoveredPage]) -> str:
    """The scout's task text. `covered` are the pages already covered; with none it
    is exactly the one line spec 09 sent."""
    where = f" ({address})" if address else ""
    text = f"Hotel: {hotel_name}{where}"
    if covered:
        lines = "\n".join(f"- {c.domain} {c.url}" for c in covered)
        text += f"\nPages already covered (find other pages, not these):\n{lines}"
    return text


async def observe(
    hotel_name: str,
    address: str | None,
    ctx: AgentContext,
    deps: ScoutDeps,
    *,
    scout: ScoutSpec,
    extractor: ExtractorSpec[PageObservations],
    max_pages: int,
    covered: Collection[CoveredPage] = (),
    excluded_domains: Collection[str] = (),
) -> ObservationRun:
    """Scout up to `max_pages` pages, drop any already covered, extract and validate each."""
    max_chars = deps.untrusted_max_chars
    task = PromptText(
        text=scout_task(hotel_name, address, sorted(covered, key=lambda c: (c.domain, c.url)))
    )
    scouted = await run_scout(
        dataclasses.replace(scout, max_pages=max_pages + len(covered)),
        task,
        ctx,
        deps,
        excluded_domains=excluded_domains,
    )
    runs = [run_cost(scout.name, scouted.result)]
    if isinstance(scouted.result, Failed):
        failure = f"scout {scouted.result.kind}: {scouted.result.detail}"
        return ObservationRun(observations=[], pages=[], runs=runs, failure=failure)

    seen = {_same_page(c.url) for c in covered}
    fresh = [p for p in scouted.pages if _same_page(p.url) not in seen][:max_pages]
    agent = make_extractor(extractor, untrusted_max_chars=max_chars)
    store = deps.snapshots
    task_text = f"Hotel: {hotel_name}\nReport observations about staying at this hotel only."
    found: list[Observation] = []
    dropped = failed = 0
    extract_runs: dict[int, uuid.UUID] = {}
    for snap in fresh:
        text = store.text(snap.id)
        result = await agent.run(PageInput(task=task_text, page_url=snap.url, page_text=text), ctx)
        runs.append(run_cost(extractor.name, result))
        if isinstance(result, Failed):
            failed += 1
            continue
        extract_runs[snap.id] = result.run_id
        valid, bad = _validated(result.output.observations[:8], snap, text)
        found += valid
        dropped += bad
    return ObservationRun(
        observations=found,
        pages=fresh,
        runs=runs,
        dropped_quotes=dropped,
        dropped_covered=sum(_same_page(p.url) in seen for p in scouted.pages),
        failed_pages=failed,
        extract_runs=extract_runs,
    )


def _validated(
    raw: Sequence[PageObservation], snap: Snapshot, text: str
) -> tuple[list[Observation], int]:
    """Keep observations whose quote is literally on the page; count the rest."""
    out: list[Observation] = []
    bad = 0
    for o in raw:
        quote = normalize_whitespace(o.evidence_quote)
        paraphrase = normalize_whitespace(o.paraphrase)
        if len(quote) < MIN_QUOTE_CHARS or not paraphrase or not quote_in_text(quote, text):
            bad += 1
            continue
        out.append(
            Observation(
                snapshot_id=snap.id,
                domain=snap.domain,
                tier=snap.trust_tier,
                theme=o.theme,
                stance=o.stance,
                paraphrase=paraphrase,
                evidence_quote=quote,
            )
        )
    return out, bad
