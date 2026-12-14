"""Web search seam for scouts (architecture §8).

`SearchProvider` is the protocol. `FixtureSearch` answers from recorded results (tests,
evals) and is exposed to a scout as the client tool `web_search` via `search_tool()`, in
place of server-side web search (the live adapter, spec 04). Titles and snippets are
third-party text, so the tool's output is untrusted and wrapped by the harness.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Protocol

import yaml
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from nychotels.domain.text import normalize_text
from nychotels.harness.tools import Tool, ToolContext, ToolOutput


class SearchResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    url: str
    title: str
    snippet: str = ""


class SearchProvider(Protocol):
    async def search(self, query: str, *, max_results: int) -> list[SearchResult]: ...


class FixtureSearch:
    """Results keyed by query. A query matches a key when they are equal after
    `normalize_text`; failing that, the key with most words whose words all appear in the
    query (ties: the first listed). No match -> no results."""

    def __init__(self, fixtures: Mapping[str, Sequence[SearchResult]]) -> None:
        self._fixtures = [(normalize_text(k), list(v)) for k, v in fixtures.items()]
        self.queries: list[str] = []  # what was asked, for test assertions

    @classmethod
    def from_yaml(cls, path: Path) -> FixtureSearch:
        raw = yaml.safe_load(path.read_text())
        return cls(TypeAdapter(dict[str, list[SearchResult]]).validate_python(raw))

    async def search(self, query: str, *, max_results: int) -> list[SearchResult]:
        self.queries.append(query)
        q = normalize_text(query)
        words = set(q.split())
        best: list[SearchResult] = []
        best_size = 0
        for key, results in self._fixtures:
            if key == q:
                return results[:max_results]
            key_words = set(key.split())
            if key_words and key_words <= words and len(key_words) > best_size:
                best, best_size = results, len(key_words)
        return best[:max_results]


class SearchArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=300, description="Search query.")


def search_tool(provider: SearchProvider, *, max_results: int = 8) -> Tool[SearchArgs]:
    """The scout's `web_search` client tool backed by `provider`."""

    async def handler(args: SearchArgs, ctx: ToolContext) -> ToolOutput:
        results = await provider.search(args.query, max_results=max_results)
        if not results:
            return ToolOutput(text="No results.")
        lines = [
            f"{i}. {r.title}\n   {r.url}\n   {r.snippet}".rstrip()
            for i, r in enumerate(results, start=1)
        ]
        return ToolOutput(text="\n".join(lines))

    return Tool(
        name="web_search",
        description="Search the web. Returns numbered results with title, URL and snippet.",
        args_model=SearchArgs,
        handler=handler,
        trust="untrusted_output",
    )
