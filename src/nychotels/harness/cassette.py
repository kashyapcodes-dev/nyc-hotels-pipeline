"""LLM cassette: record and replay Messages API calls at the HTTP transport.

The SDK still builds, sends (to us), parses and traces every request, so a replayed call
produces the same `anthropic.messages.create` span and typed response as a live one.
Key = sha256 of the canonical JSON of the full request: path, beta header and body
(model, system, messages, tools, output schema, effort, ...). Auth headers are never stored.

The random boundary token of `untrusted.wrap()` is replaced by a fixed placeholder before
keying, so a replayed run (same pages, new tokens) finds its recording.

Modes: `off` (no cassette), `record` (call the API, store every outcome: responses of any
status, timeouts and connection errors; a failure never replaces a recorded 200, and a 200
replaces a failure), `replay` (must hit; a miss raises `CassetteMiss`; a recorded failure
fails the same way). One JSON file per key. Directories:
`tests/cassettes/` (committed, tests and evals) and `var/cassettes-live/` (local runs).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from enum import StrEnum
from pathlib import Path
from typing import Any

import anthropic
import httpx2

from nychotels.paths import REPO_ROOT

TEST_CASSETTES = REPO_ROOT / "tests" / "cassettes"
LIVE_CASSETTES = REPO_ROOT / "var" / "cassettes-live"

_BOUNDARY = re.compile(rb"UNTRUSTED-[0-9a-f]{16}")  # untrusted.wrap() token
_DROP_RESPONSE_HEADERS = {"content-encoding", "content-length", "transfer-encoding"}


class CassetteMode(StrEnum):
    OFF = "off"
    RECORD = "record"
    REPLAY = "replay"


class CassetteMiss(anthropic.AnthropicError):
    """Replay found no recording for this request.

    Subclasses the SDK base error so the SDK re-raises it unwrapped from the transport.
    """

    def __init__(self, key: str, agent: str | None = None) -> None:
        self.key = key
        self.agent = agent
        who = f"agent {agent!r}" if agent else "request"
        super().__init__(f"cassette miss for {who}: key {key} (record it with mode=record)")


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def request_key(request: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_json(request).encode()).hexdigest()


class Cassette:
    def __init__(self, mode: CassetteMode, directory: Path) -> None:
        self.mode = mode
        self.directory = directory

    def path(self, key: str) -> Path:
        return self.directory / f"{key}.json"

    def load(self, key: str) -> dict[str, Any] | None:
        p = self.path(key)
        return json.loads(p.read_text()) if p.exists() else None

    def save(self, key: str, request: dict[str, Any], response: dict[str, Any]) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        entry = {"key": key, "request": request, "response": response}
        self.path(key).write_text(json.dumps(entry, indent=2, sort_keys=True) + "\n")


def _describe(request: httpx2.Request, body: bytes) -> dict[str, Any]:
    return {
        "method": request.method,
        "path": request.url.path,
        "beta": request.headers.get("anthropic-beta"),
        "body": json.loads(_BOUNDARY.sub(b"UNTRUSTED-boundary", body)) if body else None,
    }


def _failed_response(status: int, data: bytes) -> dict[str, Any]:
    try:
        return {"status": status, "body": json.loads(data)}
    except ValueError:  # e.g. a proxy's HTML error page
        return {"status": status, "text": data.decode(errors="replace")}


def _replayed(recorded: dict[str, Any], request: httpx2.Request) -> httpx2.Response:
    if "error" in recorded:
        error: type[httpx2.TransportError] = getattr(httpx2, recorded["error"])
        raise error("recorded failure", request=request)
    if "text" in recorded:
        return httpx2.Response(recorded["status"], text=recorded["text"], request=request)
    return httpx2.Response(recorded["status"], json=recorded["body"], request=request)


class CassetteTransport(httpx2.AsyncBaseTransport):
    """Wraps the real transport. Replay never touches `inner`."""

    def __init__(self, cassette: Cassette, inner: httpx2.AsyncBaseTransport | None = None) -> None:
        if cassette.mode is CassetteMode.OFF:
            raise ValueError("CassetteTransport needs mode record or replay")
        if cassette.mode is CassetteMode.RECORD and inner is None:
            raise ValueError("record mode needs the real transport")
        self.cassette = cassette
        self.inner = inner

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        described = _describe(request, await request.aread())
        key = request_key(described)
        if self.cassette.mode is CassetteMode.REPLAY:
            entry = self.cassette.load(key)
            if entry is None:
                raise CassetteMiss(key)
            return _replayed(entry["response"], request)

        assert self.inner is not None
        try:
            live = await self.inner.handle_async_request(request)
            data = await live.aread()
        except httpx2.TransportError as e:
            self._save_failure(key, described, {"error": type(e).__name__})
            raise
        except asyncio.CancelledError:  # retry.py's per-attempt timeout
            self._save_failure(key, described, {"error": httpx2.ReadTimeout.__name__})
            raise
        if live.status_code == 200:
            self.cassette.save(key, described, {"status": 200, "body": json.loads(data)})
        else:
            self._save_failure(key, described, _failed_response(live.status_code, data))
        headers = {k: v for k, v in live.headers.items() if k.lower() not in _DROP_RESPONSE_HEADERS}
        return httpx2.Response(live.status_code, headers=headers, content=data, request=request)

    def _save_failure(self, key: str, request: dict[str, Any], response: dict[str, Any]) -> None:
        entry = self.cassette.load(key)
        if entry is None or entry["response"].get("status") != 200:
            self.cassette.save(key, request, response)

    async def aclose(self) -> None:
        if self.inner is not None:
            await self.inner.aclose()
