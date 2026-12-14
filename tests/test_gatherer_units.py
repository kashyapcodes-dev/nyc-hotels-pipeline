"""Small units for spec 04: generated extraction schema, search selection, cassette keys."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx2
import pytest
from pydantic import ValidationError

from nychotels.agents.common.schemas import extraction_model
from nychotels.agents.common.search import scout_search
from nychotels.agents.explorer.gather import EXTRACTOR, FIELDS
from nychotels.harness import untrusted
from nychotels.harness.cassette import Cassette, CassetteMiss, CassetteMode, CassetteTransport
from nychotels.sources.search import FixtureSearch


def test_extraction_schema_enumerates_fields() -> None:
    model = extraction_model(FIELDS, "T")
    schema = json.dumps(model.model_json_schema())
    for f in FIELDS:
        assert f'"{f.attribute}"' in schema
    ok = model.model_validate(
        {
            "claims": [{"attribute": "name", "value": "X", "evidence_quote": "X hotel"}],
            "not_found": [],
        }
    )
    assert ok.claims[0].attribute == "name"
    with pytest.raises(ValidationError):
        model.model_validate({"claims": [], "not_found": ["star_rating"]})
    assert EXTRACTOR.output_model.__name__ == "IdentityExtraction"


def test_search_selection() -> None:
    tools = scout_search(FixtureSearch({}), max_uses=3)
    assert [t.name for t in tools.client] == ["web_search"] and tools.server == ()
    tools = scout_search(None, max_uses=3)
    assert tools.client == [] and tools.server == (
        {"type": "web_search_20260209", "name": "web_search", "max_uses": 3},
    )


def _key(body: dict[str, object]) -> str:
    """The cassette key of a request, read from the miss a replay of it raises."""
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages", json=body)
    transport = CassetteTransport(Cassette(CassetteMode.REPLAY, Path("/nonexistent")))
    with pytest.raises(CassetteMiss) as miss:
        asyncio.run(transport.handle_async_request(request))
    return miss.value.key


def test_cassette_key_ignores_untrusted_boundary_token() -> None:
    """A replayed run wraps the same page with a new random token; it must hit the same key."""
    a = untrusted.wrap("page text", "https://x.com", max_chars=100)
    b = untrusted.wrap("page text", "https://x.com", max_chars=100)
    assert a != b
    key_a = _key({"messages": [{"role": "user", "content": a}]})
    key_b = _key({"messages": [{"role": "user", "content": b}]})
    other = _key({"messages": [{"role": "user", "content": a.replace("page", "other")}]})
    assert key_a == key_b != other
