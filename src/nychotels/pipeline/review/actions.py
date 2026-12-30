"""Review actions (spec 07): how a person resolves the review queue. The UI only calls these.

A human value is a claim like any other: a `human` source (`reviewer:<id>`, tier 1), a
snapshot whose body is the reviewer's note plus a line `value: <canonical value>`, and a claim
`asserted_by` the reviewer quoting that line. Then the gate runs (inline, pure code) and
decides as always; nothing here writes a domain column or publishes.

- `approve`: restate one competing claim's value as the reviewer's own. Item -> `approved`.
- `correct`: a typed value for an explorer field (note required). Item -> `corrected`.
  Both go through `_resolve_with_claim`: same claim, resolution, audit event and address rule.
- A human address (approved or corrected) retires the live human claims on system fields
  and requeues the system step, which geocodes it; the gate runs after that step (next
  `hotels run`), not inline.
- `research_again`: save a hint (note, up to 3 links fetched now so they are cached for the
  scout), then requeue the system step for a system field (it reads no hints), else the
  verifier, or the explorer when the field has no live claim. The item stays open; the gate
  closes it if the field later passes.
- An approved or corrected `official_url` that promoted its domain also re-runs the gate
  (inline, code only, no task requeued) for every other non-rejected hotel with claims or
  verification evidence on that domain: promotion is global. `Resolution.regated` lists them.
- A `missing` item (no claim at all) offers `correct`, `research_again` and `reject_hotel`,
  never `approve`.
- `reject_hotel`: refused while a task runs; every open item of the hotel -> `rejected`, its
  queued tasks dropped; hotel `rejected`.
- `retry_task`: a `max_retries` item requeues its task's role. Item -> `approved` ("retried").
- `accept_station`: a 2nd or 3rd subway station the gate left out (it raises no item): per
  unaccepted fact, an item is added and approved at once with the system claim's value.

Every resolution action is async (the UI awaits them all alike) and sets `resolved_by` to the
reviewer id. Requeued work is drained by `hotels run`; nothing here runs an agent.

Audit (spec 12): approve, correct, research_again and reject_hotel need a reason tag (the
note is optional except on research_again). Each action writes an `audit.review_events` row in
its own transaction, and claim writes carry the reviewer as the audit actor.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from urllib.parse import urlsplit

from pydantic import JsonValue, ValidationError
from sqlalchemy import Connection

from nychotels.audit.classify import classify_human_value
from nychotels.audit.context import set_context
from nychotels.domain.audit import AutoClass, ReasonTag, ReviewAction, ReviewEvent
from nychotels.domain.fields import fields_gathered_by, get_field
from nychotels.domain.ids import canonical_json
from nychotels.domain.models import (
    AgentRole,
    ClaimStatus,
    Decision,
    EntityType,
    HotelStatus,
    NewClaim,
    ReviewReason,
    ReviewStatus,
    TaskStatus,
)
from nychotels.domain.text import normalize_address
from nychotels.evidence.record import Recorder, Rejected
from nychotels.harness.tracing import current_trace_id
from nychotels.obs.logging import get_logger
from nychotels.pipeline import gate, note_reader
from nychotels.pipeline.passes import PASSES
from nychotels.pipeline.review.deps import ReviewDeps
from nychotels.pipeline.review.models import ItemView, Regated, Resolution, ReviewError
from nychotels.pipeline.review.queries import OFFICIAL_URL, field_of, view
from nychotels.pipeline.system_step import pick_address
from nychotels.pipeline.taskqueue import requeue
from nychotels.sources.snapshots import Snapshot
from nychotels.store.audit_repo import AuditRepo
from nychotels.store.evidence_repo import ClaimReader, ClaimWriter
from nychotels.store.hotel_repo import HotelRepo, NearbyPlaceRepo
from nychotels.store.pipeline_repo import TaskRepo
from nychotels.store.review_repo import HintRepo, ReviewItemRow, ReviewRepo

log = get_logger(__name__)

MAX_LINKS = 3
ADDRESS = "address_line1"
# computed from the address by the system step (geo, neighborhood, subway)
STATION_FACTS = ("lines", "walk_minutes")
# a fact not accepted says why in its item, as the gate would
_WHY = {
    ClaimStatus.CONFLICTED: ReviewReason.CONFLICT,
    ClaimStatus.VERIFIED: ReviewReason.SINGLE_SOURCE,
}
SYSTEM_FIELDS = tuple((f.entity_type, f.attribute) for f in fields_gathered_by(AgentRole.SYSTEM))
RUN_HINT = "Requeued work runs on the next `hotels run`; this UI never runs agents."


async def approve(
    deps: ReviewDeps, item_id: uuid.UUID, claim_id: uuid.UUID, reason: str, note: str = ""
) -> Resolution:
    """Restate one competing claim's value as the reviewer's own claim, then gate."""
    tag = reason_tag(reason)
    with deps.engine.begin() as conn:
        _actor(deps, conn)
        v = view(conn, item_id)
        attribute = _open_field_item(v)
        if v.item.reason is ReviewReason.MISSING:
            raise ReviewError("nothing to approve: no claim exists. Correct it or research again")
        chosen = next((c for c in v.claims if c.id == claim_id), None)
        if chosen is None:
            raise ReviewError("that claim is not a live claim on this item's field")
        stale = _resolve_with_claim(
            deps,
            conn,
            v,
            ReviewStatus.APPROVED,
            ReviewAction.APPROVE,
            tag,
            note,
            entity_type=chosen.entity_type,
            entity_id=chosen.entity_id,
            value=chosen.value,
            text=note.strip() or f"Approved the value claimed by {chosen.domain}.",
            chosen_claim_id=chosen.id,
            rejected_claim_ids=[c.id for c in v.claims if c.id != chosen.id],
        )
    out = _after_value(deps, v.item.hotel_id, attribute, stale, "approved")
    return await _after_publish(deps, v.item.hotel_id, out)


async def correct(
    deps: ReviewDeps, item_id: uuid.UUID, raw_value: str, reason: str, note: str = ""
) -> Resolution:
    """A typed value for an explorer field (validated by its `FieldSpec.value_model`)."""
    tag = reason_tag(reason)
    with deps.engine.begin() as conn:
        _actor(deps, conn)
        v = view(conn, item_id)
        attribute = _open_field_item(v)
        spec = field_of(attribute)
        if not v.correctable:
            raise ReviewError(
                f"{attribute} is computed by the system step: approve it, research again, "
                "or correct the address"
            )
        try:
            value = spec.to_json(raw_value.strip())
        except ValidationError as e:
            msgs = "; ".join(err["msg"] for err in e.errors(include_url=False))
            raise ReviewError(f"invalid {attribute}: {msgs}") from None
        agent_values = [c.value for c in v.claims if c.asserted_by is None]
        stale = _resolve_with_claim(
            deps,
            conn,
            v,
            ReviewStatus.CORRECTED,
            ReviewAction.CORRECT,
            tag,
            note,
            entity_type=spec.entity_type,
            entity_id=v.item.hotel_id,
            value=value,
            text=note.strip() or "Value entered by the reviewer.",
            corrected=value,
            rejected_claim_ids=[c.id for c in v.claims],
            auto_class=classify_human_value(spec, value, agent_values),
        )
    out = _after_value(deps, v.item.hotel_id, attribute, stale, "corrected")
    return await _after_publish(deps, v.item.hotel_id, out)


async def accept_station(
    deps: ReviewDeps, hotel_slug: str, rank: int, reason: str, note: str = ""
) -> Resolution:
    """Accept the 2nd or 3rd closest station of a published hotel: each fact not yet accepted
    is restated from its system claim as the reviewer's own, then the gate runs once. `rank`
    is the station's position by distance."""
    tag = reason_tag(reason)
    if rank not in (2, 3):
        raise ReviewError("rank must be 2 or 3: the closest station has its own review items")
    text = note.strip() or f"Accepted the station ranked {rank} by distance."
    with deps.engine.begin() as conn:
        _actor(deps, conn)
        try:
            hotel = HotelRepo(conn).get_by_slug(hotel_slug)
        except LookupError as e:
            raise ReviewError(str(e)) from None
        if hotel.status is not HotelStatus.PUBLISHED:
            raise ReviewError(f"{hotel_slug} is not published")
        place = NearbyPlaceRepo(conn).station_at(hotel.id, rank)
        if place is None:
            raise ReviewError(f"{hotel_slug} has no station ranked {rank}")
        # every item is resolved before the gate runs: it closes the open ones it does not raise
        added = 0
        for attribute in STATION_FACTS:
            claims = ClaimReader(conn).live_for_entity(EntityType.NEARBY_PLACE, place, attribute)
            if any(c.status is ClaimStatus.ACCEPTED for c in claims):
                continue
            system = [c for c in claims if c.author_role is AgentRole.SYSTEM]
            if not system:
                raise ReviewError(f"no live system claim for {attribute}")
            claim = system[-1]  # the newest
            item_id = ReviewRepo(conn).add(
                hotel.id,
                _WHY.get(claim.status, ReviewReason.LOW_CONFIDENCE),
                claim.id,
                {"attribute": attribute},
            )
            _resolve_with_claim(
                deps,
                conn,
                view(conn, item_id),
                ReviewStatus.APPROVED,
                ReviewAction.APPROVE,
                tag,
                note,
                entity_type=EntityType.NEARBY_PLACE,
                entity_id=place,
                value=claim.value,
                text=text,
                chosen_claim_id=claim.id,
            )
            added += 1
        if not added:
            raise ReviewError(f"the station ranked {rank} is already accepted")
    out = _gate(deps, hotel.id, f"station ranked {rank}", "accepted")
    return await _after_publish(deps, hotel.id, out)


async def research_again(
    deps: ReviewDeps,
    item_id: uuid.UUID,
    note: str,
    urls: Sequence[str] = (),
    *,
    reason: str,
    field_only: bool = True,
) -> Resolution:
    """Save a hint and requeue. Links are fetched now (cached for the scout); refused ones
    are dropped and reported. The item stays open."""
    tag = reason_tag(reason)
    note = _required(note)
    links = [u.strip() for u in urls if u.strip()]
    if len(links) > MAX_LINKS:
        raise ReviewError(f"at most {MAX_LINKS} links")
    for link in links:
        if urlsplit(link).scheme not in ("http", "https"):
            raise ReviewError(f"not an http(s) link: {link}")
    with deps.engine.connect() as conn:
        v = view(conn, item_id)
    attribute = _open_field_item(v)

    kept: list[str] = []
    refused: list[str] = []
    with deps.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as log_conn:
        fetcher = deps.make_fetcher(log_conn)
        try:
            for link in dict.fromkeys(links):
                got = await fetcher.fetch(link, run_id=None)
                if isinstance(got, Snapshot):
                    kept.append(link)
                else:
                    refused.append(f"{link} ({got.reason})")
        finally:
            await fetcher.aclose()

    if field_of(attribute).gathered_by is AgentRole.SYSTEM:
        role = AgentRole.SYSTEM  # the verifier skips system claims; the explorer can't make one
    elif v.claims:
        role = AgentRole.VERIFIER
    else:
        role = AgentRole.EXPLORER
    with deps.engine.begin() as conn:
        HintRepo(conn).add(
            v.item.hotel_id, attribute if field_only else None, note, kept, deps.reviewer_id
        )
        _record(
            deps,
            conn,
            v.item,
            ReviewAction.ADD_HINT,
            tag,
            note,
            rejected_claim_ids=[c.id for c in v.claims],
        )
    task = requeue(deps.engine, v.item.hotel_id, role)
    if task is None:
        msg = (
            f"Hint saved. A {role} task is already queued; it was built before this hint, so "
            "the hint applies from the next task."
        )
    else:
        msg = f"Hint saved; {role} requeued."
        if role is AgentRole.EXPLORER:
            msg += " The explorer re-gathers every explorer field."
        elif role is AgentRole.SYSTEM:
            msg += (
                " It recomputes the field from the current address and reads no hints; to "
                "change its input, correct the address."
            )
    return Resolution(
        message=f"{msg} {RUN_HINT}",
        requeued=role if task is not None else None,
        refused_links=refused,
    )


async def apply_note(
    deps: ReviewDeps, item_id: uuid.UUID, note: str, out: Resolution
) -> Resolution:
    """After an action: facts the reviewer stated in the note become human claims, then the
    gate runs again so they count. `out` is returned unchanged when there is nothing to add
    (no reader, empty note, no facts), so a note can never make an action fail."""
    if deps.llm is None or not note.strip():
        return out
    with deps.engine.connect() as conn:
        item = ReviewRepo(conn).get(item_id)
    read = await note_reader.read_note(
        deps.llm, note, skip={item.attribute} if item.attribute else set()
    )
    with deps.engine.connect() as conn:  # a fact the reviewer already has live is not re-added
        claims = ClaimReader(conn)
        fresh = [
            f
            for f in read.facts
            if not any(
                c.author_role is None and c.value == f.value
                for c in claims.live_for(item.hotel_id, f.attribute)
            )
        ]
    read = read.model_copy(update={"facts": fresh})
    if not read.facts:
        return out
    with deps.engine.begin() as conn:
        _actor(deps, conn)
        for fact in read.facts:
            _human_claim(
                deps,
                conn,
                item.hotel_id,
                fact.attribute,
                EntityType.HOTEL,
                item.hotel_id,
                fact.value,
                f"Stated in the reviewer's note: {fact.quote}",
            )
    names = ", ".join(f.attribute for f in read.facts)
    # an official_url fact promotes its domain: let `_gate` re-score the other hotels too
    gate_as = OFFICIAL_URL if any(f.attribute == OFFICIAL_URL for f in read.facts) else names
    again = _gate(deps, item.hotel_id, gate_as, "read from the note")
    again = await _after_publish(deps, item.hotel_id, again)
    return out.model_copy(
        update={
            "message": f"{out.message} Note read: added {names}. {again.message}",
            "decision": again.decision,
            "failing": again.failing,
            "regated": again.regated,
        }
    )


async def reject_hotel(
    deps: ReviewDeps, item_id: uuid.UUID, reason: str, note: str = ""
) -> Resolution:
    tag = reason_tag(reason)
    text = note.strip() or "Hotel rejected by the reviewer."
    with deps.engine.begin() as conn:
        _actor(deps, conn)
        repo = ReviewRepo(conn)
        item = repo.get(item_id)
        if item.status is not ReviewStatus.OPEN:
            raise ReviewError(f"already resolved ({item.status}) by {item.resolved_by}")
        tasks = TaskRepo(conn)
        if any(t.status is TaskStatus.RUNNING for t in tasks.live_for(item.hotel_id)):
            raise ReviewError("a `hotels run` is working on this hotel: reject after it finishes")
        closed = 0
        closed_ids: list[uuid.UUID] = []
        for other in repo.open_for_hotel(item.hotel_id):
            if repo.resolve(other, ReviewStatus.REJECTED, deps.reviewer_id, text):
                closed += 1
                if other != item.id:
                    closed_ids.append(other)
        dropped = tasks.drop_queued(item.hotel_id)
        HotelRepo(conn).reject(item.hotel_id)
        _record(deps, conn, item, ReviewAction.REJECT_HOTEL, tag, note, closed_item_ids=closed_ids)
    return Resolution(
        message=f"{item.hotel_slug} rejected; {closed} open item(s) closed, "
        f"{dropped} queued task(s) dropped.",
        decision=Decision.REJECTED,
    )


async def retry_task(deps: ReviewDeps, item_id: uuid.UUID) -> Resolution:
    with deps.engine.begin() as conn:
        item = ReviewRepo(conn).get(item_id)
        if item.reason is not ReviewReason.MAX_RETRIES:
            raise ReviewError("only a max_retries item can be retried")
        raw = item.detail.get("agent_role")
        try:
            role = AgentRole(str(raw))
        except ValueError:
            raise ReviewError(f"item names no task role ({raw!r})") from None
        _resolve(conn, item.id, ReviewStatus.APPROVED, deps.reviewer_id, "retried")
        _record(deps, conn, item, ReviewAction.RETRY_TASK, None, "retried")
    task = requeue(deps.engine, item.hotel_id, role)
    state = "requeued" if task is not None else "already queued"
    return Resolution(
        message=f"{role} task {state}. {RUN_HINT}",
        requeued=role if task is not None else None,
    )


async def deactivate_hint(deps: ReviewDeps, hint_id: int, item_id: uuid.UUID) -> Resolution:
    with deps.engine.begin() as conn:
        if not HintRepo(conn).deactivate(hint_id):
            raise ReviewError("no active hint with that id")
        _record(deps, conn, ReviewRepo(conn).get(item_id), ReviewAction.DEACTIVATE_HINT, None, "")
    return Resolution(message="Hint deactivated: later tasks no longer carry it.")


def record_view(deps: ReviewDeps, item: ReviewItemRow) -> None:
    """One audit row per page view of an item (effort: the first view starts the clock).
    Sync: it is not a resolution, the UI calls it from the page route."""
    with deps.engine.begin() as conn:
        AuditRepo(conn).log_view(item.id, item.hotel_id, deps.reviewer_id)


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def reason_tag(raw: str) -> ReasonTag:
    """The reviewer's required why; a missing or unknown tag is refused."""
    try:
        return ReasonTag(raw.strip())
    except ValueError:
        allowed = ", ".join(t.value for t in ReasonTag)
        raise ReviewError(f"a reason is required: one of {allowed}") from None


def _actor(deps: ReviewDeps, conn: Connection) -> None:
    """Claim audit events written in this transaction name the reviewer."""
    set_context(conn, actor=deps.reviewer_id, trace_id=current_trace_id())


def _record(
    deps: ReviewDeps,
    conn: Connection,
    item: ReviewItemRow,
    action: ReviewAction,
    tag: ReasonTag | None,
    note: str,
    *,
    chosen_claim_id: uuid.UUID | None = None,
    human_claim_id: uuid.UUID | None = None,
    human_value: JsonValue = None,
    rejected_claim_ids: Sequence[uuid.UUID] = (),
    auto_class: AutoClass | None = None,
    closed_item_ids: Sequence[uuid.UUID] = (),
) -> None:
    """Append the review event in the caller's transaction."""
    AuditRepo(conn).add_review_event(
        ReviewEvent(
            review_queue_id=item.id,
            hotel_id=item.hotel_id,
            attribute=item.attribute,
            action=action,
            chosen_claim_id=chosen_claim_id,
            human_claim_id=human_claim_id,
            human_value=human_value,
            rejected_claim_ids=list(rejected_claim_ids),
            reason_tag=tag,
            note=note.strip() or None,
            auto_class=auto_class,
            closed_item_ids=list(closed_item_ids),
            actor=deps.reviewer_id,
        )
    )


def _required(note: str) -> str:
    if not note.strip():
        raise ReviewError("a note is required")
    return note.strip()


def _open_field_item(v: ItemView) -> str:
    if v.item.status is not ReviewStatus.OPEN:
        raise ReviewError(f"already resolved ({v.item.status}) by {v.item.resolved_by}")
    if v.item.attribute is None:
        raise ReviewError("this item is about a task, not a field")
    return v.item.attribute


def _resolve(
    conn: Connection,
    item_id: uuid.UUID,
    status: ReviewStatus,
    reviewer: str,
    note: str,
    corrected: JsonValue | None = None,
) -> None:
    if not ReviewRepo(conn).resolve(item_id, status, reviewer, note, corrected):
        raise ReviewError("already resolved")  # raced: the transaction rolls back


def value_line(value: JsonValue) -> str:
    return f"value: {canonical_json(value)}"


def _resolve_with_claim(
    deps: ReviewDeps,
    conn: Connection,
    v: ItemView,
    status: ReviewStatus,
    action: ReviewAction,
    tag: ReasonTag,
    note: str,
    *,
    entity_type: EntityType,
    entity_id: uuid.UUID,
    value: JsonValue,
    text: str,
    corrected: JsonValue | None = None,
    chosen_claim_id: uuid.UUID | None = None,
    rejected_claim_ids: Sequence[uuid.UUID] = (),
    auto_class: AutoClass | None = None,
) -> bool:
    """What approve and correct share, in the caller's transaction: the reviewer's claim, the
    item resolved, the audit event, and a new human address retiring the reviewer's own geo
    and subway facts. True when the system step must re-geocode (the address changed)."""
    item = v.item
    attribute = v.item.attribute or ""
    stale = attribute == ADDRESS and _system_facts_stale(conn, item.hotel_id, value)
    human_id = _human_claim(
        deps, conn, item.hotel_id, attribute, entity_type, entity_id, value, text
    )
    _resolve(conn, item.id, status, deps.reviewer_id, text, corrected)
    _record(
        deps,
        conn,
        item,
        action,
        tag,
        note,
        chosen_claim_id=chosen_claim_id,
        human_claim_id=human_id,
        human_value=value,
        rejected_claim_ids=rejected_claim_ids,
        auto_class=auto_class,
    )
    if stale:
        ClaimWriter(conn).supersede_human(item.hotel_id, SYSTEM_FIELDS)
    return stale


def _after_value(
    deps: ReviewDeps, hotel_id: uuid.UUID, attribute: str, stale: bool, verb: str
) -> Resolution:
    """After the transaction: re-geocode a changed address, else run the gate."""
    if stale:
        return _regeocode(deps, hotel_id, verb)
    return _gate(deps, hotel_id, attribute, verb)


async def _after_publish(deps: ReviewDeps, hotel_id: uuid.UUID, out: Resolution) -> Resolution:
    """What `hotels run` does after publishing, as far as it is free (`passes.PASSES`), for every
    hotel this action published. The paid passes wait for the next run; a failure here is only
    reported, the review stands."""
    slugs = [r.slug for r in out.regated if r.decision is Decision.PUBLISHED]
    if out.decision is Decision.PUBLISHED:
        with deps.engine.connect() as conn:
            slugs.append(HotelRepo(conn).get(hotel_id).slug)
    if deps.after_publish is None or not slugs:
        return out
    hint = "run `hotels run --places-only`"
    try:
        summary = await deps.after_publish(slugs)
    except Exception as e:
        log.error("after_publish_failed", error_type=type(e).__name__)
        return out.model_copy(
            update={"message": f"{out.message} Free steps failed ({type(e).__name__}): {hint}."}
        )
    problems = [n for n in (summary.places_note, summary.airports_note) if n]
    problems += [f"{h.slug}: airport times failed" for h in summary.airports if h.error]
    problems += [f"{slug}: {error}" for slug, error in summary.failed.items()]
    done = f"Not done: {'; '.join(problems)}." if problems else "Places and airport times done."
    later = ", ".join(p.name for p in PASSES if not p.free)
    return out.model_copy(
        update={"message": f"{out.message} {done} Next `hotels run` adds: {later}."}
    )


def _human_claim(
    deps: ReviewDeps,
    conn: Connection,
    hotel_id: uuid.UUID,
    attribute: str,
    entity_type: EntityType,
    entity_id: uuid.UUID,
    value: JsonValue,
    note: str,
) -> uuid.UUID:
    """Snapshot (note + value line) on the reviewer's human source, then `record_claim`."""
    canonical = get_field(entity_type, attribute).to_json(value)
    line = value_line(canonical)
    store = deps.store(conn)
    snap = store.put_human(deps.reviewer_id, f"{note}\n{line}\n")
    out = Recorder.from_session(conn, store.text, deps.settings).record_claim(
        NewClaim(
            hotel_id=hotel_id,
            entity_type=entity_type,
            entity_id=entity_id,
            attribute=attribute,
            value=canonical,
            snapshot_id=snap.id,
            evidence_excerpt=line,
            asserted_by=deps.reviewer_id,
        )
    )
    if isinstance(out, Rejected):
        raise ReviewError(f"claim refused: {out.reason} {out.detail}".strip())
    return out.id


def _system_facts_stale(conn: Connection, hotel_id: uuid.UUID, new_address: JsonValue) -> bool:
    """True when the system step's geo and subway facts do not match the new street address.
    The system step geocodes the address it would pick now (`pick_address`); if the reviewer
    confirms that same address, re-running it would only throw the facts away."""
    claims = ClaimReader(conn)
    if not claims.live_for(hotel_id, "geo"):
        return True  # nothing to keep: the system step has to run
    lines = claims.live_for(hotel_id, ADDRESS)
    used = pick_address(
        [str(c.value) for c in lines if c.author_role is not None],
        human=[str(c.value) for c in lines if c.author_role is None],
    )
    return used is None or normalize_address(used) != normalize_address(str(new_address))


def _regeocode(deps: ReviewDeps, hotel_id: uuid.UUID, verb: str) -> Resolution:
    """Requeue the system step for a human address. No inline gate: it would judge the
    hotel without geo and subway; the gate runs after the system step."""
    task = requeue(deps.engine, hotel_id, AgentRole.SYSTEM)
    queued = "requeued" if task is not None else "already queued"
    return Resolution(
        message=f"{ADDRESS} {verb}. The system step ({queued}) geocodes it, then the gate "
        f"runs. {RUN_HINT}",
        requeued=AgentRole.SYSTEM if task is not None else None,
    )


def _gate(deps: ReviewDeps, hotel_id: uuid.UUID, attribute: str, verb: str) -> Resolution:
    """Run the gate for the hotel. `attribute` only words the message, except `official_url`:
    a promoted domain re-scores the other hotels citing it."""
    result = gate.evaluate(hotel_id, deps.gate_deps())
    failing = f" Still failing: {', '.join(result.failing)}." if result.failing else ""
    regated = _regate_others(deps, hotel_id, result.promoted) if attribute == OFFICIAL_URL else []
    also = (
        f" Domain {result.promoted} promoted; gate re-run for "
        + ", ".join(f"{r.slug} ({r.decision})" for r in regated)
        + "."
        if regated
        else ""
    )
    return Resolution(
        message=f"{attribute} {verb}. Gate: {result.decision}.{failing}{also}",
        decision=result.decision,
        failing=result.failing,
        regated=regated,
    )


def _regate_others(deps: ReviewDeps, hotel_id: uuid.UUID, domain: str | None) -> list[Regated]:
    """Promotion is global: the other hotels citing the promoted domain are re-scored now
    (pure code, like `_gate`), so a fact that passes at tier 1 is accepted and its item closed."""
    if domain is None:
        return []
    with deps.engine.connect() as conn:
        others = HotelRepo(conn).with_evidence_on(domain, excluding=hotel_id)
    return [
        Regated(slug=h.slug, decision=gate.evaluate(h.id, deps.gate_deps()).decision)
        for h in others
    ]
