"""No-network proof that request bytes do not drift. Each gatherer role (explorer, details, room)
and the review-observe engine run with a scripted LLM; every request they send (scout call,
scout call after a fetch, first extractor call) is rendered to the HTTP body the SDK would send
(through `LLMClient` on a mock transport) and compared with `tests/golden/request_bytes.json`.
Task strings, system prompts, tool definitions and output schemas are all in those bodies, and
they are what the cassette keys hash, so a refactor that changes any of them fails here.

Regenerate (only for a deliberate prompt change, which also needs re-recorded cassettes):
`UPDATE_GOLDEN=1 uv run pytest tests/test_request_bytes.py`.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest
from harness_fakes import PrintRunLog, api_message, final, mock_api, settings, tool_turn

from nychotels.agents.common.scout import ScoutContext, ScoutDeps, ScoutOutput, ScoutPage
from nychotels.agents.details.gather import DetailsHint, gather_details
from nychotels.agents.explorer.gather import HotelHint, gather
from nychotels.agents.review.observe import observe_hotel
from nychotels.agents.room.gather import RoomHint, gather_rooms
from nychotels.domain.aspects import CoveredPage
from nychotels.domain.models import Guidance, SourceType
from nychotels.harness.agent import AgentContext
from nychotels.harness.cassette import canonical_json
from nychotels.harness.llm import CallResult, CallSpec, LLMClient
from nychotels.settings import ModelRole
from nychotels.sources.snapshots import Snapshot

GOLDEN = Path(__file__).parent / "golden" / "request_bytes.json"
_BOUNDARY = re.compile(r"UNTRUSTED-[0-9a-f]{16}")  # untrusted.wrap() token, random per call
URL = "https://www.example-hotel.com/rooms"
PAGE_TEXT = "Example Hotel, 1 Main St, New York NY 10001. Check-in 3 PM. King room 250 sq ft."
GUIDANCE = [Guidance(attribute="room_count", note="Try the about page.")]


class _Fetcher:
    async def fetch(self, url: str, *, force: bool = False, run_id: uuid.UUID | None = None):
        return Snapshot(
            id=7,
            url=url,
            domain="example-hotel.com",
            source_type=SourceType.OFFICIAL_SITE,
            trust_tier=1,
            retrieved_at=datetime(2026, 1, 1, tzinfo=UTC),
            content_hash="h",
            robots_allowed=True,
        )


class _Snapshots:
    def text(self, snapshot_id: int) -> str:
        return PAGE_TEXT


class _ScriptedLLM:
    """Scouts fetch one page then answer with it; extractors answer with nothing usable.
    Records every CallSpec as (agent, spec)."""

    def __init__(self) -> None:
        self.specs: list[tuple[str, CallSpec]] = []
        self.scout_calls: dict[str, int] = {}

    def model_for(self, role: ModelRole) -> str:
        return settings().models[role].model

    async def call(self, spec: CallSpec) -> CallResult:
        self.specs.append((spec.agent, spec))
        if spec.agent.endswith("_scout"):
            n = self.scout_calls[spec.agent] = self.scout_calls.get(spec.agent, 0) + 1
            if n == 1:
                return tool_turn(("fetch_page", {"url": URL}))
            return final(ScoutOutput(pages=[ScoutPage(url=URL)]))
        return final(None, parse_error="scripted")


def _ctx() -> tuple[_ScriptedLLM, ScoutContext]:
    llm = _ScriptedLLM()
    agent = AgentContext(llm=llm, run_log=PrintRunLog())
    deps = ScoutDeps(
        fetcher=cast(Any, _Fetcher()),
        snapshots=cast(Any, _Snapshots()),
        search=None,
        untrusted_max_chars=40_000,
    )
    return llm, ScoutContext(agent=agent, deps=deps)


async def _drive() -> dict[str, list[tuple[str, CallSpec]]]:
    out: dict[str, list[tuple[str, CallSpec]]] = {}
    hid = uuid.UUID(int=1)

    llm, ctx = _ctx()
    await gather(
        HotelHint(hotel_id=hid, name="Example Hotel", seed_address="1 Main St", guidance=GUIDANCE),
        ctx,
    )
    out["explorer"] = llm.specs

    llm, ctx = _ctx()
    await gather_details(
        DetailsHint(
            hotel_id=hid,
            name="Example Hotel",
            address="1 Main St, New York NY 10001",
            official_url="https://www.example-hotel.com/",
            guidance=GUIDANCE,
        ),
        ctx,
    )
    out["details"] = llm.specs

    llm, ctx = _ctx()
    await gather_rooms(
        RoomHint(
            hotel_id=hid,
            name="Example Hotel",
            address="1 Main St, New York NY 10001",
            official_url="https://www.example-hotel.com/",
            official_domain="example-hotel.com",
            guidance=GUIDANCE,
        ),
        ctx,
    )
    out["room"] = llm.specs

    llm, ctx = _ctx()
    await observe_hotel(
        "Example Hotel",
        "1 Main St, New York NY 10001",
        ctx.agent,
        ctx.deps,
        max_pages=3,
        excluded_domains=["tripadvisor.com"],
        covered=[CoveredPage(domain="travelblog.com", url="https://travelblog.com/example")],
    )
    out["review_observe"] = llm.specs
    return out


def _picked(specs: list[tuple[str, CallSpec]]) -> list[tuple[str, CallSpec]]:
    """Scout call 1, scout call 2 (after a fetch), first extractor call."""
    scouts = [s for s in specs if s[0].endswith("_scout")]
    extract = [s for s in specs if s[0].endswith("_extract")]
    assert len(scouts) == 2 and extract, [a for a, _ in specs]
    return [scouts[0], scouts[1], extract[0]]


def _wire_body(spec: CallSpec, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The JSON body the SDK sends for `spec`, as LLMClient builds it."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")
    transport, seen = mock_api(
        lambda body, n: api_message([{"type": "text", "text": "{}"}], "end_turn")
    )

    async def go() -> None:
        client = LLMClient(settings(), transport=transport)
        try:
            await client.call(spec)
        finally:
            await client.close()

    asyncio.run(go())
    text = _BOUNDARY.sub("UNTRUSTED-0000000000000000", canonical_json(seen[0]["body"]))
    return {"beta": seen[0]["beta"], "body": json.loads(text)}


def test_request_bytes_match_golden(monkeypatch: pytest.MonkeyPatch) -> None:
    driven = asyncio.run(_drive())
    got: dict[str, Any] = {}
    for role, specs in driven.items():
        for agent, spec in _picked(specs):
            n = sum(k.startswith(f"{role}/{agent}") for k in got) + 1
            got[f"{role}/{agent}#{n}"] = _wire_body(spec, monkeypatch)
    if os.environ.get("UPDATE_GOLDEN"):
        GOLDEN.parent.mkdir(exist_ok=True)
        GOLDEN.write_text(json.dumps(got, indent=1, sort_keys=True, ensure_ascii=False) + "\n")
    want = json.loads(GOLDEN.read_text())
    assert sorted(got) == sorted(want)
    for key in want:
        assert canonical_json(got[key]) == canonical_json(want[key]), key


def test_build_request_is_pure_and_has_no_banned_params() -> None:
    from pydantic import BaseModel

    from nychotels.harness.llm import FALLBACK_BETA, build_request

    class Out(BaseModel):
        answer: str

    spec = CallSpec(
        agent="t",
        role=ModelRole.JUDGE,
        system="sys",
        messages=[{"role": "user", "content": "hi"}],
        output_model=Out,
    )
    cfg = settings().models[ModelRole.JUDGE]
    req = build_request(spec, cfg)
    assert req == build_request(spec, cfg)
    assert req["model"] == cfg.model and req["output_config"] == {"effort": cfg.effort}
    assert req["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert req["betas"] == [FALLBACK_BETA] and req["fallbacks"] == "default"
    for banned in ("temperature", "top_p", "top_k", "tool_choice", "thinking", "budget_tokens"):
        assert banned not in req
    resumed = build_request(spec, cfg, [{"role": "user", "content": "again"}])
    assert resumed["messages"] == [{"role": "user", "content": "again"}]
    haiku = cfg.model_copy(update={"server_fallback": False})
    assert FALLBACK_BETA not in str(build_request(spec, haiku)["betas"])
