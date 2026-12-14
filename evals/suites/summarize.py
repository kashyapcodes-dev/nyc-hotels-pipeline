"""`summarize` suite (`summary_grounding`): the aspects pass on the fake web, then the
summarizer agents on the stored observations (spec 18), with the case's declared facts as the
accepted claims (the gate is not run: this suite grades the summarizer, not the gate)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import text

from evals.cases import SummaryCase, read_case
from evals.env import CaseRun, CaseSetupError, Mode, eval_env, own_cassette
from evals.graders import SummaryObserved, grade_summary
from nychotels.agents.summarizer import summarize as summarizer
from nychotels.agents.summarizer.schemas import Fact
from nychotels.agents.summarizer.summarize import SummarizeContext, SummarizeRequest
from nychotels.harness.agent import AgentContext
from nychotels.pipeline.aspects import Identity, collect
from nychotels.pipeline.summaries import stored_inputs
from nychotels.store.observation_repo import ObservationRepo
from nychotels.store.pipeline_repo import AgentRunRepo


@dataclass(frozen=True)
class SummarizeSuite:
    name: str
    pending: str | None = None
    profile: str | None = None
    offline: bool = False

    def load_case(self, path: Path) -> SummaryCase:
        return SummaryCase.model_validate(read_case(self.name, path))

    def cassette_dir(self, case: SummaryCase, mode: Mode) -> Path:
        return own_cassette(case)

    async def observe(self, case: SummaryCase, run: CaseRun | None) -> SummaryObserved:
        async with eval_env(run, case.hotel, case.pages, case.search) as env:
            settings, main, hotel = env.run.settings, env.main, env.hotel
            facts = [
                Fact(
                    id=f"F{i}",
                    claim_id=uuid.uuid4(),
                    attribute=f.attribute,
                    label=f.label,
                    value=f.value,
                )
                for i, f in enumerate(case.facts, start=1)
            ]
            agent = AgentContext(llm=env.run.llm, run_log=AgentRunRepo(env.log), hotel_id=hotel.id)
            aspects = await collect(
                hotel.id, hotel.slug, Identity(case.hotel.name, case.hotel.address), env.ctx
            )
            main.commit()
            stored = stored_inputs(
                ObservationRepo(main, env.store.text),
                env.store,
                hotel.id,
                settings.reviews.window_days,
            )
            request = SummarizeRequest(
                hotel_name=case.hotel.name,
                address=case.hotel.address,
                facts=facts,
                mask_values=[f.value for f in facts],
                syndication_min_words=settings.scoring.syndication_min_words,
                accepted_attributes=sorted({*(f.attribute for f in facts), *case.also_accepted}),
                observations=stored.observations,
                pages=stored.pages,
                page_texts=stored.page_texts,
            )
            result = await summarizer.summarize(
                request,
                SummarizeContext(
                    agent=agent, untrusted_max_chars=settings.harness.untrusted_max_chars
                ),
            )
            main.commit()
            ids = env.log.execute(text("SELECT id FROM evidence.snapshots ORDER BY id")).scalars()
            texts = {snap_id: env.store.text(snap_id) for snap_id in ids}
        if aspects.error:
            raise CaseSetupError(f"aspects pass failed: {aspects.error}")
        return SummaryObserved(
            result=result,
            page_texts=texts,
            page_urls={},
            fact_values=[f.value for f in facts],
            fetched=env.fetcher.requested,
        )

    def grade(self, case: SummaryCase, observed: SummaryObserved) -> list[str]:
        return grade_summary(case, observed)
