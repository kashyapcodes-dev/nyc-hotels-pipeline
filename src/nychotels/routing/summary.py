"""Pure parsing and formatting of engine responses (spec 16): OTP plan JSON -> fastest transit
itinerary, OSRM route JSON -> car minutes, route summary text. No I/O."""

from __future__ import annotations

import math
from typing import Any

from nychotels.routing.models import CarResult, RoutingError, TransitResult

AIRTRAIN = "AirTrain"
_WALKING = {"WALK", "BICYCLE", "CAR", "SCOOTER", "FLEX"}


def minutes_up(seconds: float) -> int:
    """Whole minutes, rounded up (never 0 for a real trip)."""
    return max(1, math.ceil(seconds / 60))


def _leg_name(leg: dict[str, Any]) -> str:
    route = leg.get("route") or {}
    short = (route.get("shortName") or "").strip()
    agency = ((route.get("agency") or {}).get("name") or "").strip()
    if AIRTRAIN.lower() in short.lower() or AIRTRAIN.lower() in agency.lower():
        return AIRTRAIN
    return short or (route.get("longName") or "").strip() or str(leg.get("mode", "")).title()


def transit_legs(itinerary: dict[str, Any]) -> list[dict[str, Any]]:
    return [leg for leg in itinerary.get("legs", []) if leg.get("mode") not in _WALKING]


def route_summary(legs: list[dict[str, Any]]) -> str:
    """Transit legs' short names joined with arrows; consecutive repeats collapse; walks omitted."""
    names: list[str] = []
    for leg in legs:
        name = _leg_name(leg)
        if not names or names[-1] != name:
            names.append(name)
    return " → ".join(names)


def parse_otp_plan(body: dict[str, Any]) -> TransitResult | None:
    """Fastest itinerary with at least one transit leg, by total duration; None when the plan
    is empty or walk-only. Raises `RoutingError` on an error payload or a malformed body."""
    if body.get("errors"):
        raise RoutingError(f"otp error: {str(body['errors'])[:200]}")
    try:
        plan = body["data"]["plan"]
        itineraries: list[dict[str, Any]] = (plan or {}).get("itineraries") or []
        usable = [i for i in itineraries if transit_legs(i)]
        if not usable:
            return None
        best = min(usable, key=lambda i: float(i["duration"]))
        legs = transit_legs(best)
        return TransitResult(
            minutes=minutes_up(float(best["duration"])),
            transfers=len(legs) - 1,
            route_summary=route_summary(legs),
        )
    except (KeyError, TypeError, ValueError) as e:
        raise RoutingError(f"malformed otp response: {type(e).__name__}") from e


def parse_osrm_route(body: dict[str, Any]) -> CarResult | None:
    """`ceil(duration_s / 60)`; None for `NoRoute`; `RoutingError` for anything else."""
    code = body.get("code")
    if code == "NoRoute":
        return None
    if code != "Ok":
        raise RoutingError(f"osrm code {code!r}")
    try:
        return CarResult(minutes=minutes_up(float(body["routes"][0]["duration"])))
    except (KeyError, IndexError, TypeError, ValueError) as e:
        raise RoutingError(f"malformed osrm response: {type(e).__name__}") from e
