"""Search tool selection for scouts (architecture §8: one seam, two adapters).

- Live: Anthropic's server web search (`web_search_20260209`, with dynamic filtering),
  capped by `max_uses` per request. It runs inside the API call, so results are recorded
  and replayed by the LLM cassette with everything else.
- Tests and evals: a `SearchProvider` (e.g. `FixtureSearch`) exposed as the client tool
  `web_search` (`sources.search.search_tool`), whose output the harness wraps as untrusted.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from anthropic.types.beta import BetaToolUnionParam

from nychotels.harness.tools import Tool
from nychotels.sources.search import SearchProvider, search_tool

SERVER_SEARCH_TYPE = "web_search_20260209"


@dataclass(frozen=True)
class SearchTools:
    """What a scout searches with: client tools (a fixture provider) or server tools (live)."""

    client: list[Tool[Any]]
    server: tuple[BetaToolUnionParam, ...]


def scout_search(provider: SearchProvider | None, *, max_uses: int) -> SearchTools:
    """The scout's search tools: the fixture tool, or capped server search."""
    if provider is not None:
        return SearchTools([search_tool(provider)], ())
    server: BetaToolUnionParam = {
        "type": SERVER_SEARCH_TYPE,
        "name": "web_search",
        "max_uses": max_uses,
    }
    return SearchTools([], (server,))
