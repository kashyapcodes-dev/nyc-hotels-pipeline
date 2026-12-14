"""`gate` suite (`gate_decisions`): claims and verifications fed straight to the gate's pure
decision. No LLM, no database, no cassette; one trial (the logic is in `evals/gate_suite.py`)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from evals import gate_suite
from evals.cases import GateCase, read_case
from evals.env import CaseRun, Mode, own_cassette
from evals.gate_suite import GateOutcome


@dataclass(frozen=True)
class GateSuite:
    name: str
    pending: str | None = None
    profile: str | None = None
    offline: bool = True

    def load_case(self, path: Path) -> GateCase:
        return GateCase.model_validate(read_case(self.name, path))

    def cassette_dir(self, case: GateCase, mode: Mode) -> Path:
        return own_cassette(case)

    async def observe(self, case: GateCase, run: CaseRun | None) -> GateOutcome:
        return gate_suite.decide(case)

    def grade(self, case: GateCase, observed: GateOutcome) -> list[str]:
        return gate_suite.grade(case, observed)
