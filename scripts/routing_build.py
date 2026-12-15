"""`make routing-build` (spec 16): download the feeds and OSM extracts, build the OTP and OSRM
graphs under var/routing/, and write var/routing/feeds.json (versions, dates, hashes, image tags,
reference date). Idempotent: a download whose remote Last-Modified is unchanged and a graph newer
than its inputs are skipped. Fails if a feed range intersection is empty or a forbidden operator
(NJ Transit, PATH, Newark AirTrain) is present. Run with `uv run python scripts/routing_build.py`.

Needs docker (OTP, OSRM) and `osmium` (brew install osmium-tool) on PATH.
Env: ROUTING_OTP_HEAP (default 8g; Docker Desktop needs more memory than that).
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import zipfile
from datetime import date
from pathlib import Path
from typing import Any

import httpx

from nychotels.routing.feeds import (
    FEEDS_FILE,
    agency_names,
    calendar_range,
    check_no_forbidden,
    feed_version,
    read_gtfs,
    reference_date,
)
from nychotels.settings import load_routing

ROOT = Path(__file__).resolve().parents[1]
VAR = ROOT / "var" / "routing"
DOWNLOADS = VAR / "downloads"
OTP_DIR = VAR / "otp"
OSRM_DIR = VAR / "osrm"
MERGED = VAR / "nyc-nj.osm.pbf"


def say(msg: str) -> None:
    print(msg, flush=True)


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def download(url: str, dest: Path) -> dict[str, Any]:
    """Fetch `url` unless the stored copy's Last-Modified still matches; return its metadata."""
    meta_path = dest.with_suffix(dest.suffix + ".json")
    with httpx.Client(follow_redirects=True, timeout=120) as c:
        head = c.head(url)
        last = head.headers.get("last-modified", "")
        if dest.is_file() and meta_path.is_file() and last:
            old = json.loads(meta_path.read_text())
            if old.get("last_modified") == last:
                say(f"current: {dest.name}")
                return old  # type: ignore[no-any-return]
        say(f"downloading {url}")
        part = dest.with_suffix(dest.suffix + ".part")
        dest.parent.mkdir(parents=True, exist_ok=True)
        for attempt in range(1, 9):  # resumable: Geofabrik resets long transfers now and then
            have = part.stat().st_size if part.exists() else 0
            headers = {"Range": f"bytes={have}-"} if have else {}
            try:
                with c.stream("GET", url, headers=headers) as r:
                    if r.status_code == 416:  # already complete
                        break
                    r.raise_for_status()
                    mode = "ab" if r.status_code == 206 else "wb"
                    with part.open(mode) as f:
                        for chunk in r.iter_bytes(1 << 20):
                            f.write(chunk)
                break
            except httpx.TransportError as e:
                say(
                    f"  retry {attempt}: {type(e).__name__} at {part.stat().st_size if part.exists() else 0} bytes"
                )
        else:
            raise SystemExit(f"download failed: {url}")
        part.replace(dest)
        last = last or r.headers.get("last-modified", "")
    meta = {
        "url": url,
        "last_modified": last,
        "size": dest.stat().st_size,
        "sha256": sha256(dest),
    }
    meta_path.write_text(json.dumps(meta, sort_keys=True))
    return meta


def zip_dir(src: Path, dest: Path) -> None:
    """Zip the feed's .txt files with fixed timestamps and order, so the sha is reproducible;
    leaves `dest` untouched (and its mtime, so OTP is not rebuilt) when the bytes are the same."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(src.glob("*.txt")):
            info = zipfile.ZipInfo(p.name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            z.writestr(info, p.read_bytes())
    if not dest.exists() or dest.read_bytes() != buf.getvalue():
        dest.write_bytes(buf.getvalue())


def run(cmd: list[str], **kw: Any) -> None:
    say("$ " + " ".join(cmd))
    subprocess.run(cmd, check=True, **kw)


def newer(output: Path, inputs: list[Path]) -> bool:
    return output.exists() and all(output.stat().st_mtime >= i.stat().st_mtime for i in inputs)


def main() -> int:
    cfg = load_routing()
    for d in (DOWNLOADS, OTP_DIR, OSRM_DIR):
        d.mkdir(parents=True, exist_ok=True)
    feeds: dict[str, Any] = {}
    ranges: dict[str, tuple[date, date]] = {}
    agencies: dict[str, list[str]] = {}
    check_no_forbidden([f.name for f in cfg.feeds])
    for spec in cfg.feeds:
        target = OTP_DIR / f"{spec.name}-gtfs.zip"  # OTP: only names containing "gtfs" are GTFS
        if spec.url:
            raw = DOWNLOADS / f"{spec.name}.zip"
            meta = download(spec.url, raw)
            if not target.exists() or sha256(target) != meta["sha256"]:
                shutil.copyfile(raw, target)
            files = read_gtfs(target)
        else:
            assert spec.path
            src = ROOT / spec.path
            if not src.is_dir():  # not distributed (DATA.md): the graph then has no such feed
                say(f"skipping {spec.name}: {spec.path} not found (see DATA.md)")
                continue
            zip_dir(src, target)
            files = read_gtfs(src)
            meta = {"sha256": sha256(target), "size": target.stat().st_size, "path": spec.path}
        start, end = calendar_range(files)
        ranges[spec.name] = (start, end)
        agencies[spec.name] = agency_names(files)
        feeds[spec.name] = {
            **meta,
            "version": feed_version(files),
            "start": start.isoformat(),
            "end": end.isoformat(),
        }
    for stray in OTP_DIR.glob("*gtfs*.zip"):
        if stray.name.removesuffix("-gtfs.zip") not in {f.name for f in cfg.feeds}:
            check_no_forbidden([stray.name])
            raise SystemExit(f"unexpected feed in the graph directory: {stray.name}")
    check_no_forbidden([p.name for p in OTP_DIR.glob("*gtfs*.zip")], agencies)
    ref = reference_date(date.today(), ranges)  # raises with the feed names and ranges
    say(f"reference date: {ref}")

    extracts: list[dict[str, Any]] = []
    pbfs: list[Path] = []
    for url in cfg.osm.extracts:
        p = DOWNLOADS / url.rsplit("/", 1)[-1]
        extracts.append(download(url, p))
        pbfs.append(p)
    if shutil.which("osmium") is None:
        raise SystemExit("osmium not found: brew install osmium-tool")
    if not newer(MERGED, pbfs):
        w, s, e, n = cfg.osm.bbox
        merged_raw = VAR / "merged-raw.osm.pbf"
        run(["osmium", "merge", *map(str, pbfs), "-o", str(merged_raw), "--overwrite"])
        run(
            [
                "osmium",
                "extract",
                "-b",
                f"{w},{s},{e},{n}",
                str(merged_raw),
                "-o",
                str(MERGED),
                "--overwrite",
            ]
        )
        merged_raw.unlink()
    shutil.copyfile(MERGED, OTP_DIR / "osm.pbf") if not newer(
        OTP_DIR / "osm.pbf", [MERGED]
    ) else None

    inputs = [OTP_DIR / "osm.pbf", *OTP_DIR.glob("*-gtfs.zip")]
    if not newer(OTP_DIR / "graph.obj", inputs):
        heap = os.environ.get("ROUTING_OTP_HEAP", "8g")
        # a running OTP serves from the old graph and its memory starves the build (OOM kill)
        run(["docker", "compose", "--profile", "routing", "stop", "otp"], cwd=ROOT)
        run(
            ["docker", "run", "--rm", "-e", f"JAVA_TOOL_OPTIONS=-Xmx{heap}",
             "-v", f"{OTP_DIR}:/var/opentripplanner", cfg.otp_image, "--build", "--save"]
        )  # fmt: skip
    if not newer(OSRM_DIR / "nyc.osrm.mldgr", [MERGED]):
        shutil.copyfile(MERGED, OSRM_DIR / "nyc.osm.pbf")
        base = ["docker", "run", "--rm", "-v", f"{OSRM_DIR}:/data", cfg.osrm_image]
        run([*base, "osrm-extract", "-p", "/opt/car.lua", "/data/nyc.osm.pbf"])
        run([*base, "osrm-partition", "/data/nyc.osrm"])
        run([*base, "osrm-customize", "/data/nyc.osrm"])

    out = {
        "feeds": feeds,
        "osm": {"extracts": extracts, "bbox": list(cfg.osm.bbox), "merged_sha256": sha256(MERGED)},
        "images": {"otp": cfg.otp_image, "osrm": cfg.osrm_image},
        "otp_api": "gtfs-graphql-plan",
        "reference_date": ref.isoformat(),
    }
    (VAR / FEEDS_FILE).write_text(json.dumps(out, indent=2, sort_keys=True) + "\n")
    say(
        f"graph sizes: otp {_size(OTP_DIR / 'graph.obj')}, osrm {_size(OSRM_DIR / 'nyc.osrm.mldgr')}"
    )
    for name, f in sorted(feeds.items()):
        say(f"  {name:<14} {f.get('version')}  {f['start']}..{f['end']}")
    return 0


def _size(p: Path) -> str:
    return f"{p.stat().st_size / 1e6:.0f} MB" if p.exists() else "missing"


if __name__ == "__main__":
    sys.exit(main())
