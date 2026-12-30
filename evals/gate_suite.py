"""`gate_decisions`: claim and verification sets in, the gate's decision out. No LLM, no DB.

Each case starts from a hotel that publishes (`BASE`), drops or replaces some claims and states
what `gate.decide` must do. The gate is called with real scoring settings, real sources
config and real neighborhoods: only the evidence is invented. The policies below are
architecture §5 (a test checks they equal `evidence.field_policies`).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, JsonValue

from evals.cases import CheckSpec, ClaimSpec, GateCase
from nychotels.pipeline import gate
from nychotels.settings import load_neighborhoods, load_settings, load_sources

HOTEL_ID = uuid.UUID(int=1)
PLACE_ID = uuid.UUID(int=2)
TIMES_SQUARE: dict[str, JsonValue] = {"lat": 40.75934, "lng": -73.98612}
LONG_QUOTE = (
    "The Halcyon Pier Hotel offers quiet rooms at 305 West 40th Street, a short walk from the "
    "bus terminal and the theater district."
)

# (entity, attribute, required, confidence_threshold, ttl_days)
POLICIES: list[tuple[str, str, bool, float, int]] = [
    ("hotel", "name", True, 0.90, 365),
    ("hotel", "address_line1", True, 0.90, 365),
    ("hotel", "postal_code", False, 0.80, 365),
    ("hotel", "official_url", False, 0.85, 180),
    ("hotel", "geo", True, 0.80, 365),
    ("hotel", "neighborhood_id", True, 0.80, 365),
    ("nearby_place", "walk_minutes", True, 0.80, 90),
    ("nearby_place", "lines", True, 0.90, 90),
    # optional facts (spec 13)
    ("hotel", "brand", False, 0.85, 365),
    ("hotel", "room_count", False, 0.85, 365),
    ("hotel", "check_in_time", False, 0.85, 180),
    ("hotel", "check_out_time", False, 0.85, 180),
    ("hotel", "pets_allowed", False, 0.85, 180),
    # fees (spec 17)
    ("hotel", "mandatory_fee", False, 0.85, 90),
    ("hotel", "pet_fee", False, 0.85, 90),
    # rooms (spec 14)
    ("room_type", "name", False, 0.85, 365),
    ("room_type", "sq_ft", False, 0.85, 365),
    ("room_type", "bed_config", False, 0.85, 365),
    ("room_type", "max_occupancy", False, 0.85, 365),
    ("hotel", "last_renovation_year", False, 0.85, 365),
    # local places (spec 15); the two below are authority-of-record fields
    ("nearby_place", "category_detail", False, 0.85, 90),
    ("nearby_place", "inspection_grade", False, 0.85, 90),
]
AUTHORITY_FIELDS = frozenset(
    {("nearby_place", "category_detail"), ("nearby_place", "inspection_grade")}
)


def _supports(domain: str = "halcyonpier.example", tier: int = 1) -> CheckSpec:
    return CheckSpec(verdict="supports", domain=domain, tier=tier, excerpt="short quote")


def _explorer(attribute: str, value: JsonValue) -> ClaimSpec:
    return ClaimSpec(
        attribute=attribute,
        value=value,
        domain="roomfinder.example",
        tier=2,
        author="explorer",
        checks=[_supports()],
    )


def _system(attribute: str, value: JsonValue, entity: str = "hotel") -> ClaimSpec:
    return ClaimSpec(
        attribute=attribute,
        value=value,
        entity=entity,
        domain="geocoder.example",
        tier=1,
        author="system",
        checks=[_supports("transit-data.example")],
    )


BASE: list[ClaimSpec] = [
    _explorer("name", "Halcyon Pier Hotel"),
    _explorer("address_line1", "305 West 40th Street"),
    _explorer("official_url", "https://www.halcyonpier.example"),
    _system("geo", TIMES_SQUARE),
    _system("neighborhood_id", 1),
    _system("walk_minutes", 3, "nearby_place"),
    _system("lines", ["N", "R"], "nearby_place"),
]


class GateOutcome(BaseModel):
    model_config = ConfigDict(frozen=True)

    decision: str
    accepted: list[str]
    failing: dict[str, str]
    statuses: dict[str, str]
    promoted: str | None
    rooms_verified: list[str]


def _room_id(label: str) -> uuid.UUID:
    return uuid.uuid5(uuid.NAMESPACE_URL, f"room/{label}")


def _claim(spec: ClaimSpec, now: datetime) -> tuple[str, dict[str, Any]]:
    claim_id = uuid.uuid4()
    if spec.entity == "room_type":  # `room: <label>` names which room type the claim is about
        entity_id = _room_id(str(spec.room))
    else:
        entity_id = PLACE_ID if spec.entity == "nearby_place" else HOTEL_ID
    return spec.label or spec.attribute, {
        "id": claim_id,
        "entity_type": spec.entity,
        "entity_id": entity_id,
        "attribute": spec.attribute,
        "value": spec.value,
        "status": "pending",
        "domain": spec.domain,
        "url": f"https://{spec.domain}/{spec.attribute}",
        "trust_tier": spec.tier,
        "excerpt": spec.excerpt,
        "author_role": spec.author,
        "observed_at": now,
        "checks": [
            {
                "verdict": k.verdict,
                "domain": k.domain,
                "trust_tier": k.tier,
                "excerpt": k.excerpt,
            }
            for k in spec.checks
        ],
    }


def decide(case: GateCase) -> GateOutcome:
    now = datetime.now(UTC)
    replaced = {c.attribute for c in case.claims if not c.extra}
    specs = [
        b for b in BASE if b.attribute not in replaced and b.attribute not in case.drop
    ] + case.claims
    labelled = [_claim(s, now) for s in specs]
    labels = {c["id"]: label for label, c in labelled}
    rooms = {str(sp.room) for sp in specs if sp.entity == "room_type"}
    settings = load_settings()
    plan = gate.decide(
        gate.GateInput.model_validate(
            {
                "hotel_id": HOTEL_ID,
                "claims": [c for _, c in labelled],
                "station": PLACE_ID,
                "policies": [
                    {
                        "entity_type": e,
                        "attribute": a,
                        "required": req,
                        "min_sources": 1 if (e, a) in AUTHORITY_FIELDS else 2,
                        "confidence_threshold": thr,
                        "ttl_days": ttl,
                        "authority_of_record": (e, a) in AUTHORITY_FIELDS,
                    }
                    for e, a, req, thr, ttl in POLICIES
                ],
                "published": case.published,
                "now": now,
            }
        ),
        settings.scoring,
        load_sources(),
        load_neighborhoods(),
    )
    return GateOutcome(
        decision=plan.decision.value,
        accepted=sorted(a.attribute for a in plan.accepted),
        failing={r.attribute: r.reason.value for r in plan.reviews},
        statuses={labels[u.claim_id]: u.status.value for u in plan.updates},
        promoted=plan.promote_domain,
        rooms_verified=sorted(label for label in rooms if _room_id(label) in plan.verified_rooms),
    )


def grade(case: GateCase, got: GateOutcome) -> list[str]:
    """Reasons the case failed (empty = passed)."""
    want = case.expect
    problems: list[str] = []
    if got.decision != want.decision:
        problems.append(f"decision {got.decision!r}, wanted {want.decision!r}")
    if got.accepted != sorted(want.accepted):
        problems.append(f"accepted {got.accepted}, wanted {sorted(want.accepted)}")
    if got.failing != want.failing:
        problems.append(f"failing {got.failing}, wanted {want.failing}")
    for label, status in want.statuses.items():
        if got.statuses.get(label) != status:
            problems.append(f"claim {label!r} is {got.statuses.get(label)!r}, wanted {status!r}")
    if want.promoted is not None and got.promoted != want.promoted:
        problems.append(f"promoted {got.promoted!r}, wanted {want.promoted!r}")
    if want.rooms_verified is not None and got.rooms_verified != sorted(want.rooms_verified):
        problems.append(
            f"rooms verified {got.rooms_verified}, wanted {sorted(want.rooms_verified)}"
        )
    return problems
