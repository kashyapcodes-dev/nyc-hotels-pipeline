"""Evidence repositories: sources, snapshots, claims and verifications (the `evidence` schema).

Each repository takes an open SQLAlchemy Connection; the caller owns the transaction.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any, Protocol

from pydantic import JsonValue, ValidationError
from sqlalchemy import (
    Connection,
    RowMapping,
    Text,
    and_,
    cast,
    func,
    or_,
    select,
    text,
    type_coerce,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB, insert

from nychotels.domain.base import FrozenModel
from nychotels.domain.fields import get_field
from nychotels.domain.models import (
    SYSTEM_CLASS,
    AgentRole,
    ClaimStatus,
    EntityType,
    NewClaim,
    SourceType,
    Verdict,
)
from nychotels.domain.text import excerpt_in_text
from nychotels.store.claim_query import LIVE, check_query, claim_query
from nychotels.store.models import (
    AgentRun,
    Claim,
    RoomType,
    Snapshot,
    Source,
    Verification,
)

_ROOM_NAME = (
    select(RoomType.name).where(RoomType.id == Claim.entity_id).scalar_subquery()
)  # NULL for hotel and place claims


class SourceRow(FrozenModel):
    id: int
    url: str
    domain: str
    source_type: SourceType
    trust_tier: int


class SnapshotRow(FrozenModel):
    """A snapshot joined with its source."""

    id: int
    source: SourceRow
    retrieved_at: datetime
    http_status: int | None
    content_hash: str | None
    storage_uri: str | None
    robots_allowed: bool | None
    fetched_by_run_id: uuid.UUID | None


_SOURCE_COLS = (Source.id, Source.url, Source.domain, Source.source_type, Source.trust_tier)
_SNAPSHOT_COLS = (
    Snapshot.id.label("snapshot_id"),
    Snapshot.retrieved_at,
    Snapshot.http_status,
    Snapshot.content_hash,
    Snapshot.storage_uri,
    Snapshot.robots_allowed,
    Snapshot.fetched_by_run_id,
    *_SOURCE_COLS,
)


class SourceRepo:
    """evidence.sources. Tiers are decided by the caller (sources/snapshots.py) from config."""

    def __init__(self, conn: Connection) -> None:
        self.conn = conn

    def get_by_url(self, url: str) -> SourceRow | None:
        row = self.conn.execute(select(*_SOURCE_COLS).where(Source.url == url)).one_or_none()
        return None if row is None else SourceRow.model_validate(row._mapping)

    def add(self, url: str, domain: str, source_type: SourceType, trust_tier: int) -> SourceRow:
        new_id = self.conn.execute(
            insert(Source)
            .values(url=url, domain=domain, source_type=source_type, trust_tier=trust_tier)
            .returning(Source.id)
        ).scalar_one()
        return SourceRow(
            id=new_id, url=url, domain=domain, source_type=source_type, trust_tier=trust_tier
        )

    def is_promoted_official(self, domain: str) -> bool:
        """True when some source of this domain is a tier-1 official site."""
        found = self.conn.execute(
            select(Source.id)
            .where(
                Source.domain == domain,
                Source.trust_tier == 1,
                Source.source_type == SourceType.OFFICIAL_SITE,
            )
            .limit(1)
        ).scalar_one_or_none()
        return found is not None


class SnapshotRepo:
    def __init__(self, conn: Connection) -> None:
        self.conn = conn

    def add(
        self,
        source_id: int,
        *,
        http_status: int | None,
        content_hash: str,
        storage_uri: str,
        robots_allowed: bool | None,
        fetched_by_run_id: uuid.UUID | None,
    ) -> SnapshotRow:
        new_id = self.conn.execute(
            insert(Snapshot)
            .values(
                source_id=source_id,
                http_status=http_status,
                content_hash=content_hash,
                storage_uri=storage_uri,
                robots_allowed=robots_allowed,
                fetched_by_run_id=fetched_by_run_id,
            )
            .returning(Snapshot.id)
        ).scalar_one()
        return self.get(new_id)

    def get(self, snapshot_id: int) -> SnapshotRow:
        row = self.conn.execute(_SNAPSHOT_JOIN.where(Snapshot.id == snapshot_id)).one_or_none()
        if row is None:
            raise LookupError(f"snapshot {snapshot_id} not found")
        return _snapshot_row(row._mapping)

    def latest(self, url: str, max_age: timedelta | None = None) -> SnapshotRow | None:
        """Newest snapshot of `url` with a stored body (retrieved within `max_age` if given)."""
        query = _SNAPSHOT_JOIN.where(Source.url == url, Snapshot.storage_uri.is_not(None))
        if max_age is not None:
            query = query.where(Snapshot.retrieved_at > func.now() - max_age)
        row = self.conn.execute(
            query.order_by(Snapshot.retrieved_at.desc(), Snapshot.id.desc()).limit(1)
        ).one_or_none()
        return None if row is None else _snapshot_row(row._mapping)

    def latest_like(self, prefix: str, suffix: str = "") -> SnapshotRow | None:
        """Newest snapshot whose URL starts with `prefix` and ends with `suffix` (a download
        whose URL carries a date, e.g. the DOHMH extract's cutoff; spec 15)."""
        esc = str.maketrans({"\\": "\\\\", "%": "\\%", "_": "\\_"})
        pattern = prefix.translate(esc) + "%" + suffix.translate(esc)
        row = self.conn.execute(
            _SNAPSHOT_JOIN.where(
                Source.url.like(pattern, escape="\\"), Snapshot.storage_uri.is_not(None)
            )
            .order_by(Snapshot.retrieved_at.desc(), Snapshot.id.desc())
            .limit(1)
        ).one_or_none()
        return None if row is None else _snapshot_row(row._mapping)


_SNAPSHOT_JOIN = select(*_SNAPSHOT_COLS).join(Source, Source.id == Snapshot.source_id)


def _snapshot_row(m: RowMapping) -> SnapshotRow:
    return SnapshotRow(
        id=m["snapshot_id"],
        source=SourceRow.model_validate(dict(m)),
        retrieved_at=m["retrieved_at"],
        http_status=m["http_status"],
        content_hash=m["content_hash"].strip() if m["content_hash"] else None,
        storage_uri=m["storage_uri"],
        robots_allowed=m["robots_allowed"],
        fetched_by_run_id=m["fetched_by_run_id"],
    )


class SnapshotText(Protocol):
    """Returns the stored text of a snapshot (injected; spec 03 provides the real one)."""

    def __call__(self, snapshot_id: int) -> str: ...


class ClaimRejectedError(ValueError):
    """The claim fails validation or provenance and was not written."""


class ClaimRef(FrozenModel):
    id: uuid.UUID
    created: bool


class ClaimRow(FrozenModel):
    """A stored claim with what verification needs: its evidence domain and author role."""

    id: uuid.UUID
    hotel_id: uuid.UUID
    entity_type: EntityType
    entity_id: uuid.UUID
    attribute: str
    value: JsonValue
    snapshot_id: int
    domain: str
    author_role: AgentRole | None  # None for a human claim
    evidence_excerpt: str
    created_at: datetime
    status: ClaimStatus = ClaimStatus.PENDING


class ClaimReader:
    """Reads of evidence.claims (no snapshot text needed)."""

    def __init__(self, conn: Connection) -> None:
        self.conn = conn

    def get(self, claim_id: uuid.UUID) -> ClaimRow:
        rows = self._select(Claim.id == claim_id)
        if not rows:
            raise LookupError(f"claim {claim_id} not found")
        return rows[0]

    def live_for(self, hotel_id: uuid.UUID, attribute: str) -> list[ClaimRow]:
        """Claims on one hotel attribute that are not rejected or superseded, oldest first."""
        return self._select(
            Claim.hotel_id == hotel_id,
            Claim.entity_type == EntityType.HOTEL,
            Claim.attribute == attribute,
            LIVE,
        )

    def live_for_hotel(self, hotel_id: uuid.UUID) -> list[ClaimRow]:
        """Every live claim on a hotel and its places, oldest first."""
        return self._select(Claim.hotel_id == hotel_id, LIVE)

    def live_for_entity(
        self, entity_type: EntityType, entity_id: uuid.UUID, attribute: str
    ) -> list[ClaimRow]:
        """Claims on one attribute of one entity that are not rejected or superseded."""
        return self._select(
            Claim.entity_type == entity_type,
            Claim.entity_id == entity_id,
            Claim.attribute == attribute,
            LIVE,
        )

    def to_verify(self, hotel_id: uuid.UUID, *, recheck: bool) -> list[ClaimRow]:
        """Agent claims a verifier owes a check (never system-class or human ones), oldest
        first. Default: pending with no verification row (as `v_queue_verification`).
        `recheck`: every live claim not yet accepted, checked or not."""
        where: list[Any] = [
            Claim.hotel_id == hotel_id,
            AgentRun.agent_role.not_in(sorted(SYSTEM_CLASS)),
            Claim.status.not_in(["accepted", "rejected", "superseded"]),
        ]
        if not recheck:
            checked = select(Verification.id).where(Verification.claim_id == Claim.id)
            where += [Claim.status == "pending", ~checked.exists()]
        return self._select(*where)

    def by_ids(self, hotel_id: uuid.UUID, claim_ids: Sequence[uuid.UUID]) -> list[ClaimRow]:
        """These claims of one hotel if still accepted (a refresh recheck, spec 13)."""
        return self._select(
            Claim.hotel_id == hotel_id,
            Claim.id.in_(list(claim_ids)),
            Claim.status == ClaimStatus.ACCEPTED,
        )

    def accepted_expiry(
        self, entity_type: EntityType, entity_id: uuid.UUID, attribute: str
    ) -> datetime | None:
        """`expires_at` of the field's accepted claim, None when nothing is accepted."""
        return self.conn.execute(
            text(
                "SELECT expires_at FROM evidence.claims WHERE entity_type = CAST(:e AS"
                " evidence.entity_type) AND entity_id = :i AND attribute = :a"
                " AND status = 'accepted'"
            ),
            {"e": entity_type.value, "i": entity_id, "a": attribute},
        ).scalar_one_or_none()

    def _select(self, *where: Any) -> list[ClaimRow]:
        query = (
            claim_query(
                Claim.id,
                Claim.hotel_id,
                Claim.entity_type,
                Claim.entity_id,
                Claim.attribute,
                Claim.value,
                Claim.snapshot_id,
                Source.domain,
                AgentRun.agent_role.label("author_role"),
                Claim.evidence_excerpt,
                Claim.created_at,
                Claim.status,
            )
            .where(*where)
            # one transaction's claims share created_at: the rest keeps prompts identical
            # between a live run and its replay (ids are random)
            .order_by(
                Claim.created_at,
                Claim.attribute,
                Source.url,
                cast(Claim.value, Text),
                _ROOM_NAME,  # same value on two rooms (e.g. "king"): the room, not the id
                Claim.id,
            )
        )
        return [ClaimRow.model_validate(r._mapping) for r in self.conn.execute(query)]


class ClaimWriter(ClaimReader):
    """Status changes on existing claims (supersede, age). Adding a claim needs `ClaimRepo`."""

    def force_expire(self, attributes: Sequence[str], hotel_id: uuid.UUID | None) -> int:
        """Test-only aging (`hotels refresh --force-expire`, spec 13): move these accepted
        claims into the refresh window (`expires_at` = now + 1 day, `observed_at` back by
        their TTL minus one day) and their verifications no later than that observation, so
        the gate's TTL clock really is that old. Writes no status and no projected column."""
        aged = list(
            self.conn.execute(
                text(
                    "UPDATE evidence.claims c"
                    " SET observed_at = now() - (fp.ttl_days - 1) * interval '1 day',"
                    "     expires_at = now() + interval '1 day'"
                    " FROM evidence.field_policies fp"
                    " WHERE fp.entity_type = c.entity_type AND fp.attribute = c.attribute"
                    " AND c.status = 'accepted' AND c.attribute = ANY(:attrs)"
                    " AND (CAST(:h AS uuid) IS NULL OR c.hotel_id = CAST(:h AS uuid))"
                    " RETURNING c.id"
                ),
                {"attrs": list(attributes), "h": hotel_id},
            ).scalars()
        )
        if aged:
            self.conn.execute(
                text(
                    "UPDATE evidence.verifications v SET created_at = least(v.created_at,"
                    " c.observed_at) FROM evidence.claims c"
                    " WHERE c.id = v.claim_id AND c.id = ANY(:ids)"
                ),
                {"ids": aged},
            )
        return len(aged)

    def supersede_for_role(self, hotel_id: uuid.UUID, role: AgentRole) -> int:
        """Retire a role's live claims before that role runs again (`requeue`)."""
        runs = select(AgentRun.id).where(AgentRun.agent_role == role)
        return self.conn.execute(
            update(Claim)
            .where(
                Claim.hotel_id == hotel_id,
                Claim.agent_run_id.in_(runs),
                LIVE,
            )
            .values(status=ClaimStatus.SUPERSEDED)
        ).rowcount

    def supersede_entities(self, entity_ids: Sequence[uuid.UUID]) -> int:
        """Retire every live claim on these entities (a place that left the selection, spec 15)."""
        if not entity_ids:
            return 0
        return self.conn.execute(
            update(Claim)
            .where(
                Claim.entity_id.in_(list(entity_ids)),
                LIVE,
            )
            .values(status=ClaimStatus.SUPERSEDED)
        ).rowcount

    def supersede_human(self, hotel_id: uuid.UUID, fields: Sequence[tuple[EntityType, str]]) -> int:
        """Retire live human claims on these fields (a new human address makes the
        reviewer's own geo and subway facts stale)."""
        if not fields:
            return 0
        return self.conn.execute(
            update(Claim)
            .where(
                Claim.hotel_id == hotel_id,
                Claim.asserted_by.is_not(None),
                or_(*(and_(Claim.entity_type == e, Claim.attribute == a) for e, a in fields)),
                LIVE,
            )
            .values(status=ClaimStatus.SUPERSEDED)
        ).rowcount


class ClaimRepo(ClaimWriter):
    """Everything on claims, including `add`, which checks provenance against snapshot text."""

    def __init__(self, conn: Connection, snapshot_text: SnapshotText) -> None:
        super().__init__(conn)
        self.snapshot_text = snapshot_text

    def add(self, claim: NewClaim) -> ClaimRef:
        """Write a claim after checking its field, value and provenance.

        Rejects (ClaimRejectedError) an unknown field, an invalid value, or an excerpt
        that does not appear in the snapshot text. Returns the existing claim, without
        writing, for an identical (entity, attribute, value, snapshot, author role).
        """
        try:
            spec = get_field(claim.entity_type, claim.attribute)
            value = spec.to_json(claim.value)
        except (KeyError, ValidationError) as e:
            raise ClaimRejectedError(
                f"invalid claim {claim.entity_type}.{claim.attribute}: {e}"
            ) from e
        if not excerpt_in_text(
            claim.attribute, claim.evidence_excerpt, self.snapshot_text(claim.snapshot_id)
        ):
            raise ClaimRejectedError(
                f"excerpt not found in snapshot {claim.snapshot_id} "
                f"for {claim.entity_type}.{claim.attribute}"
            )

        role = self._author_role(claim)
        same = select(Claim.id).where(
            Claim.entity_type == claim.entity_type,
            Claim.entity_id == claim.entity_id,
            Claim.attribute == claim.attribute,
            Claim.value == type_coerce(value, JSONB),
            Claim.snapshot_id == claim.snapshot_id,
            # a retired claim is not a duplicate: a rerun must be able to make it live again
            Claim.status != ClaimStatus.SUPERSEDED,
        )
        if role is None:
            same = same.where(Claim.asserted_by.is_not(None))
        else:
            same = same.join(AgentRun, AgentRun.id == Claim.agent_run_id).where(
                AgentRun.agent_role == role
            )
        existing = self.conn.execute(same.limit(1)).scalar_one_or_none()
        if existing is not None:
            return ClaimRef(id=existing, created=False)

        new_id = self.conn.execute(
            insert(Claim)
            .values(
                hotel_id=claim.hotel_id,
                entity_type=claim.entity_type,
                entity_id=claim.entity_id,
                attribute=claim.attribute,
                value=value,
                snapshot_id=claim.snapshot_id,
                agent_run_id=claim.agent_run_id,
                asserted_by=claim.asserted_by,
                evidence_excerpt=claim.evidence_excerpt,
            )
            .returning(Claim.id)
        ).scalar_one()
        return ClaimRef(id=new_id, created=True)

    def _author_role(self, claim: NewClaim) -> AgentRole | None:
        if claim.agent_run_id is None:
            return None
        role = self.conn.execute(
            select(AgentRun.agent_role).where(AgentRun.id == claim.agent_run_id)
        ).scalar_one_or_none()
        if role is None:
            raise ClaimRejectedError(f"unknown agent run {claim.agent_run_id}")
        return role


class NewVerification(FrozenModel):
    """One verification row. The verdict is decided by evidence/record.py, never a model."""

    claim_id: uuid.UUID
    agent_run_id: uuid.UUID
    verdict: Verdict
    evidence_snapshot_id: int | None
    observed_value: JsonValue | None
    evidence_excerpt: str | None
    confidence: float
    rationale: str


class CheckRow(FrozenModel):
    claim_id: uuid.UUID
    verdict: Verdict
    domain: str | None
    trust_tier: int | None


class VerificationRepo:
    """evidence.verifications. The `verifications_independent` trigger enforces role and
    different-domain rules; a violation raises from the database."""

    def __init__(self, conn: Connection) -> None:
        self.conn = conn

    def add(self, v: NewVerification) -> uuid.UUID:
        values = v.model_dump()
        if v.observed_value is not None:
            values["observed_value"] = type_coerce(v.observed_value, JSONB)
        return self.conn.execute(
            insert(Verification).values(**values).returning(Verification.id)
        ).scalar_one()

    def for_runs(self, run_ids: Sequence[uuid.UUID]) -> list[CheckRow]:
        """Verdicts written by these runs, with the evidence domain (no excerpts)."""
        query = (
            check_query(
                Verification.claim_id, Verification.verdict, Source.domain, Source.trust_tier
            )
            .where(Verification.agent_run_id.in_(run_ids))
            .order_by(Verification.claim_id, Source.domain)
        )
        return [CheckRow.model_validate(r._mapping) for r in self.conn.execute(query)]
