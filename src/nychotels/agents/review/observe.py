"""Review agents (spec 18): the editorial scout and observation extractor of the aspects pass.

`review_scout` (search + `fetch_page`, nothing else) and `review_extract` (tool-less, one
wrapped page) are the editorial scout and extractor under role `review`: they use the summarizer's
model roles (`summarizer_scout`, `summarizer_extract`), so no new
prompt or config key exists. A `review` run is a separate `agent_runs` role because the
summary queue's suppression reads the latest `summarizer` run per hotel. Neither agent writes
anything: `pipeline/aspects.py` stores what `observe()` returns.
"""

from __future__ import annotations

from collections.abc import Collection

from nychotels.agents.common.pipeline import role_pair
from nychotels.agents.common.scout import ScoutDeps
from nychotels.agents.review.engine import ObservationRun, observe
from nychotels.agents.review.prompts import EXTRACT_SYSTEM, PROMPT_VERSION, SCOUT_SYSTEM
from nychotels.agents.review.schemas import PageObservations
from nychotels.domain.aspects import CoveredPage
from nychotels.domain.models import AgentRole
from nychotels.harness.agent import AgentContext
from nychotels.settings import ModelRole

AGENT_VERSION = "review-1"

SCOUT, EXTRACTOR = role_pair(
    role=AgentRole.REVIEW,
    prefix="review",
    version=AGENT_VERSION,
    prompt_version=PROMPT_VERSION,
    scout_model=ModelRole.SUMMARIZER_SCOUT,
    extract_model=ModelRole.SUMMARIZER_EXTRACT,
    scout_system=SCOUT_SYSTEM,
    extract_system=EXTRACT_SYSTEM,
    output_model=PageObservations,
    show_tier=True,
)


async def observe_hotel(
    hotel_name: str,
    address: str | None,
    ctx: AgentContext,
    deps: ScoutDeps,
    *,
    max_pages: int,
    excluded_domains: Collection[str],
    covered: Collection[CoveredPage] = (),
) -> ObservationRun:
    """Scout up to `max_pages` new editorial pages and extract observations from each.
    `covered` are the pages already covered; they are listed to the scout and any
    returned one is dropped."""
    return await observe(
        hotel_name,
        address,
        ctx,
        deps,
        scout=SCOUT,
        extractor=EXTRACTOR,
        max_pages=max_pages,
        covered=covered,
        excluded_domains=excluded_domains,
    )
