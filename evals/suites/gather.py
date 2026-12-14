"""`gather` suite (`extraction_grounding`): the explorer runs on the fake web; graders check its
claims against the expected values and the attributes it must report as not found."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from evals.cases import GatherCase, read_case
from evals.env import CaseRun, Mode, eval_env, outcome_error, own_cassette
from evals.graders import GatherObserved, grade_gather
from nychotels.domain.models import AgentRole
from nychotels.obs.explain import explain
from nychotels.pipeline.roles import ExplorerRunner, TaskInput


@dataclass(frozen=True)
class GatherSuite:
    name: str
    pending: str | None = None
    profile: str | None = None
    offline: bool = False

    def load_case(self, path: Path) -> GatherCase:
        return GatherCase.model_validate(read_case(self.name, path))

    def cassette_dir(self, case: GatherCase, mode: Mode) -> Path:
        return own_cassette(case)

    async def observe(self, case: GatherCase, run: CaseRun | None) -> GatherObserved:
        async with eval_env(run, case.hotel, case.pages, case.search) as env:
            outcome = await ExplorerRunner().run(
                TaskInput(hotel_id=env.hotel.id, agent_role=AgentRole.EXPLORER), env.ctx
            )
            env.main.commit()
            report = explain(env.main, env.hotel.slug)
        claims = {
            f.attribute: str(item.claim.value) for f in report.fields for item in f.claims[:1]
        }
        not_found: list[str] = []
        for note in outcome.notes:
            if note.startswith("not found: "):
                not_found = [a.strip() for a in note.removeprefix("not found: ").split(",")]
        return GatherObserved(
            task_error=outcome_error(outcome),
            claims=claims,
            not_found=not_found,
            rejected=outcome.claims_rejected,
        )

    def grade(self, case: GatherCase, observed: GatherObserved) -> list[str]:
        return grade_gather(case, observed)
