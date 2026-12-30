"""Summary repository: accepted claims in, summary statements and citations out (spec 09).

Each repository takes an open SQLAlchemy Connection; the caller owns the transaction.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import JsonValue
from sqlalchemy import (
    Connection,
    func,
    or_,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import insert

from nychotels.domain.base import FrozenModel
from nychotels.domain.models import (
    ClaimStatus,
    EntityType,
    SummaryStatus,
)
from nychotels.store.models import (
    Claim,
    HotelSummary,
    Neighborhood,
    Snapshot,
    Source,
    StatementCitation,
    SummaryStatement,
    closest_station,
)


class AcceptedClaim(FrozenModel):
    claim_id: uuid.UUID
    entity_type: EntityType
    entity_id: uuid.UUID
    attribute: str
    value: JsonValue


class NewStatement(FrozenModel):
    section: str
    text: str
    claim_ids: list[uuid.UUID]
    editorial: list[tuple[int, str]]  # (snapshot id, private excerpt)


class NewSummary(FrozenModel):
    hotel_id: uuid.UUID
    template_version: str
    grounding_score: float | None
    agent_run_id: uuid.UUID
    statements: list[NewStatement]


class StatementDetail(FrozenModel):
    position: int
    section: str
    text: str
    claim_attributes: list[str]  # accepted facts it cites
    editorial: list[tuple[str, int]]  # (domain, trust tier) of each cited page


class SummaryDetail(FrozenModel):
    version: int
    template_version: str
    grounding_score: float | None
    created_at: datetime
    statements: list[StatementDetail]


class SummaryRepo:
    """Reads the accepted facts a summary may cite; writes summaries (never hotel columns:
    the gate is the only publisher of hotels)."""

    def __init__(self, conn: Connection) -> None:
        self.conn = conn

    def accepted_claims(self, hotel_id: uuid.UUID) -> list[AcceptedClaim]:
        rows = self.conn.execute(
            select(
                Claim.id.label("claim_id"),
                Claim.entity_type,
                Claim.entity_id,
                Claim.attribute,
                Claim.value,
            )
            .where(
                Claim.hotel_id == hotel_id,
                Claim.status == ClaimStatus.ACCEPTED,
                # the only place a summary describes is the closest subway station
                or_(
                    Claim.entity_type != EntityType.NEARBY_PLACE,
                    Claim.entity_id.in_(
                        select(closest_station.c.place_id).where(
                            closest_station.c.hotel_id == hotel_id
                        )
                    ),
                ),
            )
            .order_by(Claim.attribute, Claim.created_at, Claim.id)
        )
        return [AcceptedClaim.model_validate(r._mapping) for r in rows]

    def neighborhood_name(self, neighborhood_id: int) -> str | None:
        return self.conn.execute(
            select(Neighborhood.name).where(Neighborhood.id == neighborhood_id)
        ).scalar_one_or_none()

    def publish(self, new: NewSummary) -> uuid.UUID:
        """Retire the previous published summary and store this one as the published
        version, in the caller's transaction (so a draft is never visible)."""
        last = self.conn.execute(
            select(func.max(HotelSummary.version)).where(HotelSummary.hotel_id == new.hotel_id)
        ).scalar_one()
        self.conn.execute(
            update(HotelSummary)
            .where(HotelSummary.hotel_id == new.hotel_id, HotelSummary.status == "published")
            .values(status=SummaryStatus.SUPERSEDED)
        )
        body = "\n".join(f"- {s.text}" for s in new.statements)
        summary_id = self.conn.execute(
            insert(HotelSummary)
            .values(
                hotel_id=new.hotel_id,
                version=(last or 0) + 1,
                status=SummaryStatus.PUBLISHED,
                template_version=new.template_version,
                headline=None,
                body_md=body,
                grounding_score=new.grounding_score,
                agent_run_id=new.agent_run_id,
                published_at=func.now(),
            )
            .returning(HotelSummary.id)
        ).scalar_one()
        for position, st in enumerate(new.statements, start=1):
            statement_id = self.conn.execute(
                insert(SummaryStatement)
                .values(summary_id=summary_id, position=position, section=st.section, text=st.text)
                .returning(SummaryStatement.id)
            ).scalar_one()
            for claim_id in st.claim_ids:
                self.conn.execute(
                    insert(StatementCitation).values(statement_id=statement_id, claim_id=claim_id)
                )
            for snapshot_id, excerpt in st.editorial:
                self.conn.execute(
                    insert(StatementCitation).values(
                        statement_id=statement_id, snapshot_id=snapshot_id, excerpt=excerpt
                    )
                )
        return summary_id

    def published(self, hotel_id: uuid.UUID) -> SummaryDetail | None:
        head = self.conn.execute(
            select(
                HotelSummary.id,
                HotelSummary.version,
                HotelSummary.template_version,
                HotelSummary.grounding_score,
                HotelSummary.created_at,
            ).where(HotelSummary.hotel_id == hotel_id, HotelSummary.status == "published")
        ).one_or_none()
        if head is None:
            return None
        statements: list[StatementDetail] = []
        rows = self.conn.execute(
            select(
                SummaryStatement.id,
                SummaryStatement.position,
                SummaryStatement.section,
                SummaryStatement.text,
            )
            .where(SummaryStatement.summary_id == head.id)
            .order_by(SummaryStatement.position)
        ).all()
        for r in rows:
            facts = self.conn.execute(
                select(Claim.attribute)
                .join(StatementCitation, StatementCitation.claim_id == Claim.id)
                .where(StatementCitation.statement_id == r.id)
                .order_by(Claim.attribute)
            ).scalars()
            pages = self.conn.execute(
                select(Source.domain, Source.trust_tier)
                .join(Snapshot, Snapshot.source_id == Source.id)
                .join(StatementCitation, StatementCitation.snapshot_id == Snapshot.id)
                .where(StatementCitation.statement_id == r.id)
                .order_by(Source.domain)
            ).all()
            statements.append(
                StatementDetail(
                    position=r.position,
                    section=r.section,
                    text=r.text,
                    claim_attributes=list(facts),
                    editorial=[(p.domain, p.trust_tier) for p in pages],
                )
            )
        return SummaryDetail(
            version=head.version,
            template_version=head.template_version,
            grounding_score=None if head.grounding_score is None else float(head.grounding_score),
            created_at=head.created_at,
            statements=statements,
        )
