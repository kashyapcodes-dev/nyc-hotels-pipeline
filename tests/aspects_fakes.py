"""Builders for spec 18 tests: a scripted LLM for the review scout and extractor (and the
summarizer's writer and judge), fixture pages with literal quotes, and a runner context."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from harness_fakes import final, tool_turn
from sqlalchemy import Connection

from evals.fixtures.web import FixtureFetcher, eval_sources
from nychotels.agents.common.scout import ScoutOutput, ScoutPage
from nychotels.agents.review.schemas import PageObservation, PageObservations
from nychotels.agents.summarizer.schemas import (
    JudgeOutput,
    JudgeVerdict,
    Section,
    Stance,
    Theme,
    WriterOutput,
    WrittenStatement,
)
from nychotels.harness.cost import Usage
from nychotels.harness.llm import CallResult, CallSpec, LLMError
from nychotels.pipeline.roles import RunnerContext
from nychotels.settings import ModelRole, load_neighborhoods, load_settings
from nychotels.sources.search import FixtureSearch
from nychotels.sources.snapshots import SnapshotStore

GUIDE = "https://www.cityguidenews.example/stay/brindle-court"
FINDER = "https://www.roomfinder.example/hotels/brindle-court"
BLOG = "https://www.travelnotes.example/brindle-weekend"
PAGES = {GUIDE: "brindle_guide.html", FINDER: "brindle_roomfinder.html", BLOG: "wren_blog.html"}

AMENITIES = (
    "The Brindle Court Hotel has a quiet reading lounge off the lobby, a small fitness room "
    "open all day, and a coin laundry for guests who stay a week or more."
)
DESK_GUIDE = (
    "The front desk team at the Brindle Court is attentive and remembers returning guests by name."
)
DESK_FINDER = (
    "Guests praise the helpful desk staff, who arrange car services and print boarding passes "
    "without fuss."
)
DESK_BLOG = "The people at the front desk were friendly and checked us in within a few minutes."
SHOWER_BLOG = "Our room at the Wren Alley was modest in size but comfortable, with a shower that ran hot right away."


def obs(
    theme: Theme, stance: Stance, quote: str, paraphrase: str = "A reviewer remark."
) -> PageObservation:
    return PageObservation(theme=theme, stance=stance, paraphrase=paraphrase, evidence_quote=quote)


# what a correct extractor reports from each page
READS: dict[str, list[PageObservation]] = {
    GUIDE: [
        obs(Theme.SERVICE, Stance.POSITIVE, DESK_GUIDE),
        obs(Theme.AMENITIES, Stance.POSITIVE, AMENITIES),
    ],
    FINDER: [
        obs(Theme.SERVICE, Stance.POSITIVE, DESK_FINDER),
        obs(Theme.AMENITIES, Stance.POSITIVE, AMENITIES),
    ],
    BLOG: [
        obs(Theme.SERVICE, Stance.POSITIVE, DESK_BLOG),
        obs(Theme.ROOMS, Stance.POSITIVE, SHOWER_BLOG),
    ],
}

WRITTEN = {
    "service": "Front desk staff are described as patient and willing to hold bags.",
    "amenities": "Reviewers mention a lounge and laundry on site.",
    "rooms": "Opinions on the rooms differ between sources.",
    "noise": "Opinions on night time quiet differ between sources.",
}


class ReviewLLM:
    """Answers by agent name. The scout fetches `scout_urls` (whatever the task says is
    covered); the extractor reports `reads[url]`; the writer writes one statement per theme
    offered; the judge passes everything. Every spec is recorded."""

    def __init__(
        self,
        scout_urls: list[str] | dict[str, list[str]],
        reads: Mapping[str, list[PageObservation]] | None = None,
        scout_fails: bool = False,
        facts: bool = False,
    ) -> None:
        self.scout_urls = scout_urls
        self.reads = dict(READS if reads is None else reads)
        self.scout_fails = scout_fails
        self.facts = facts
        self.specs: list[CallSpec] = []

    def model_for(self, role: ModelRole) -> str:
        return load_settings().models[role].model

    def urls_for(self, task: str) -> list[str]:
        """The pages the scout fetches: one list, or per hotel name found in the task."""
        if isinstance(self.scout_urls, list):
            return self.scout_urls
        return next(v for k, v in self.scout_urls.items() if f"Hotel: {k}" in task)

    def agents(self) -> list[str]:
        return [s.agent for s in self.specs]

    def task_of(self, agent: str, n: int = 0) -> str:
        message: Any = [s for s in self.specs if s.agent == agent][n].messages[0]
        return str(message["content"])

    async def call(self, spec: CallSpec) -> CallResult:
        self.specs.append(spec)
        match spec.agent:
            case "review_scout":
                if self.scout_fails:
                    raise LLMError("scout down", Usage(), 0.0)
                urls = self.urls_for(str(spec.messages[0]))
                if len(spec.messages) == 1:
                    return tool_turn(*(("fetch_page", {"url": u}) for u in urls))
                return final(ScoutOutput(pages=[ScoutPage(url=u) for u in urls]))
            case "review_extract":
                msg = str(spec.messages[0])
                url = next(u for u in self.reads if f"Page URL: {u}" in msg)
                return final(PageObservations(observations=self.reads[url]))
            case "summarizer_writer":
                msg = str(spec.messages[0])
                out = [
                    WrittenStatement(section=Section(t), text=text, fact_ids=[])
                    for t, text in WRITTEN.items()
                    if f"[{t}" in msg
                ]
                if self.facts and "F1" in msg:
                    out.append(
                        WrittenStatement(
                            section=Section.FACTS,
                            text="The hotel is listed under the name Brindle Court Hotel.",
                            fact_ids=["F1"],
                        )
                    )
                return final(WriterOutput(statements=out))
            case "summarizer_judge":
                n = str(spec.messages[0]).count("Statement ")
                return final(
                    JudgeOutput(
                        verdicts=[
                            JudgeVerdict(index=i, grounded=True, reason="ok") for i in range(n)
                        ]
                    )
                )
            case other:
                raise AssertionError(f"unexpected agent {other}")


def context(
    db: Connection,
    tmp_path: Path,
    llm: Any,
    pages: Mapping[str, str] = PAGES,
    **settings: Any,
) -> RunnerContext:
    """A runner context on the fake web. `settings` replaces `[reviews]` fields."""
    base = load_settings()
    cfg = base.model_copy(update={"reviews": base.reviews.model_copy(update=settings)})
    sources = eval_sources()
    store = SnapshotStore(db, sources, base_dir=tmp_path)
    return RunnerContext(
        conn=db,
        settings=cfg,
        neighborhoods=load_neighborhoods(),
        llm=llm,
        fetcher=(_f := FixtureFetcher(store, cfg.fetch, sources, pages)),
        snapshots=_f.store,
        search=FixtureSearch({}),
    )


def no_text(snapshot_id: int) -> str:
    """A snapshot reader for code that must not read page text."""
    raise LookupError(snapshot_id)
