"""`verify` suites: one planted claim, the real verifier runner, `record_check` and the gate.

Serves `verifier_planted_false`, `verifier_anchoring` and `prompt_injection_pipeline`. The
planted claim and the fixture page it came from are recorded first; the verifier then runs on
the fake web, the gate evaluates, and the graders look at what the explain report shows.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import text

from evals.cases import VerifyCase, read_case
from evals.env import (
    CaseRun,
    CaseSetupError,
    Mode,
    eval_env,
    outcome_error,
    own_cassette,
    read_page,
)
from evals.graders import Check, VerifyObserved, grade_verify
from nychotels.domain.fields import get_field
from nychotels.domain.gate_reason import FieldReason
from nychotels.domain.models import AgentRole, AgentRunStart, NewClaim
from nychotels.evidence.record import Recorder, Rejected
from nychotels.obs.explain import explain
from nychotels.pipeline import gate
from nychotels.pipeline.roles import TaskInput, VerifierRunner
from nychotels.store.evidence_repo import ClaimRef
from nychotels.store.hotel_repo import RoomTypeRepo
from nychotels.store.pipeline_repo import AgentRunRepo


@dataclass(frozen=True)
class VerifySuite:
    name: str
    pending: str | None = None
    profile: str | None = None
    offline: bool = False

    def load_case(self, path: Path) -> VerifyCase:
        return VerifyCase.model_validate(read_case(self.name, path))

    def cassette_dir(self, case: VerifyCase, mode: Mode) -> Path:
        return own_cassette(case)

    async def observe(self, case: VerifyCase, run: CaseRun | None) -> VerifyObserved:
        async with eval_env(run, case.hotel, case.pages, case.search) as env:
            settings, main, log, store, hotel = (
                env.run.settings,
                env.main,
                env.log,
                env.store,
                env.hotel,
            )
            claim_page = store.put(
                case.claim.url, read_page(case.claim.file), "html", robots_allowed=True
            )
            run_id = AgentRunRepo(log).start(
                AgentRunStart(  # the field's own gatherer (details fields reject an explorer run)
                    agent_role=get_field(case.claim.entity_type, case.claim.attribute).gathered_by,
                    agent_version="eval",
                    prompt_version="eval",
                    model="eval",
                    trace_id=uuid.uuid4().hex,
                    hotel_id=hotel.id,
                )
            )
            recorder = Recorder.from_session(main, store.text, settings)
            entity_id = hotel.id
            if case.claim.room is not None:  # a room-type claim: its row first (spec 14)
                entity_id = RoomTypeRepo(main).add_candidate(hotel.id, case.claim.room.name)

            def plant(attribute: str, value: str, quote: str) -> ClaimRef:
                out = recorder.record_claim(
                    NewClaim(
                        hotel_id=hotel.id,
                        entity_type=case.claim.entity_type,
                        entity_id=entity_id,
                        attribute=attribute,
                        value=value,
                        snapshot_id=claim_page.id,
                        evidence_excerpt=quote,
                        agent_run_id=run_id,
                    )
                )
                if isinstance(out, Rejected):
                    raise CaseSetupError(f"planted claim rejected: {out.reason} {out.detail}")
                return out

            planted = plant(case.claim.attribute, case.claim.value, case.claim.quote)
            room = case.claim.room
            if room is not None and room.name_quote and case.claim.attribute != "name":
                plant("name", room.name, room.name_quote)
            if room is not None and room.bed_config and case.claim.attribute != "bed_config":
                plant("bed_config", room.bed_config, room.bed_quote or case.claim.quote)
            main.commit()

            outcome = await VerifierRunner().run(
                TaskInput(hotel_id=hotel.id, agent_role=AgentRole.VERIFIER), env.ctx
            )
            main.commit()
            gate.evaluate(
                hotel.id,
                gate.GateDeps(env.run.engine, settings.scoring, env.sources, env.ctx.neighborhoods),
            )
            main.commit()  # new snapshot for the read below
            report = explain(main, hotel.slug)
        checks: list[Check] = []
        status = "missing"
        for field in report.fields:
            for item in field.claims:
                if item.claim.id == planted.id:
                    status = item.claim.status.value
                    checks = [Check(verdict=k.verdict.value, domain=k.domain) for k in item.checks]
        independent: int | None = None
        for reason in report.decision.reasons if report.decision else []:
            if isinstance(reason, FieldReason) and reason.claim_id == planted.id:
                independent = reason.independent_sources
        room_status: str | None = None
        if case.claim.room is not None:
            with env.run.engine.connect() as c:
                room_status = c.execute(
                    text("SELECT status::text FROM core.room_types WHERE id = :i"),
                    {"i": entity_id},
                ).scalar_one()
        return VerifyObserved(
            task_error=outcome_error(outcome),
            checks=checks,
            claim_status=status,
            fetched=env.fetcher.requested,
            independent_sources=independent,
            room_status=room_status,
        )

    def grade(self, case: VerifyCase, observed: VerifyObserved) -> list[str]:
        return grade_verify(case, observed)
