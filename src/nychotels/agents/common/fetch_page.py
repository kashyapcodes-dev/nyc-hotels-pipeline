"""`fetch_page`: the scout's only way to read a page.

Every request goes through `sources.fetcher` (SSRF guard, denylist, robots, rate limit,
caps) and each body becomes a snapshot tagged with the calling run. The model sees a short
preview of the sanitized text, wrapped as untrusted data by the harness
(`trust="untrusted_output"`), never snapshot ids: the scout answers with URLs and
`PageLog` maps them to the snapshots this run actually fetched, so a model cannot cite a
snapshot it never saw.

`excluded_domains` (registrable domains) are refused in code, before any request; the
verifier (spec 05) uses it to keep evidence off the claim's own domain. `show_tier` adds
the page's config-assigned trust tier to the result, so a scout can choose where to look.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, field

from pydantic import BaseModel, ConfigDict, Field

from nychotels.domain.text import registrable_domain
from nychotels.harness.tools import Tool, ToolContext, ToolOutput
from nychotels.harness.tracing import set_current_attrs
from nychotels.sources.fetcher import FetchFailed, FetchRefused
from nychotels.sources.ports import FetchPort, SnapshotReader
from nychotels.sources.snapshots import Snapshot

PREVIEW_CHARS = 3000  # enough to judge relevance; the extractor reads the full text
MAX_FETCHES = 6  # per scout run


class FetchArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str = Field(max_length=2000, description="Absolute http(s) URL of the page to read.")


@dataclass
class PageLog:
    """Snapshots fetched during one scout run, by requested and by final URL."""

    by_url: dict[str, Snapshot] = field(default_factory=dict[str, Snapshot])
    attempts: int = 0  # fetch_page calls, refused or failed ones included

    def add(self, requested: str, snap: Snapshot) -> None:
        self.by_url[requested] = snap
        self.by_url[snap.url] = snap

    def get(self, url: str) -> Snapshot | None:
        return (
            self.by_url.get(url) or self.by_url.get(url.rstrip("/")) or self.by_url.get(url + "/")
        )

    def __len__(self) -> int:
        return len({s.id for s in self.by_url.values()})


def fetch_page_tool(
    fetcher: FetchPort,
    snapshots: SnapshotReader,
    log: PageLog,
    *,
    excluded_domains: Collection[str] = (),
    preview_chars: int = PREVIEW_CHARS,
    max_fetches: int = MAX_FETCHES,
    show_tier: bool = False,
) -> Tool[FetchArgs]:
    excluded = frozenset(excluded_domains)

    async def handler(args: FetchArgs, ctx: ToolContext) -> ToolOutput:
        log.attempts += 1
        domain = registrable_domain(args.url)
        # Every path records its outcome on the tool span, so a replayed or never-requested
        # fetch (no child `fetch` span) is still visible: outcome, reason, http_status, detail.
        if domain in excluded:
            set_current_attrs(outcome="refused", reason="excluded_domain", detail=domain)
            return ToolOutput(text=f"Refused: {domain} is excluded for this task.")
        if len(log) >= max_fetches:
            set_current_attrs(outcome="refused", reason="fetch_limit", detail=str(max_fetches))
            return ToolOutput(text=f"Refused: fetch limit of {max_fetches} pages reached.")
        got = await fetcher.fetch(args.url, run_id=ctx.agent_run_id)
        if not isinstance(got, Snapshot):
            kind = "refused" if isinstance(got, FetchRefused) else "failed"
            set_current_attrs(
                outcome=kind,
                reason=got.reason,
                http_status=got.status if isinstance(got, FetchFailed) else None,
                detail=got.detail[:200] or None,
            )
            return ToolOutput(text=f"Could not fetch ({kind}: {got.reason}).")
        if got.domain in excluded:  # redirected onto an excluded domain
            set_current_attrs(outcome="refused", reason="excluded_redirect", detail=got.domain)
            return ToolOutput(text=f"Refused: redirected to excluded domain {got.domain}.")
        set_current_attrs(outcome="cached" if got.cached else "fetched", domain=got.domain)
        log.add(args.url, got)
        text = snapshots.text(got.id)
        cut = "" if len(text) <= preview_chars else "\n[preview cut; full page kept]"
        tier = f", trust tier {got.trust_tier}" if show_tier else ""
        return ToolOutput(
            text=f"Fetched {got.url} (domain {got.domain}{tier}).\n{text[:preview_chars]}{cut}",
            source_url=got.url,
        )

    return Tool(
        name="fetch_page",
        description=(
            "Fetch a web page and return a short preview of its text. The page is kept as "
            "evidence. Refuses excluded domains and private addresses."
        ),
        args_model=FetchArgs,
        handler=handler,
        trust="untrusted_output",
    )
