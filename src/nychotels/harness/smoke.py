"""`hotels harness smoke`: a toy EchoAgent with one tool, end to end through the harness.

Live (default): calls the API and, if the run succeeds, replaces the committed cassette
`tests/cassettes/smoke/` with the new recording (a failed run leaves it untouched). `--replay`: zero network, from that cassette.
The run row is printed, not stored (echo is not a pipeline role).
"""

from __future__ import annotations

import shutil
import tempfile
import uuid
from pathlib import Path

import httpx2
from pydantic import BaseModel, ConfigDict, Field

from nychotels.domain.models import AgentRole, AgentRunEnd, AgentRunStart
from nychotels.harness.agent import Agent, AgentContext, AgentResult, Ok
from nychotels.harness.cassette import TEST_CASSETTES, Cassette, CassetteMode
from nychotels.harness.llm import LLMClient
from nychotels.harness.tools import Tool, ToolContext, ToolRegistry
from nychotels.settings import ModelRole, Settings

SMOKE_CASSETTES = TEST_CASSETTES / "smoke"


class EchoArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(description="Text to echo back.")


class EchoIn(BaseModel):
    message: str


class EchoOut(BaseModel):
    echoed: str = Field(description="Exactly what the echo tool returned.")


def _echo(args: EchoArgs, ctx: ToolContext) -> str:
    return args.text


ECHO_SYSTEM = (
    "You are a harness smoke test. Call the `echo` tool exactly once with the user's "
    "`message` as `text`. Then give the final answer with `echoed` set to the tool's result."
)


def echo_agent(settings: Settings) -> Agent[EchoIn, EchoOut]:
    tool = Tool(
        name="echo", description="Return the given text.", args_model=EchoArgs, handler=_echo
    )
    return Agent(
        name="echo",
        role=AgentRole.EXPLORER,  # agent_runs needs a pipeline role; echo never writes a row
        model_role=ModelRole.EXPLORER_SCOUT,
        version="echo-1",
        prompt_version="echo-1",
        system=ECHO_SYSTEM,
        output_model=EchoOut,
        tools=ToolRegistry([tool], untrusted_max_chars=settings.harness.untrusted_max_chars),
        max_turns=4,
        budget_usd=0.10,
    )


class PrintRunLog:
    """RunLog that keeps rows in memory (for the smoke command and tests)."""

    def __init__(self) -> None:
        self.started: dict[uuid.UUID, AgentRunStart] = {}
        self.finished: dict[uuid.UUID, AgentRunEnd] = {}

    def start(self, run: AgentRunStart) -> uuid.UUID:
        run_id = uuid.uuid4()
        self.started[run_id] = run
        return run_id

    def finish(self, run_id: uuid.UUID, end: AgentRunEnd) -> None:
        self.finished[run_id] = end


async def run_smoke(
    settings: Settings,
    *,
    replay: bool,
    cassette_dir: Path = SMOKE_CASSETTES,
    transport: httpx2.AsyncBaseTransport | None = None,
) -> tuple[AgentResult[EchoOut], PrintRunLog]:
    """`transport` stands in for the network when recording (tests); None = the real API."""
    mode = CassetteMode.REPLAY if replay else CassetteMode.RECORD
    with tempfile.TemporaryDirectory(dir=cassette_dir.parent) as staging:
        # A live run records into staging; the committed recording is replaced only on success.
        record_dir = cassette_dir if replay else Path(staging)
        llm = LLMClient(settings, cassette=Cassette(mode, record_dir), transport=transport)
        log = PrintRunLog()
        ctx = AgentContext(llm=llm, run_log=log)
        try:
            result = await echo_agent(settings).run(EchoIn(message="hello from nychotels"), ctx)
        finally:
            await llm.close()
        if not replay and isinstance(result, Ok):
            for old in cassette_dir.glob("*.json"):
                old.unlink()
            for new in record_dir.glob("*.json"):
                shutil.move(new, cassette_dir / new.name)
    return result, log
