"""Shared query pieces for claims and their checks, so the joins and the live filter exist once.

`claim_query(*columns)` is a claim joined to its snapshot, source and (optional) authoring run;
`check_query(*columns)` is a verification with its optional evidence snapshot and source. Callers
add their own columns, extra joins, `where` and `order_by`. `LIVE` is the filter for claims that
are neither rejected nor superseded.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import Select, select

from nychotels.domain.models import ClaimStatus
from nychotels.store.models import AgentRun, Claim, Snapshot, Source, Verification

LIVE = Claim.status.not_in([ClaimStatus.REJECTED, ClaimStatus.SUPERSEDED])


def claim_query(*columns: Any) -> Select[*tuple[Any, ...]]:
    """`select(*columns)` from claims joined to snapshot, source and the authoring run (outer)."""
    return (
        select(*columns)
        .join(Snapshot, Snapshot.id == Claim.snapshot_id)
        .join(Source, Source.id == Snapshot.source_id)
        .outerjoin(AgentRun, AgentRun.id == Claim.agent_run_id)
    )


def check_query(*columns: Any) -> Select[*tuple[Any, ...]]:
    """`select(*columns)` from verifications with the evidence snapshot and source (outer)."""
    return (
        select(*columns)
        .select_from(Verification)
        .outerjoin(Snapshot, Snapshot.id == Verification.evidence_snapshot_id)
        .outerjoin(Source, Source.id == Snapshot.source_id)
    )
