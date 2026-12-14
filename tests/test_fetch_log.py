"""Record then replay: every fetch outcome comes back identical, with no network."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest
import respx
from source_fakes import FakeClock, fake_resolver
from sqlalchemy import Connection

from nychotels.settings import load_settings, load_sources
from nychotels.sources.fetch_log import FetchMiss, RecordingFetcher, ReplayFetcher
from nychotels.sources.fetcher import Fetcher, FetchFailed, FetchRefused, FetchResult
from nychotels.sources.snapshots import Snapshot, SnapshotStore

HTML = {"content-type": "text/html; charset=utf-8"}
URLS = [
    "https://ok-test.com/a",
    "https://ok-test.com/a",  # second time: cached
    "https://ok-test.com/missing",  # http_status
    "https://moved-test.com/a",  # cross-domain redirect: stored under the final URL
    "https://intranet-test.com/a",  # refused
]


async def fetch_all(fetcher: RecordingFetcher | ReplayFetcher) -> list[FetchResult]:
    return [await fetcher.fetch(url) for url in URLS]


@respx.mock(assert_all_called=False)
def test_replay_returns_recorded_outcomes_offline(
    respx_mock: respx.MockRouter, db: Connection, tmp_path: Path
) -> None:
    for host in ("ok-test.com", "moved-test.com", "landed-test.com"):
        respx_mock.get(f"https://{host}/robots.txt").respond(404)
    respx_mock.get("https://ok-test.com/a").respond(200, text="ok", headers=HTML)
    respx_mock.get("https://ok-test.com/missing").respond(404)
    respx_mock.get("https://moved-test.com/a").mock(
        return_value=httpx.Response(301, headers={"location": "https://landed-test.com/b"})
    )
    respx_mock.get("https://landed-test.com/b").respond(200, text="landed", headers=HTML)

    sources = load_sources()
    settings = load_settings().fetch
    store = SnapshotStore(db, sources, base_dir=tmp_path)
    inner = Fetcher(store, settings, sources, clock=FakeClock(), resolver=fake_resolver)
    recorder = RecordingFetcher(inner)
    live = asyncio.run(fetch_all(recorder))
    recorder.save(tmp_path)
    calls = len(respx_mock.calls)

    replay = ReplayFetcher(store, sources, tmp_path)
    assert asyncio.run(fetch_all(replay)) == live
    assert len(respx_mock.calls) == calls

    kinds = [type(r) for r in live]
    assert kinds == [Snapshot, Snapshot, FetchFailed, Snapshot, FetchRefused]
    with pytest.raises(FetchMiss):
        asyncio.run(replay.fetch("https://ok-test.com/never"))
