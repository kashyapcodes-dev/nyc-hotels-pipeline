"""Download the agency reference files from their publishers (see SOURCE.md).

Usage: uv run python -I data/reference/vendor.py [OUT_DIR]

Run at setup; the files are not committed. Writes next to this script, and only after every
download has succeeded.
"""

from __future__ import annotations

import csv
import json
import shutil
import sys
import tempfile
import zipfile
from collections import Counter, defaultdict
from pathlib import Path

import httpx  # brings its own CA bundle; the stdlib's depends on the machine's

# Output directory: argv[1], else next to this script (a checkout).
HERE = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else Path(__file__).resolve().parent
STATIONS_URL = "https://data.ny.gov/resource/39hk-dx4f.csv?$limit=50000"
# The API names columns by field; `stations.csv` keeps the dataset's published headers.
STATIONS_COLUMNS = {
    "gtfs_stop_id": "GTFS Stop ID",
    "complex_id": "Complex ID",
    "stop_name": "Stop Name",
    "daytime_routes": "Daytime Routes",
    "gtfs_latitude": "GTFS Latitude",
    "gtfs_longitude": "GTFS Longitude",
}
GTFS_URL = "https://rrgtfsfeeds.s3.amazonaws.com/gtfs_subway.zip"
NTA_URL = "https://data.cityofnewyork.us/resource/9nt8-h7nd.geojson"
GTFS_FILES = ("routes.txt", "trips.txt", "stops.txt", "stop_times.txt", "transfers.txt")
DAYTIME = ("06:00:00", "21:00:00")  # weekday window that matches the stations dataset's "Daytime Routes"
# Fewer trips in the window than this (both directions) is not daytime service: late-night
# patterns ending just after 06:00, a stray rerouted or rush-hour trip.
MIN_DAYTIME_TRIPS = 20


def _line(short_name: str) -> str:
    """Express variants share the line letter/number ('6X' -> '6', 'FX' -> 'F')."""
    return short_name[:-1] if len(short_name) == 2 and short_name.endswith("X") else short_name


def gtfs_stop_routes(gtfs: Path) -> list[dict[str, str]]:
    """One row per parent station with the lines that regularly stop there on weekday daytime
    trips (at least MIN_DAYTIME_TRIPS)."""
    with (gtfs / "routes.txt").open(newline="") as f:
        short = {r["route_id"]: _line(r["route_short_name"]) for r in csv.DictReader(f)}
    with (gtfs / "trips.txt").open(newline="") as f:
        trip_line = {
            r["trip_id"]: short[r["route_id"]]
            for r in csv.DictReader(f)
            if r["service_id"] == "Weekday"
        }
    with (gtfs / "stops.txt").open(newline="") as f:
        stops = list(csv.DictReader(f))
    parent = {s["stop_id"]: s["parent_station"] or s["stop_id"] for s in stops}
    calls: dict[str, Counter[str]] = defaultdict(Counter)
    with (gtfs / "stop_times.txt").open(newline="") as f:
        for r in csv.DictReader(f):
            line = trip_line.get(r["trip_id"])
            if line and DAYTIME[0] <= r["arrival_time"] <= DAYTIME[1]:
                calls[parent[r["stop_id"]]][line] += 1
    lines = {
        stop: sorted(line for line, n in counts.items() if n >= MIN_DAYTIME_TRIPS)
        for stop, counts in calls.items()
    }
    return [
        {
            "stop_id": s["stop_id"],
            "stop_name": s["stop_name"],
            "stop_lat": s["stop_lat"],
            "stop_lon": s["stop_lon"],
            "routes": " ".join(lines[s["stop_id"]]),
        }
        for s in stops
        if s["location_type"] == "1" and lines.get(s["stop_id"])
    ]


def manhattan_ntas(src: Path) -> dict[str, object]:
    data = json.loads(src.read_text())
    keep = ("nta2020", "ntaname", "boroname")
    features = sorted(
        (
            {
                "type": "Feature",
                "properties": {k: f["properties"][k] for k in keep},
                "geometry": f["geometry"],
            }
            for f in data["features"]
            if f["properties"]["boroname"] == "Manhattan"
        ),
        key=lambda f: f["properties"]["nta2020"],
    )
    return {"type": "FeatureCollection", "features": features}


def _write_stations(src: Path, dest: Path) -> None:
    with src.open(newline="") as f:
        rows = list(csv.DictReader(f))
    with dest.open("w", newline="") as f:
        out = csv.DictWriter(f, list(STATIONS_COLUMNS.values()), extrasaction="ignore")
        out.writeheader()
        out.writerows({new: row[old] for old, new in STATIONS_COLUMNS.items()} for row in rows)


def _fetch(url: str, dest: Path) -> None:
    with httpx.stream("GET", url, follow_redirects=True, timeout=120) as response:
        response.raise_for_status()
        with dest.open("wb") as f:
            for chunk in response.iter_bytes():
                f.write(chunk)


def download_all(download: Path) -> None:
    """Fetch every source into `download`, unzipping only the GTFS files used here."""
    _fetch(STATIONS_URL, download / "stations.csv")
    _fetch(NTA_URL, download / "nta.geojson")
    _fetch(GTFS_URL, download / "gtfs.zip")
    with zipfile.ZipFile(download / "gtfs.zip") as z:
        for name in GTFS_FILES:
            z.extract(name, download / "gtfs")


def build(download: Path) -> None:
    """Write the reference files from the downloads; MTA files are copied unmodified."""
    HERE.mkdir(parents=True, exist_ok=True)
    (HERE / "mta_stations").mkdir(exist_ok=True)
    _write_stations(download / "stations.csv", HERE / "mta_stations" / "stations.csv")

    out = HERE / "mta_gtfs"
    out.mkdir(exist_ok=True)
    shutil.copyfile(download / "gtfs" / "transfers.txt", out / "transfers.txt")
    rows = gtfs_stop_routes(download / "gtfs")
    with (out / "stop_routes.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]), lineterminator="\n")
        w.writeheader()
        w.writerows(rows)

    (HERE / "nta").mkdir(exist_ok=True)
    (HERE / "nta" / "nta2020_manhattan.geojson").write_text(
        json.dumps(manhattan_ntas(download / "nta.geojson"), separators=(",", ":")) + "\n"
    )


def main() -> None:
    """Download all sources, then build the reference files."""
    with tempfile.TemporaryDirectory() as tmp:
        download_all(Path(tmp))
        build(Path(tmp))


if __name__ == "__main__":
    main()
