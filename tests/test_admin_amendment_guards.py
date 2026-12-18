"""Spec 3 (AC-25, AC-19): the changed pages add no script, no external URL, no dependency, no write."""

from __future__ import annotations

import re
import subprocess
from collections.abc import Iterator
from html.parser import HTMLParser
from pathlib import Path

import pytest
from sqlalchemy import Engine
from test_admin_list import _database
from test_admin_overview import make_client, make_engine_with
from test_inventory import seed_mixed

BASE = Path(__file__).parent.parent / "src" / "nychotels" / "review_ui" / "templates" / "base.html"
REPO = Path(__file__).parent.parent
EXTERNAL = re.compile(r"^(https?:)?//", re.IGNORECASE)
CSS_URL = re.compile(r"url\(\s*['\"]?\s*(https?:)?//", re.IGNORECASE)


class Refs(HTMLParser):
    """Script tags and every `src`/`href`/`url(` reference on a page."""

    def __init__(self, html: str) -> None:
        super().__init__()
        self.scripts = 0
        self.external: list[str] = []
        self.feed(html)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "script":
            self.scripts += 1
        for name, value in attrs:
            v = (value or "").strip()
            if name in {"src", "href", "action", "data"} and EXTERNAL.match(v):
                self.external.append(f"{tag}[{name}]={v}")
            if CSS_URL.search(v):
                self.external.append(f"{tag}[{name}]={v}")

    def handle_data(self, data: str) -> None:
        if CSS_URL.search(data):  # inline <style> blocks
            self.external.append("css:" + data.strip()[:60])


@pytest.fixture(scope="module")
def engine() -> Iterator[Engine]:
    eng = make_engine_with("_guards", seeded=False)

    with eng.begin() as c:
        ids = seed_mixed(c)
    eng.hotel_id = ids["full"]  # type: ignore[attr-defined]
    yield eng
    eng.dispose()


def paths(engine: Engine) -> list[str]:
    return [
        "/dashboard",
        "/dashboard?batch=b1",
        "/dashboard?batch=_none",
        "/dashboard/batches",
        "/hotels",
        f"/hotels/{engine.hotel_id}",  # type: ignore[attr-defined]
    ]


def test_ac25_no_script_beyond_base(engine: Engine, tmp_path: Path) -> None:
    client = make_client(engine, tmp_path)
    allowed = BASE.read_text().count("<script")
    for p in paths(engine):
        r = client.get(p)
        assert r.status_code == 200, p
        assert Refs(r.text).scripts == allowed, p


def test_ac25_no_external_url(engine: Engine, tmp_path: Path) -> None:
    client = make_client(engine, tmp_path)
    for p in paths(engine):
        if p.startswith("/hotels/"):
            continue  # shows escaped source URLs as evidence links, covered by test_admin_hotel
        assert Refs(client.get(p).text).external == [], p


BASELINE_REFS = ("origin/main", "main")


def baseline_ref(repo: Path) -> str | None:
    """First of origin/main, main that exists in `repo`; None when neither does."""
    for ref in BASELINE_REFS:
        found = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
            cwd=repo,
            capture_output=True,
        )
        if found.returncode == 0:
            return ref
    return None


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=repo,
        check=True,
        capture_output=True,
    )


def test_ac25_baseline_ref_missing_is_none(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q", "-b", "feature")
    _git(tmp_path, "commit", "-q", "--allow-empty", "-m", "x")
    assert baseline_ref(tmp_path) is None


def test_ac25_baseline_ref_prefers_origin_main(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "commit", "-q", "--allow-empty", "-m", "x")
    assert baseline_ref(tmp_path) == "main"
    _git(tmp_path, "update-ref", "refs/remotes/origin/main", "HEAD")
    assert baseline_ref(tmp_path) == "origin/main"


def test_ac25_no_dependency_change() -> None:
    ref = baseline_ref(REPO)
    if ref is None:
        pytest.skip("no origin/main or main ref in this checkout; dependency diff not checkable")
    diff = subprocess.run(
        ["git", "diff", "--quiet", ref, "--", "pyproject.toml", "uv.lock"], cwd=REPO
    )
    assert diff.returncode == 0, f"pyproject.toml or uv.lock differs from {ref}"


def test_ac25_pages_are_read_only(engine: Engine, tmp_path: Path) -> None:
    client = make_client(engine, tmp_path)
    with engine.connect() as c:
        before = _database(c)
    for p in paths(engine):
        assert client.get(p).status_code == 200
    with engine.connect() as c:
        assert _database(c) == before
