"""ClaudeCLILLM: `claude -p` backend (fake runner, no process, no network)."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from collections.abc import Mapping, Sequence

import pytest
from harness_fakes import settings
from pydantic import BaseModel

from nychotels.cli.common import require_api_key
from nychotels.harness.llm import CallSpec, LLMClient
from nychotels.harness.llm_cli import (
    BACKEND_ENV,
    ClaudeCLILLM,
    CLIError,
    CLIResult,
    UsageLimitError,
    make_llm,
    render_prompt,
    reply_schema,
    run_subprocess,
)
from nychotels.settings import ModelRole


class Out(BaseModel):
    answer: str


class Rec:
    def __init__(self, envelope: dict[str, object] | str, code: int = 0) -> None:
        self.envelope = envelope
        self.code = code
        self.argv: list[str] = []
        self.stdin = ""
        self.env: Mapping[str, str] = {}

    async def __call__(self, argv: Sequence[str], stdin: str, env: Mapping[str, str]) -> CLIResult:
        self.argv, self.stdin, self.env = list(argv), stdin, env
        out = self.envelope if isinstance(self.envelope, str) else json.dumps(self.envelope)
        return CLIResult(self.code, out, "")


USAGE = {
    "input_tokens": 3,
    "output_tokens": 7,
    "cache_read_input_tokens": 5,
    "cache_creation_input_tokens": 11,
}


def env(structured: dict[str, object] | None, **extra: object) -> dict[str, object]:
    return {"structured_output": structured, "total_cost_usd": 0.25, "usage": USAGE, **extra}


def spec(tools: Sequence[object] = ()) -> CallSpec:
    return CallSpec(
        agent="t",
        role=ModelRole.JUDGE,
        system="SYS",
        messages=[{"role": "user", "content": "hello"}],
        tools=list(tools),  # type: ignore[arg-type]
        output_model=Out,
    )


TOOL = {"name": "fetch_page", "description": "d", "input_schema": {"type": "object"}}


def test_final_answer_parsed_with_usage_and_cost() -> None:
    rec = Rec(env({"tool_calls": [], "final": {"answer": "x"}}))
    r = asyncio.run(ClaudeCLILLM(settings(), runner=rec).call(spec()))
    assert r.stop_reason == "end_turn" and r.parsed == Out(answer="x")
    assert r.cost_usd == 0.25 and r.usage.cache_write_tokens == 11 and not r.replayed
    assert rec.argv[:2] == ["claude", "-p"] and "--tools" in rec.argv
    assert rec.argv[rec.argv.index("--tools") + 1] == ""
    assert rec.argv[rec.argv.index("--model") + 1] == settings().models[ModelRole.JUDGE].model
    assert rec.stdin.startswith("[USER] hello")


def test_tool_calls_become_tool_use_blocks() -> None:
    reply = {
        "tool_calls": [{"name": "fetch_page", "input_json": '{"url": "https://a.example"}'}],
        "final": None,
    }
    r = asyncio.run(ClaudeCLILLM(settings(), runner=Rec(env(reply))).call(spec([TOOL])))
    assert r.stop_reason == "tool_use" and r.parsed is None
    (use,) = r.tool_uses
    assert use.name == "fetch_page" and use.input == {"url": "https://a.example"}
    assert r.content[0]["id"] == use.id  # type: ignore[typeddict-item]


def test_invalid_final_sets_parse_error() -> None:
    rec = Rec(env({"tool_calls": [], "final": {"nope": 1}}))
    r = asyncio.run(ClaudeCLILLM(settings(), runner=rec).call(spec()))
    assert r.parsed is None and r.parse_error


def test_api_key_is_stripped_from_child_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "secret")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "secret")
    rec = Rec(env({"tool_calls": [], "final": {"answer": "x"}}))
    asyncio.run(ClaudeCLILLM(settings(), runner=rec).call(spec()))
    assert "ANTHROPIC_API_KEY" not in rec.env and "ANTHROPIC_AUTH_TOKEN" not in rec.env


def test_protocol_tells_the_model_listed_tools_are_not_native() -> None:
    rec = Rec(env({"tool_calls": [], "final": {"answer": "x"}}))
    asyncio.run(ClaudeCLILLM(settings(), runner=rec).call(spec([TOOL])))
    system = rec.argv[rec.argv.index("--system-prompt") + 1]
    assert "never call them directly" in system and "Request them only through" in system


def test_child_tracing_is_off_by_default_and_keeps_the_session_off_disk() -> None:
    rec = Rec(env({"tool_calls": [], "final": {"answer": "x"}}))
    asyncio.run(ClaudeCLILLM(settings(), runner=rec).call(spec()))
    assert "--no-session-persistence" in rec.argv and "--settings" not in rec.argv


def test_child_tracing_enables_only_the_langfuse_plugin_and_persists_the_session() -> None:
    base = settings()
    on = base.model_copy(
        update={"harness": base.harness.model_copy(update={"child_tracing": True})}
    )
    rec = Rec(env({"tool_calls": [], "final": {"answer": "x"}}))
    asyncio.run(ClaudeCLILLM(on, runner=rec).call(spec()))
    assert "--no-session-persistence" not in rec.argv
    assert rec.argv[rec.argv.index("--setting-sources") + 1] == ""
    plugins = json.loads(rec.argv[rec.argv.index("--settings") + 1])["enabledPlugins"]
    assert plugins == {"langfuse-observability@langfuse-observability": True}


def test_hosted_web_search_maps_to_cli_websearch() -> None:
    server = {"type": "web_search_20250305", "name": "web_search", "max_uses": 3}
    rec = Rec(env({"tool_calls": [], "final": {"answer": "x"}}))
    asyncio.run(ClaudeCLILLM(settings(), runner=rec).call(spec([server, TOOL])))
    assert rec.argv[rec.argv.index("--tools") + 1] == "WebSearch"
    assert "fetch_page" in rec.argv[rec.argv.index("--system-prompt") + 1]
    assert "web_search_20250305" not in rec.argv[rec.argv.index("--system-prompt") + 1]


def test_usage_limit_stops_the_run_other_errors_are_api_errors() -> None:
    limit = Rec(env(None, is_error=True, result="5-hour usage limit reached"))
    with pytest.raises(UsageLimitError):
        asyncio.run(ClaudeCLILLM(settings(), runner=limit).call(spec()))
    real = Rec(env(None, is_error=True, result="You've hit your 5-hour limit · resets 4:20am"))
    with pytest.raises(UsageLimitError):
        asyncio.run(ClaudeCLILLM(settings(), runner=real).call(spec()))
    other = Rec(env(None, is_error=True, result="boom"))
    with pytest.raises(CLIError):
        asyncio.run(ClaudeCLILLM(settings(), runner=other).call(spec()))
    with pytest.raises(CLIError):
        asyncio.run(ClaudeCLILLM(settings(), runner=Rec("not json", code=1)).call(spec()))


def test_render_prompt_includes_tool_round_trip() -> None:
    text = render_prompt(
        [
            {"role": "user", "content": "go"},
            {
                "role": "assistant",
                "content": [{"type": "tool_use", "id": "t1", "name": "f", "input": {"a": 1}}],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "t1",
                        "content": "page",
                        "is_error": True,
                    }
                ],
            },
        ]
    )
    assert "called tool f (id t1)" in text and "result of tool call t1 ERROR:\npage" in text


def test_reply_schema_hoists_defs() -> None:
    class Inner(BaseModel):
        v: int

    class Outer(BaseModel):
        inner: Inner

    s = reply_schema(Outer)
    assert "Inner" in s["$defs"] and "$defs" not in s["properties"]["final"]["anyOf"][0]


def test_backend_selection_and_key_check(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(BACKEND_ENV, raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    assert isinstance(make_llm(settings()), LLMClient)
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    with pytest.raises(Exception):  # noqa: B017  typer.Exit
        require_api_key()
    monkeypatch.setenv(BACKEND_ENV, "claude-cli")
    require_api_key()
    assert isinstance(make_llm(settings()), ClaudeCLILLM)


def test_hotels_run_goes_live_not_record_on_cli_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    from nychotels.pipeline.composition import Mode
    from nychotels.pipeline.session import run_mode

    monkeypatch.delenv(BACKEND_ENV, raising=False)
    assert run_mode() is Mode.RECORD  # the API path records for replay
    monkeypatch.setenv(BACKEND_ENV, "claude-cli")
    assert run_mode() is Mode.LIVE  # never builds the API client


def test_malformed_tool_input_is_a_parse_error_not_an_empty_call() -> None:
    reply = {"tool_calls": [{"name": "fetch_page", "input_json": "{not json"}], "final": None}
    r = asyncio.run(ClaudeCLILLM(settings(), runner=Rec(env(reply))).call(spec([TOOL])))
    assert r.stop_reason == "end_turn" and not r.tool_uses and r.parsed is None
    assert r.parse_error and "fetch_page" in r.parse_error


def test_run_subprocess_uses_posix_spawn(monkeypatch: pytest.MonkeyPatch) -> None:
    """A bare binary name must still launch via posix_spawn, not fork (macOS fork SIGSEGV)."""
    spawned: list[str] = []
    real = subprocess.Popen._posix_spawn  # type: ignore[attr-defined]

    def spy(self: subprocess.Popen[bytes], args: list[str], *a: object, **k: object) -> None:
        spawned.append(args[0])
        real(self, args, *a, **k)

    monkeypatch.setattr(subprocess.Popen, "_posix_spawn", spy)
    res = asyncio.run(run_subprocess(["cat"], "hi", {"PATH": os.environ["PATH"]}))
    assert (res.returncode, res.stdout) == (0, "hi")
    assert spawned
    assert os.path.isabs(spawned[0])


def test_cli_turns_come_from_the_envelope() -> None:
    """`claude -p` searches inside the call: its turn count is the only trace of that."""
    rec = Rec(env({"tool_calls": [], "final": {"answer": "x"}}, num_turns=4))
    r = asyncio.run(ClaudeCLILLM(settings(), runner=rec).call(spec()))
    assert r.cli_turns == 4
