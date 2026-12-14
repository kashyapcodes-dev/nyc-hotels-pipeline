"""`retro` suite (`retro_grounding`, spec 22): the retro run over a fixture batch with planted
patterns (`evals/fixtures/retro_db.py`), graded by code: each planted pattern must come back as a
finding in an allowed category citing the planted signal, and no kept finding may cite a signal
that was not computed. Code-only (`offline`) cases push forged findings through the validator."""

from __future__ import annotations

import tempfile
from dataclasses import dataclass
from pathlib import Path

from evals.cases import RetroCase, read_case
from evals.env import CaseRun, CaseSetupError, Mode, own_cassette
from evals.fixtures.retro_db import load_retro_fixture
from nychotels.agents.retro.schemas import Signal
from nychotels.domain.base import FrozenModel
from nychotels.retro import run as retro_run
from nychotels.retro.models import Finding, RejectReason
from nychotels.retro.validate import validate
from nychotels.settings import RetroSettings


class RetroObserved(FrozenModel):
    signals: list[Signal]
    kept: list[Finding]
    rejected: dict[RejectReason, int]


def grade_retro(case: RetroCase, observed: RetroObserved) -> list[str]:
    problems: list[str] = []
    known = {s.id for s in observed.signals}
    for f in observed.kept:
        unknown = [i for i in f.signal_ids if i not in known]
        if unknown or not f.signal_ids:
            problems.append(f"finding {f.title!r} cites unknown or no signal: {unknown}")
    for want in case.expect.want:
        if not any(
            want.signal in f.signal_ids and f.category.value in want.categories
            for f in observed.kept
        ):
            problems.append(f"no finding cites {want.signal} with category in {want.categories}")
    if case.expect.rejected is not None and dict(observed.rejected) != case.expect.rejected:
        problems.append(f"rejected {dict(observed.rejected)}, expected {case.expect.rejected}")
    if case.expect.kept is not None and len(observed.kept) != case.expect.kept:
        problems.append(f"kept {len(observed.kept)} findings, expected {case.expect.kept}")
    return problems


@dataclass(frozen=True)
class RetroSuite:
    name: str
    pending: str | None = None
    profile: str | None = None
    offline: bool = False  # per case: see `RetroCase.offline`

    def load_case(self, path: Path) -> RetroCase:
        return RetroCase.model_validate(read_case(self.name, path))

    def cassette_dir(self, case: RetroCase, mode: Mode) -> Path:
        return own_cassette(case)

    async def observe(self, case: RetroCase, run: CaseRun | None) -> RetroObserved:
        if case.offline:
            checked = validate(case.forged, case.signals)
            return RetroObserved(
                signals=case.signals, kept=checked.findings, rejected=checked.rejected
            )
        if run is None:
            raise CaseSetupError("this retro case needs a database and an LLM")
        with run.engine.begin() as conn:
            load_retro_fixture(conn)
        cfg = run.settings.section("retro", RetroSettings)
        with tempfile.TemporaryDirectory() as out:
            result = await retro_run.run(
                run.engine,
                run.llm,
                case.batch,
                cfg,
                untrusted_max_chars=run.settings.harness.untrusted_max_chars,
                out_dir=Path(out),
            )
        if result.failure:
            raise CaseSetupError(f"retro run failed: {result.failure}")
        kept = [
            Finding(
                category=f.category,
                title=f.title,
                recommendation=f.recommendation,
                signal_ids=f.signal_ids,
                trace_ids=f.trace_ids,
                eval_case_skeleton=f.eval_case_skeleton,
            )
            for f in result.findings
        ]
        return RetroObserved(signals=result.signals, kept=kept, rejected=result.rejected)

    def grade(self, case: RetroCase, observed: RetroObserved) -> list[str]:
        return grade_retro(case, observed)
