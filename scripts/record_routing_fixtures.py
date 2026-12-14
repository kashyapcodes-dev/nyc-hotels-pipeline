"""Record raw OTP and OSRM responses for the fictional hotel points of the spec 16 tests into
tests/fixtures/routing/ (needs the engines up: make routing-up). Run once by hand after a graph
build: `uv run python scripts/record_routing_fixtures.py`. Overwrites the recorded files and
index.json; the authored edge cases (otp_walk_only, osrm_no_route, osrm_malformed, empty LGA
plan for `lantern`) are untouched by this script."""

from __future__ import annotations

import json
from pathlib import Path

import httpx

from nychotels.domain.models import Airport
from nychotels.pipeline.airports import current_feeds
from nychotels.routing.otp import QUERY
from nychotels.settings import load_routing, load_settings

OUT = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "routing"
POINTS = {
    "harbor": (40.7500, -73.9900),
    "lantern": (40.7600, -73.9800),
    "moved": (40.7550, -73.9850),
}
AUTHORED = {
    ("transit", "lga", "lantern"): "otp_lga_lantern.json"
}  # an empty plan: no such real point


def main() -> None:
    cfg, s = load_routing(), load_settings().routing
    feeds = current_feeds()
    assert feeds, "run make routing-build first"
    date = feeds["reference_date"]
    index: list[dict[str, object]] = []
    with httpx.Client(timeout=60) as c:
        for hotel, (lat, lng) in POINTS.items():
            for airport in ("jfk", "lga", "ewr"):
                d = cfg.destinations[Airport(airport)]
                if airport != "ewr":
                    name = AUTHORED.get(("transit", airport, hotel), f"otp_{airport}_{hotel}.json")
                    if ("transit", airport, hotel) not in AUTHORED:
                        body = c.post(
                            f"{s.otp_base_url}/otp/gtfs/v1",
                            json={
                                "query": QUERY,
                                "variables": {
                                    "from": {"lat": d.lat, "lon": d.lng},
                                    "to": {"lat": lat, "lon": lng},
                                    "date": date,
                                    "time": cfg.departure_time,
                                    "n": cfg.otp.itineraries,
                                    "walk": None,
                                },
                            },
                        ).json()
                        (OUT / name).write_text(json.dumps(body, indent=1, sort_keys=True) + "\n")
                    index.append(
                        {"mode": "transit", "airport": airport, "dest": [lat, lng], "file": name}
                    )
                body = c.get(
                    f"{s.osrm_base_url}/route/v1/driving/{d.lng},{d.lat};{lng},{lat}",
                    params={"alternatives": "false", "overview": "false", "steps": "false"},
                ).json()
                name = f"osrm_{airport}_{hotel}.json"
                (OUT / name).write_text(json.dumps(body, indent=1, sort_keys=True) + "\n")
                index.append({"mode": "car", "airport": airport, "dest": [lat, lng], "file": name})
    (OUT / "index.json").write_text(
        json.dumps(
            {"hotels": {k: list(v) for k, v in POINTS.items()}, "responses": index}, indent=1
        )
        + "\n"
    )
    print(f"recorded {len(index)} responses for {date} 10:00")


if __name__ == "__main__":
    main()
