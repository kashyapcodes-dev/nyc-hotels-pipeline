"""`tool.fetch_page` spans record their own outcome, so a page fetch is never a blank span."""

from __future__ import annotations

import asyncio
import inspect
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from conftest import flushed
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from nychotels.agents.common.fetch_page import FetchArgs, PageLog, fetch_page_tool
from nychotels.domain.models import SourceType
from nychotels.harness.tools import ToolContext
from nychotels.harness.tracing import span
from nychotels.sources.fetcher import FetchFailed, FetchRefused, FetchResult
from nychotels.sources.snapshots import Snapshot

CTX = ToolContext(agent_run_id=uuid.uuid4(), hotel_id=None, task_id=None)


def snap(url: str, *, cached: bool = False, domain: str = "ok-test.com") -> Snapshot:
    return Snapshot(
        id=1,
        url=url,
        domain=domain,
        source_type=SourceType.HUMAN,
        trust_tier=1,
        retrieved_at=datetime.now(UTC),
        content_hash="h",
        robots_allowed=True,
        cached=cached,
    )


class FakeFetcher:
    def __init__(self, result: FetchResult) -> None:
        self.result = result

    async def fetch(self, url: str, **_: Any) -> FetchResult:
        return self.result


class FakeReader:
    def text(self, snapshot_id: int) -> str:
        return "page text"


def call(
    result: FetchResult,
    url: str,
    *,
    excluded: tuple[str, ...] = (),
    max_fetches: int = 6,
    log: PageLog | None = None,
) -> None:
    tool = fetch_page_tool(
        FakeFetcher(result),  # type: ignore[arg-type]
        FakeReader(),  # type: ignore[arg-type]
        log or PageLog(),
        excluded_domains=excluded,
        max_fetches=max_fetches,
    )

    async def invoke() -> None:
        out = tool.handler(FetchArgs(url=url), CTX)
        if inspect.isawaitable(out):
            await out

    with span("tool.fetch_page", test_url=url):  # the tag keeps this test's span apart
        asyncio.run(invoke())


def attrs_of(spans: InMemorySpanExporter, url: str) -> dict[str, Any]:
    found = [
        s
        for s in flushed(spans)  # earlier tests' spans may flush late: keep this test's URL only
        if s.name == "tool.fetch_page" and (s.attributes or {}).get("nychotels.test_url") == url
    ]
    assert len(found) == 1
    return dict(found[0].attributes or {})


@pytest.mark.parametrize(("cached", "outcome"), [(False, "fetched"), (True, "cached")])
def test_success_and_cache_hit_are_recorded(
    spans: InMemorySpanExporter, cached: bool, outcome: str
) -> None:
    url = "https://ok-test.com/a"
    call(snap(url, cached=cached), url)
    a = attrs_of(spans, url)
    assert a["nychotels.outcome"] == outcome and a["nychotels.domain"] == "ok-test.com"
    assert "nychotels.reason" not in a


@pytest.mark.parametrize("reason", ["robots", "private_address", "host_blocked", "run_cap"])
def test_fetcher_refusal_is_recorded_with_reason(spans: InMemorySpanExporter, reason: str) -> None:
    url = "https://refused-test.com/a"
    call(FetchRefused(url=url, reason=reason, detail="d"), url)  # type: ignore[arg-type]
    a = attrs_of(spans, url)
    assert (a["nychotels.outcome"], a["nychotels.reason"]) == ("refused", reason)
    assert a["nychotels.detail"] == "d"


def test_failure_records_status_and_detail(spans: InMemorySpanExporter) -> None:
    url = "https://fail-test.com/a"
    call(FetchFailed(url=url, reason="http_status", status=403, detail="server=cloudflare"), url)
    a = attrs_of(spans, url)
    assert (a["nychotels.outcome"], a["nychotels.reason"]) == ("failed", "http_status")
    assert a["nychotels.http_status"] == 403
    assert a["nychotels.detail"] == "server=cloudflare"


def test_network_failure_keeps_exception_type(spans: InMemorySpanExporter) -> None:
    url = "https://slow-test.com/a"
    call(FetchFailed(url=url, reason="network", detail="ReadTimeout"), url)
    a = attrs_of(spans, url)
    assert a["nychotels.reason"] == "network" and a["nychotels.detail"] == "ReadTimeout"
    assert "nychotels.http_status" not in a


def test_refusals_made_before_the_fetcher_are_recorded(spans: InMemorySpanExporter) -> None:
    url = "https://own-test.com/a"
    call(snap(url), url, excluded=("own-test.com",))
    a = attrs_of(spans, url)
    assert (a["nychotels.outcome"], a["nychotels.reason"]) == ("refused", "excluded_domain")
    assert a["nychotels.detail"] == "own-test.com"


def test_fetch_limit_is_recorded(spans: InMemorySpanExporter) -> None:
    url = "https://ok-test.com/b"
    log = PageLog()
    log.add("https://ok-test.com/a", snap("https://ok-test.com/a"))
    call(snap(url), url, max_fetches=1, log=log)
    a = attrs_of(spans, url)
    assert (a["nychotels.outcome"], a["nychotels.reason"]) == ("refused", "fetch_limit")


def test_redirect_onto_excluded_domain_is_recorded(spans: InMemorySpanExporter) -> None:
    url = "https://ok-test.com/a"
    call(
        snap("https://own-test.com/x", domain="own-test.com"),
        url,
        excluded=("own-test.com",),
    )
    a = attrs_of(spans, url)
    assert (a["nychotels.outcome"], a["nychotels.reason"]) == ("refused", "excluded_redirect")


def test_ac10_long_detail_is_truncated_to_200_chars(spans: InMemorySpanExporter) -> None:
    url = "https://long-test.com/a"
    call(FetchFailed(url=url, reason="http_status", status=500, detail="x" * 500), url)
    assert attrs_of(spans, url)["nychotels.detail"] == "x" * 200


def test_ac10_empty_detail_is_recorded_as_absent(spans: InMemorySpanExporter) -> None:
    url = "https://empty-test.com/a"
    call(FetchFailed(url=url, reason="network", detail=""), url)
    assert "nychotels.detail" not in attrs_of(spans, url)
