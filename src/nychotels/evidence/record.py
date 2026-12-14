"""The only path to `evidence.claims` and `evidence.verifications` (architecture §6).

Pipeline code (role runners) calls it; agents never do. Callers pass what was seen; every
check and every verdict is decided here:

`record_claim(NewClaim) -> ClaimRef | Rejected`
  1. the field is known and the value parses (`domain.fields`);
  2. the author fits: an agent run of the field's `gathered_by` role, or a human;
  3. the quote is long enough, appears literally in the snapshot text (whitespace-
     normalized) and contains the value's key token (the field's `quote_check`).
  Rejections are returned, never raised, and counted by the caller.

`record_check(claim_id, run_id, observed, quote, snapshot_id, rationale) -> Verdict`
  Writes exactly one verification row. Evidence must come from a different domain than the
  claim and pass the same quote checks for `observed`; otherwise the row is `insufficient`.
  Then the field's comparator decides: match -> `supports`, mismatch -> `contradicts`.
  `verifications.confidence` is the tier value of the evidence alone (0 for insufficient).
  Role rules (system claims by system runs, all others by verifier runs) are enforced by
  the `verifications_independent` trigger; a violation raises.

Key tokens (what a supporting quote must contain) live on each `FieldSpec` as `quote_check`
(`domain/quotes.py`); `QuoteValidator` (`evidence/quote_validator.py`) applies them. A brand
value is first resolved to its `core.brands` row (an unknown brand is rejected at write and is
`insufficient` as evidence), so the comparator compares canonical names.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Self

from pydantic import BaseModel, ConfigDict, JsonValue, ValidationError
from sqlalchemy import Connection

from nychotels.domain.fees import shape_of
from nychotels.domain.fields import UnknownFieldError, get_field
from nychotels.domain.models import EntityType, NewClaim, PlaceKind, Verdict
from nychotels.domain.quotes import QuoteContext
from nychotels.evidence.quote_validator import MIN_QUOTE_CHARS, QuoteValidator, RejectReason
from nychotels.settings import ScoringSettings, Settings
from nychotels.store.catalog_repo import BrandRepo
from nychotels.store.evidence_repo import (
    ClaimRef,
    ClaimRejectedError,
    ClaimRepo,
    NewVerification,
    SnapshotRepo,
    SnapshotText,
    VerificationRepo,
)
from nychotels.store.hotel_repo import NearbyPlaceRepo, RoomTypeRepo
from nychotels.store.pipeline_repo import AgentRunRepo

__all__ = ["MIN_QUOTE_CHARS", "Recorder", "RejectReason", "Rejected"]


class Rejected(BaseModel):
    """A claim that was not written, and why. Small typed data; never page text."""

    model_config = ConfigDict(frozen=True)

    attribute: str
    reason: RejectReason
    detail: str = ""


@dataclass(frozen=True)
class Recorder:
    """Bound to one open Connection (the caller owns the transaction)."""

    conn: Connection
    snapshot_text: SnapshotText
    scoring: ScoringSettings
    _claims: ClaimRepo = field(init=False, repr=False)
    _verifications: VerificationRepo = field(init=False, repr=False)
    _snapshots: SnapshotRepo = field(init=False, repr=False)
    _runs: AgentRunRepo = field(init=False, repr=False)
    _brands: BrandRepo = field(init=False, repr=False)
    _validator: QuoteValidator = field(init=False, repr=False)

    def __post_init__(self) -> None:  # derived collaborators, built once from the fields
        for name, value in {
            "_claims": ClaimRepo(self.conn, self.snapshot_text),
            "_verifications": VerificationRepo(self.conn),
            "_snapshots": SnapshotRepo(self.conn),
            "_runs": AgentRunRepo(self.conn),
            "_brands": BrandRepo(self.conn),
            "_validator": QuoteValidator(self.snapshot_text),
        }.items():
            object.__setattr__(self, name, value)

    @classmethod
    def from_session(
        cls, conn: Connection, snapshot_text: SnapshotText, settings: Settings
    ) -> Self:
        """The recorder for one pipeline session: its connection, snapshot reader and settings."""
        return cls(conn, snapshot_text, settings.scoring)

    # ------------------------------------------------------------------ claims
    def record_claim(self, claim: NewClaim) -> ClaimRef | Rejected:
        attr = claim.attribute
        labels: list[str] | None = None
        if _is_brand(claim.entity_type, attr):
            resolved = self._brand(claim.value)
            if resolved is None:
                return Rejected(attribute=attr, reason="unknown_brand", detail=str(claim.value))
            claim, labels = claim.model_copy(update={"value": resolved[0]}), resolved[1]
        try:
            spec = get_field(claim.entity_type, attr)
            value = spec.parse(claim.value)
        except UnknownFieldError:
            return Rejected(attribute=attr, reason="unknown_field")
        except ValidationError as e:
            shape = next((s for err in e.errors() if (s := shape_of(err["msg"]))), None)
            if shape is not None:  # a fee shape the model does not hold (spec 17)
                return Rejected(attribute=attr, reason="unsupported_fee_shape", detail=shape)
            return Rejected(attribute=attr, reason="invalid_value", detail=_short(e))
        if claim.agent_run_id is not None:
            role = self._runs.role(claim.agent_run_id)
            if role is not spec.gathered_by and role not in spec.co_authors:
                detail = f"{attr} is gathered by {spec.gathered_by}, not {role}"
                return Rejected(attribute=attr, reason="wrong_author", detail=detail)
        problem = self._validator.problem(
            spec,
            value,
            claim.evidence_excerpt,
            claim.snapshot_id,
            self._context(spec.entity_type, claim.entity_id, labels),
            human=claim.asserted_by is not None,
        )
        if problem is not None:
            return Rejected(attribute=attr, reason=problem)
        try:
            return self._claims.add(claim)
        except ClaimRejectedError as e:  # the repository repeats the provenance check
            return Rejected(attribute=attr, reason="quote_not_in_snapshot", detail=str(e))

    # ----------------------------------------------------------- verifications
    def record_check(
        self,
        claim_id: uuid.UUID,
        run_id: uuid.UUID,
        observed: JsonValue | None,
        quote: str | None,
        snapshot_id: int | None,
        rationale: str,
    ) -> Verdict:
        claim = self._claims.get(claim_id)
        spec = get_field(claim.entity_type, claim.attribute)
        row = NewVerification(
            claim_id=claim_id,
            agent_run_id=run_id,
            verdict=Verdict.INSUFFICIENT,
            evidence_snapshot_id=None,
            observed_value=None,
            evidence_excerpt=None,
            confidence=0.0,
            rationale=rationale,
        )

        def insufficient(why: str) -> Verdict:
            note = f"{rationale} [insufficient: {why}]"
            self._verifications.add(row.model_copy(update={"rationale": note}))
            return Verdict.INSUFFICIENT

        if observed is None or quote is None or snapshot_id is None:
            return insufficient("nothing observed")
        evidence = self._snapshots.get(snapshot_id)
        if evidence.source.domain == claim.domain:
            return insufficient(f"evidence is on the claim's own domain {claim.domain}")
        row = row.model_copy(update={"evidence_snapshot_id": snapshot_id})
        labels: list[str] | None = None
        if _is_brand(spec.entity_type, spec.attribute):
            resolved = self._brand(observed)
            if resolved is None:
                return insufficient("observed brand is not in the brand catalogue")
            observed, labels = resolved
        try:
            parsed = spec.parse(observed)
        except ValidationError:
            return insufficient("observed value does not parse")
        problem = self._validator.problem(
            spec,
            parsed,
            quote,
            snapshot_id,
            self._context(spec.entity_type, claim.entity_id, labels),
        )
        if problem is not None:
            return insufficient(problem)

        verdict = Verdict.SUPPORTS if spec.matches(claim.value, observed) else Verdict.CONTRADICTS
        tier = evidence.source.trust_tier
        self._verifications.add(
            row.model_copy(
                update={
                    "verdict": verdict,
                    "observed_value": spec.to_json(observed),
                    "evidence_excerpt": quote,
                    "confidence": self.scoring.tier_confidence[tier],
                }
            )
        )
        return verdict

    # ----------------------------------------------------------------- helpers
    def _context(
        self, entity_type: EntityType, entity_id: uuid.UUID, labels: list[str] | None
    ) -> QuoteContext:
        """What a quote check needs to know about the entity: a place's name and kind, a room's
        name (bed words skip the room's own name), a resolved brand's labels."""
        kind: PlaceKind | None = None
        name: str | None = None
        if entity_type is EntityType.NEARBY_PLACE:
            kind, name = NearbyPlaceRepo(self.conn).identity(entity_id)
        elif entity_type is EntityType.ROOM_TYPE:
            kind, name = RoomTypeRepo(self.conn).identity(entity_id)
        return QuoteContext(place_name=name, place_kind=kind, labels=labels)

    def _brand(self, seen: JsonValue) -> tuple[str, list[str]] | None:
        """The `core.brands` row a seen brand string names: (canonical name, its labels)."""
        if not isinstance(seen, str):
            return None
        catalog = self._brands.catalog()
        name = catalog.resolve(seen)
        return None if name is None else (name, catalog.labels(name))


def _is_brand(entity_type: EntityType, attribute: str) -> bool:
    return entity_type is EntityType.HOTEL and attribute == "brand"


def _short(e: ValidationError) -> str:
    return "; ".join(err["msg"] for err in e.errors(include_url=False))[:200]
