"""Role runners: the one contract the worker knows (architecture §7).

`RoleRunner.run(task, ctx) -> TaskOutcome`. A runner calls its agent or code step, then
passes what was found to `evidence/record.py`, the only writer of claims and verifications.
A failed outcome with `retryable=True` means the worker calls `pipeline.fail_task` (backoff,
then escalation); the runner never touches the task row itself.

This module holds the contract and the explorer, details, room and verifier runners; the system
runner is `pipeline/system_step.py`.

Refresh (spec 13): a task whose payload carries `refresh` (`RefreshPayload`) works only on
the named fields. A gatherer records findings for those fields only; a verifier with
`claim_ids` re-checks those accepted claims for fresh evidence on another domain.
"""

from __future__ import annotations

import json
import uuid
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from opentelemetry.trace import Span
from pydantic import BaseModel, ConfigDict, Field, JsonValue
from sqlalchemy import Connection

from nychotels.agents.common.results import CostedResult, GatherResult
from nychotels.agents.common.scout import ScoutContext, ScoutDeps
from nychotels.agents.details.gather import DetailsHint, gather_details
from nychotels.agents.explorer.gather import HotelHint, gather
from nychotels.agents.room.gather import (
    HOTEL_ATTRIBUTE,
    RoomFinding,
    RoomHint,
    gather_rooms,
)
from nychotels.agents.verifier.verify import ClaimToCheck, VerifyRequest, verify
from nychotels.domain.fields import SqFtRange, fields_gathered_by, size_text
from nychotels.domain.models import (
    AgentRole,
    ClaimStatus,
    EntityType,
    Guidance,
    NewClaim,
    Verdict,
)
from nychotels.domain.parsing.rooms import normalize_room_name
from nychotels.domain.text import registrable_domain
from nychotels.evidence.record import Recorder, Rejected
from nychotels.harness.agent import AgentContext
from nychotels.harness.llm import LLM
from nychotels.harness.tracing import current_trace_id, set_attrs, span
from nychotels.pipeline.claim_tally import ClaimCount
from nychotels.pipeline.payloads import (
    DetailsPayload,
    ExplorerPayload,
    RefreshPayload,
    TaskPayload,
)
from nychotels.settings import NeighborhoodConfig, Settings
from nychotels.sources.ports import FetchPort, SnapshotReader
from nychotels.sources.search import SearchProvider
from nychotels.store.evidence_repo import ClaimRepo, ClaimRow
from nychotels.store.hotel_repo import HotelRepo, RoomTypeRepo
from nychotels.store.pipeline_repo import AgentRunRepo

MAX_ROOM_TYPES = 8  # per hotel (spec 14)


def refresh_of(task: TaskInput) -> RefreshPayload | None:
    return TaskPayload.model_validate(task.payload).refresh


class TaskInput(BaseModel):
    """What a runner gets: one row of `pipeline.tasks` (fresh context: payload only)."""

    model_config = ConfigDict(frozen=True)

    hotel_id: uuid.UUID
    agent_role: AgentRole
    task_id: uuid.UUID | None = None
    payload: dict[str, JsonValue] = Field(default_factory=dict[str, JsonValue])


class TaskOutcome(BaseModel):
    """Small typed result of one role run. Never page text or excerpts."""

    model_config = ConfigDict(frozen=True)

    ok: bool
    retryable: bool = False
    error: str | None = None
    claims_written: int = 0
    rejections: list[Rejected] = Field(default_factory=list[Rejected])
    verdicts: dict[Verdict, int] = Field(default_factory=dict[Verdict, int])
    notes: list[str] = Field(default_factory=list[str])
    cost_usd: float = 0.0
    run_ids: list[uuid.UUID] = Field(default_factory=list[uuid.UUID])
    trace_id: str | None = None

    @property
    def claims_rejected(self) -> int:
        return len(self.rejections)


@dataclass(frozen=True)
class RunnerContext:
    """Dependencies of every runner. `conn` holds one task's claims and verifications (one
    transaction); `log_conn`, when set, is an autocommit connection for `agent_runs` rows so
    they survive a failed task (the fetcher's snapshot store uses the same one)."""

    conn: Connection
    settings: Settings
    neighborhoods: list[NeighborhoodConfig]
    llm: LLM
    fetcher: FetchPort
    snapshots: SnapshotReader  # read side; agents read page text only through this
    search: SearchProvider | None = None  # None = live server web search
    pipeline_run_id: uuid.UUID | None = None
    log_conn: Connection | None = None

    def run_log(self) -> AgentRunRepo:
        return AgentRunRepo(self.log_conn or self.conn)

    @property
    def guest_review_domains(self) -> list[str]:
        return self.fetcher.sources.guest_review_domains

    def recorder(self) -> Recorder:
        return Recorder.from_session(self.conn, self.snapshots.text, self.settings)

    def agent_context(self, hotel_id: uuid.UUID, task_id: uuid.UUID | None = None) -> AgentContext:
        """What an agent call needs: the LLM, the run log, and which run/task/hotel it serves."""
        return AgentContext(
            llm=self.llm,
            run_log=self.run_log(),
            pipeline_run_id=self.pipeline_run_id,
            task_id=task_id,
            hotel_id=hotel_id,
        )

    def scout_deps(self) -> ScoutDeps:
        return ScoutDeps(
            fetcher=self.fetcher,
            snapshots=self.snapshots,
            search=self.search,
            untrusted_max_chars=self.settings.harness.untrusted_max_chars,
        )

    def scout_context(self, task: TaskInput) -> ScoutContext:
        return ScoutContext(
            agent=self.agent_context(task.hotel_id, task.task_id), deps=self.scout_deps()
        )


class RoleRunner(Protocol):
    role: AgentRole

    async def run(self, task: TaskInput, ctx: RunnerContext) -> TaskOutcome: ...


def _guidance(task: TaskInput) -> list[Guidance]:
    """The reviewer hints the orchestrator put in the payload (architecture §6)."""
    return TaskPayload.model_validate(task.payload).guidance


def _hint(task: TaskInput, ctx: RunnerContext) -> HotelHint:
    """Payload first (architecture §5: the explorer gets name + seed_address), else the row."""
    row = HotelRepo(ctx.conn).get(task.hotel_id)
    body = ExplorerPayload.model_validate(task.payload)
    return HotelHint(
        hotel_id=row.id,
        name=body.name if body.name is not None else row.name,
        seed_address=body.seed_address if body.seed_address is not None else row.seed_address,
        guidance=_guidance(task),
    )


class ExplorerRunner:
    """Explorer agent -> `record_claim` for each finding. Sets the hotel `enriching`."""

    role = AgentRole.EXPLORER

    async def run(self, task: TaskInput, ctx: RunnerContext) -> TaskOutcome:
        with span("task.explorer", hotel_id=str(task.hotel_id)) as s:
            HotelRepo(ctx.conn).mark_enriching(task.hotel_id)
            gather_ctx = ctx.scout_context(task)
            result = await gather(_hint(task, ctx), gather_ctx)
            return _record_findings(task, ctx, result, s)


class DetailsRunner:
    """Details agent (spec 13) -> `record_claim` for each finding. Optional facts only, so
    the hotel's status is left alone (it may already be published)."""

    role = AgentRole.DETAILS

    async def run(self, task: TaskInput, ctx: RunnerContext) -> TaskOutcome:
        with span("task.details", hotel_id=str(task.hotel_id)) as s:
            row = HotelRepo(ctx.conn).get(task.hotel_id)
            body = DetailsPayload.model_validate(task.payload)
            refresh = refresh_of(task)
            hint = DetailsHint(
                hotel_id=row.id,
                name=body.name if body.name is not None else row.name,
                address=body.address if body.address is not None else row.seed_address,
                official_url=body.official_url,
                guidance=_guidance(task),
                **({} if refresh is None else {"attributes": refresh.attributes}),
            )
            details_ctx = ctx.scout_context(task)
            result = await gather_details(hint, details_ctx)
            return _record_findings(task, ctx, result, s)


class RoomRunner:
    """Room agent (spec 14) -> `record_claim` for each finding. Room types and the renovation
    year are optional facts of a published hotel, so its status is left alone.

    The catalogue (which room types exist) comes from the hotel's accepted official domain
    only: findings from pages on another domain are dropped and counted. At most
    `MAX_ROOM_TYPES` types per hotel (the first distinct normalized names, in page then
    extraction order); a re-run reuses the rows that exist. No accepted `official_url`: the
    task succeeds with no claims."""

    role = AgentRole.ROOM

    async def run(self, task: TaskInput, ctx: RunnerContext) -> TaskOutcome:
        with span("task.room", hotel_id=str(task.hotel_id)) as s:
            row = HotelRepo(ctx.conn).get(task.hotel_id)
            official = _official_url(task, ctx)
            if official is None:
                set_attrs(s, outcome="ok", claims_written=0, no_official_url=True)
                return TaskOutcome(ok=True, notes=["no accepted official_url: no room data"])
            url, domain = official
            body = DetailsPayload.model_validate(task.payload)
            hint = RoomHint(
                hotel_id=row.id,
                name=body.name if body.name is not None else row.name,
                address=body.address if body.address is not None else row.seed_address,
                official_url=url,
                official_domain=domain,
                guidance=_guidance(task),
            )
            result = await gather_rooms(hint, ctx.scout_context(task))
            base = _cost_fields(result)
            if result.failure is not None:
                set_attrs(s, outcome="failed")
                return TaskOutcome(ok=False, retryable=True, error=result.failure, **base)

            kept = [f for f in result.findings if f.domain == domain]
            off_domain = len(result.findings) - len(kept)
            rooms = RoomTypeRepo(ctx.conn)
            allowed, over_cap = _room_names(kept, [r.name for r in rooms.for_hotel(row.id)])
            count, unnamed = _record_room_findings(ctx, row.id, kept, allowed)
            set_attrs(
                s,
                outcome="ok",
                pages=result.pages,
                room_types=len(allowed),
                claims_written=count.written,
                claims_rejected=len(count.rejections),
                off_domain=off_domain,
                rejected_reasons=count.rejected_reasons(),
            )
            notes = list(result.notes)
            if off_domain:
                notes.append(f"dropped {off_domain} finding(s) from pages off the official domain")
            if over_cap:
                notes.append(f"dropped {over_cap} room type(s) over the cap of {MAX_ROOM_TYPES}")
            if unnamed:
                notes.append(f"dropped {unnamed} finding(s) with no room name")
            notes += [f"{r.agent} failed: {r.failure}" for r in result.runs if r.failure]
            return TaskOutcome(
                ok=True,
                claims_written=count.written,
                rejections=count.rejections,
                notes=notes,
                **base,
            )


def _official_url(task: TaskInput, ctx: RunnerContext) -> tuple[str, str] | None:
    """The hotel's accepted official URL and its registrable domain; None when it has none."""
    claims = ClaimRepo(ctx.conn, ctx.snapshots.text)
    accepted = [
        c
        for c in claims.live_for(task.hotel_id, "official_url")
        if c.status is ClaimStatus.ACCEPTED
    ]
    if not accepted:
        return None
    url = str(accepted[0].value)
    domain = registrable_domain(url)
    return None if domain is None else (url, domain)


def _record_room_findings(
    ctx: RunnerContext, hotel_id: uuid.UUID, findings: Sequence[RoomFinding], allowed: set[str]
) -> tuple[ClaimCount, int]:
    """Record the findings of allowed rooms (and hotel-level ones); also the number dropped
    for having no room name. Room types over the cap are skipped silently (counted by the
    caller); a new name gets its candidate row."""
    rooms = RoomTypeRepo(ctx.conn)
    count = ClaimCount(ctx.recorder())
    unnamed = 0
    for f in findings:
        if f.attribute == HOTEL_ATTRIBUTE:
            entity_type, entity_id = EntityType.HOTEL, hotel_id
        elif not f.room_name or not f.room_name.strip():
            unnamed += 1
            continue
        elif normalize_room_name(f.room_name) not in allowed:
            continue  # over the cap
        else:
            entity_type = EntityType.ROOM_TYPE
            entity_id = rooms.add_candidate(hotel_id, f.room_name.strip())
        count.claim(entity_claim(hotel_id, entity_type, entity_id, f))
    return count, unnamed


def _room_names(findings: Sequence[RoomFinding], existing: Sequence[str]) -> tuple[set[str], int]:
    """The normalized room names that get claims: existing rows first (a re-run keeps them),
    then new names in finding order while the hotel has fewer than `MAX_ROOM_TYPES`. Also the
    number of new names dropped over the cap."""
    allowed = {normalize_room_name(n) for n in existing}
    over_cap = 0
    seen: set[str] = set()
    for f in findings:
        if f.attribute == HOTEL_ATTRIBUTE or not f.room_name or not f.room_name.strip():
            continue
        key = normalize_room_name(f.room_name)
        if key in allowed or key in seen:
            continue
        if len(allowed) < MAX_ROOM_TYPES:
            allowed.add(key)
        else:
            seen.add(key)
            over_cap += 1
    return allowed, over_cap


class _Stated(Protocol):
    """What a gatherer's finding carries: one stated value with its quote and provenance."""

    @property
    def attribute(self) -> str: ...
    @property
    def value(self) -> str: ...
    @property
    def evidence_quote(self) -> str: ...
    @property
    def snapshot_id(self) -> int: ...
    @property
    def agent_run_id(self) -> uuid.UUID: ...


def entity_claim(
    hotel_id: uuid.UUID, entity_type: EntityType, entity_id: uuid.UUID, f: _Stated
) -> NewClaim:
    """A gatherer's finding as the claim about one entity of the hotel."""
    return NewClaim(
        hotel_id=hotel_id,
        entity_type=entity_type,
        entity_id=entity_id,
        attribute=f.attribute,
        value=f.value,
        snapshot_id=f.snapshot_id,
        evidence_excerpt=f.evidence_quote,
        agent_run_id=f.agent_run_id,
    )


def _cost_fields(result: CostedResult) -> dict[str, Any]:
    """The outcome fields every gatherer run reports: cost, its run rows, the trace."""
    return {
        "cost_usd": result.cost_usd,
        "run_ids": [r.run_id for r in result.runs],
        "trace_id": current_trace_id(),
    }


def _record_findings(
    task: TaskInput, ctx: RunnerContext, result: GatherResult, s: Span
) -> TaskOutcome:
    """A gatherer's findings -> `record_claim` (a refresh task keeps only its fields)."""
    base = _cost_fields(result)
    if result.failure is not None:
        set_attrs(s, outcome="failed")
        return TaskOutcome(ok=False, retryable=True, error=result.failure, **base)

    refresh = refresh_of(task)
    findings = result.findings
    if refresh is not None:
        findings = [f for f in findings if f.attribute in refresh.attributes]
    count = ClaimCount(ctx.recorder())
    for f in findings:
        count.claim(entity_claim(task.hotel_id, EntityType.HOTEL, task.hotel_id, f))
    set_attrs(
        s,
        outcome="ok",
        pages=result.pages,
        claims_written=count.written,
        claims_rejected=len(count.rejections),
        rejected_reasons=count.rejected_reasons(),
    )
    notes = [f"not found: {', '.join(result.not_found)}"] if result.not_found else []
    notes += result.notes
    notes += [f"{r.agent} failed: {r.failure}" for r in result.runs if r.failure]
    return TaskOutcome(
        ok=True, claims_written=count.written, rejections=count.rejections, notes=notes, **base
    )


def _claims_to_check(
    task: TaskInput, ctx: RunnerContext, recheck: bool, guidance: list[Guidance]
) -> list[ClaimRow]:
    """Which claims a verifier task checks. A refresh recheck (spec 13): the named accepted
    claims. A refresh verify: the new unchecked claims of the refreshed fields. Otherwise
    unchecked claims, or with `recheck` every unaccepted one (narrowed to the hints)."""
    claims = ClaimRepo(ctx.conn, ctx.snapshots.text)
    refresh = refresh_of(task)
    if refresh is not None and refresh.claim_ids:
        return claims.by_ids(task.hotel_id, refresh.claim_ids)
    recheck = recheck or TaskPayload.model_validate(task.payload).recheck
    rows = claims.to_verify(task.hotel_id, recheck=recheck)
    if refresh is not None:
        return [r for r in rows if r.attribute in refresh.attributes]
    fields = narrowed_to(guidance)
    if recheck and fields is not None:
        rows = [r for r in rows if r.attribute in fields]
    return rows


def narrowed_to(guidance: list[Guidance]) -> set[str] | None:
    """The union of the hints' fields; None (all fields) when there is no hint or any
    hint names no field. System-field hints are ignored: the verifier never checks those."""
    if any(g.attribute is None for g in guidance):
        return None
    system = {f.attribute for f in fields_gathered_by(AgentRole.SYSTEM)}
    return {g.attribute for g in guidance if g.attribute and g.attribute not in system} or None


def _claim_text(row: ClaimRow) -> str:
    """The claimed value as text the verifier can show and the field's value model parses
    back: a size reads '300-350 sq ft' (spec 14); an object or list (a fee) is JSON, which its
    parser reads (a Python repr would not parse); everything else is its plain form."""
    if row.entity_type is EntityType.ROOM_TYPE and row.attribute == "sq_ft":
        return size_text(SqFtRange.model_validate(row.value))
    if isinstance(row.value, dict | list):
        return json.dumps(row.value)
    return str(row.value)


def _subject(ctx: RunnerContext, row: ClaimRow) -> str | None:
    """Which room a room-type claim is about (spec 14): its name, plus the claimed beds for a
    size or occupancy claim (the accepted `bed_config` if any, else the first live claim)."""
    if row.entity_type is not EntityType.ROOM_TYPE:
        return None
    name = RoomTypeRepo(ctx.conn).name(row.entity_id)
    if row.attribute not in ("sq_ft", "max_occupancy"):
        return name
    beds = ClaimRepo(ctx.conn, ctx.snapshots.text).live_for_entity(
        row.entity_type, row.entity_id, "bed_config"
    )
    beds.sort(key=lambda c: c.status is not ClaimStatus.ACCEPTED)  # stable: accepted first
    return f"{name} (bed_config: {beds[0].value})" if beds else name


@dataclass(frozen=True)
class VerifierRunner:
    """Verifier agent -> `record_check` for each observation; code decides the verdict.
    `recheck` (or payload `recheck`, set by `requeue`) includes already-checked unaccepted
    claims, narrowed to the hints' fields (any hint without a field = all fields)."""

    recheck: bool = False
    role = AgentRole.VERIFIER

    async def run(self, task: TaskInput, ctx: RunnerContext) -> TaskOutcome:
        with span("task.verifier", hotel_id=str(task.hotel_id)) as s:
            guidance = _guidance(task)
            rows = _claims_to_check(task, ctx, self.recheck, guidance)
            if not rows:
                set_attrs(s, outcome="ok", claims=0)
                return TaskOutcome(ok=True, notes=["no claims to verify"])
            request = VerifyRequest(
                hotel_name=HotelRepo(ctx.conn).get(task.hotel_id).name,
                claims=[
                    ClaimToCheck(
                        claim_id=r.id,
                        entity_type=r.entity_type,
                        attribute=r.attribute,
                        value=_claim_text(r),
                        excerpt=r.evidence_excerpt,
                        domain=r.domain,
                        subject=_subject(ctx, r),
                    )
                    for r in rows
                ],
                guidance=guidance,
            )
            verify_ctx = ctx.scout_context(task)
            result = await verify(request, verify_ctx)

            recorder = ctx.recorder()
            verdicts: Counter[Verdict] = Counter()
            for o in result.observations:
                verdict = recorder.record_check(
                    o.claim_id,
                    o.agent_run_id,
                    o.observed_value,
                    o.evidence_quote,
                    o.snapshot_id,
                    o.rationale,
                )
                verdicts[verdict] += 1
            error = result.failure
            if error is None and result.unchecked:
                error = f"every extractor call failed for {len(result.unchecked)} claim(s)"
            set_attrs(
                s,
                outcome="failed" if error else "ok",
                claims=len(rows),
                pages=result.pages,
                verdicts=",".join(f"{k}={v}" for k, v in sorted(verdicts.items())) or None,
            )
            notes = [*result.notes]
            notes += [f"{r.agent} failed: {r.failure}" for r in result.runs if r.failure]
            return TaskOutcome(
                ok=error is None,
                retryable=error is not None,
                error=error,
                verdicts=dict(verdicts),
                notes=notes,
                cost_usd=result.cost_usd,
                run_ids=[r.run_id for r in result.runs],
                trace_id=current_trace_id(),
            )
