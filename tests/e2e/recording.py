"""Record once, replay for free: the paid steps of live e2e scenarios.

Default (`make e2e-live`): every paid step replays its recording: LLM cassette and fetch log
(`pipeline/composition.py` `Mode.REPLAY`), no network, no API, $0. The API key is replaced by a
dummy, so nothing can reach Anthropic even by mistake.

`make e2e-record [SCENARIO=13]` (NYCHOTELS_E2E_RECORD=1, paid, occasional): the step runs live in
`Mode.RECORD` and its recording replaces the old one. The starting database is frozen too: a
local database `<db>_<scenario>_base` (a copy of the dev database, or a fresh seeded one), so a
replay sees exactly the data the recording saw. Recordings live under
`var/e2e/recordings/<scenario>/<model>/` (gitignored: page text is third-party).

Model (`PROFILE=haiku|sonnet`, env NYCHOTELS_E2E_PROFILE, default haiku): one recording per
model, all from the same base, so models compare like for like. Recording keeps an existing
base; `REBASE=1` (NYCHOTELS_E2E_REBASE) rebuilds it from current data and drops every model's
recording of that scenario, since they no longer match it.

A replay that misses (code or prompt changed) fails and names the re-record command; it never
falls back to a live call.
"""

from __future__ import annotations

import asyncio
import os
import shutil
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from conftest import db_url_for_tests, recreate_database
from e2e.scenario_registry import E2E_DIR, recording
from sqlalchemy import Engine, create_engine, text

from nychotels.harness.cassette import CassetteMiss
from nychotels.pipeline.composition import Mode, orchestrator, runtime
from nychotels.pipeline.orchestrator import Orchestrator, RunOptions
from nychotels.pipeline.refresh import Refresher, RefreshOptions, RefreshSummary
from nychotels.pipeline.run_report import RunSummary
from nychotels.settings import (
    DEFAULT_CONFIG_DIR,
    DEFAULT_ENV_FILE,
    PROFILE_VAR,
    Settings,
    load_settings,
    read_env_file,
)
from nychotels.sources.fetch_log import FetchMiss
from nychotels.store.db import init_db, make_engine

RECORDINGS = E2E_DIR / "recordings"
CREDENTIAL_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
DUMMY_KEY = "sk-ant-replay-only"
MODEL_ENV = "NYCHOTELS_E2E_PROFILE"  # haiku (default) or sonnet (settings.toml, no profile)
REBASE_ENV = "NYCHOTELS_E2E_REBASE"
DEFAULT_MODEL = "haiku"
BASE_MODEL = "sonnet"  # settings.toml itself: no NYCHOTELS_PROFILE


def model() -> str:
    return os.environ.get(MODEL_ENV) or DEFAULT_MODEL


def _rerecord(name: str) -> str:
    extra = "" if model() == DEFAULT_MODEL else f" PROFILE={model()}"
    return f"re-record (paid): make e2e-record SCENARIO={name.split('_', 1)[0]}{extra}"


class Recorded:
    """A throwaway working database for one scenario plus its recorded paid steps."""

    def __init__(self, name: str, directory: Path, url: str, engine: Engine) -> None:
        self.name = name
        self.dir = directory
        self.url = url
        self.engine = engine

    def run(self, step: str, options: RunOptions, settings: Settings | None = None) -> RunSummary:
        """One `hotels run` (no airports step, no tracing), recorded or replayed."""

        if not recording():  # recorded retries replay instantly: nothing to wait for
            options = options.model_copy(update={"skip_backoff": True})

        async def work(orch: Orchestrator) -> RunSummary:
            return await orch.run(options)

        return self._step(step, work, settings)

    def refresh(self, step: str, options: RefreshOptions) -> RefreshSummary:
        """One `hotels refresh`, recorded or replayed."""

        async def work(orch: Orchestrator) -> RefreshSummary:
            return await Refresher(orch).run(options)

        return self._step(step, work, None)

    def _step[T](
        self, step: str, work: Callable[[Orchestrator], Awaitable[T]], settings: Settings | None
    ) -> T:
        d = self.dir / step
        record = recording()
        if record:
            d.mkdir(parents=True, exist_ok=True)
        elif not d.is_dir():
            pytest.fail(f"{self.name}: no recording for step {step!r}; {_rerecord(self.name)}")
        settings = settings or load_settings()
        mode = Mode.RECORD if record else Mode.REPLAY

        async def go() -> T:
            with self.engine.connect() as raw:
                log_conn = raw.execution_options(isolation_level="AUTOCOMMIT")
                async with runtime(settings, mode, log_conn, directory=d, adopt=not record) as rt:
                    out = await work(orchestrator(settings, self.engine, rt))
                if rt.recorder is not None:
                    rt.recorder.save(d)
                return out

        try:
            return asyncio.run(go())
        except (CassetteMiss, FetchMiss) as e:
            pytest.fail(
                f"{self.name}/{step}: recording out of date ({type(e).__name__}: {e}); "
                f"{_rerecord(self.name)}",
                pytrace=False,
            )


def _credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    if not recording():  # replay: a dummy key, so a stray live call fails instead of spending
        for key in CREDENTIAL_VARS:
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv("ANTHROPIC_API_KEY", DUMMY_KEY)
        return
    saved = read_env_file(DEFAULT_ENV_FILE)  # tests never load the dotenv file: keys only
    for key in CREDENTIAL_VARS:
        if key in saved and not os.environ.get(key):
            monkeypatch.setenv(key, saved[key])
    if not any(os.environ.get(k) for k in CREDENTIAL_VARS):
        pytest.fail("recording needs ANTHROPIC_API_KEY", pytrace=False)


def _profile(monkeypatch: pytest.MonkeyPatch) -> None:
    """The settings profile for this run's model (the model id is in every cassette key)."""
    name = model()
    if name == BASE_MODEL:
        monkeypatch.delenv(PROFILE_VAR, raising=False)
        return
    if not (DEFAULT_CONFIG_DIR / f"settings.{name}.toml").is_file():
        pytest.fail(f"unknown model profile {name!r} ({MODEL_ENV})", pytrace=False)
    monkeypatch.setenv(PROFILE_VAR, name)


def _exists(admin: Engine, database: str) -> bool:
    with admin.connect() as c:
        found = c.execute(text("SELECT 1 FROM pg_database WHERE datname = :n"), {"n": database})
        return found.first() is not None


@contextmanager
def scenario_db(
    name: str,
    monkeypatch: pytest.MonkeyPatch,
    *,
    seed: Callable[[Engine], None] | None = None,
) -> Iterator[Recorded]:
    """The scenario's working database, built from its frozen base, with DATABASE_URL set.

    Recording builds the base when it is missing or REBASE is set: a copy of the dev database,
    or (with `seed`) an empty migrated database that `seed` fills. Replay requires the base and
    this model's recording to exist."""
    scenario_dir = RECORDINGS / name
    directory = scenario_dir / model()
    dev = db_url_for_tests("")
    base = db_url_for_tests(f"_{name}_base")
    work = db_url_for_tests(f"_{name}_e2e")
    assert base.database and work.database and dev.database
    admin = create_engine(dev.set(database="postgres"), isolation_level="AUTOCOMMIT")
    rebase = False
    try:
        if recording():
            rebase = os.environ.get(REBASE_ENV) == "1" or not _exists(admin, base.database)
            shutil.rmtree(scenario_dir if rebase else directory, ignore_errors=True)
            directory.mkdir(parents=True)
        if recording() and rebase:
            if seed:
                eng = recreate_database(base)
                try:
                    init_db(eng)
                    seed(eng)
                finally:
                    eng.dispose()
            else:
                with admin.connect() as c:
                    c.execute(text(f'DROP DATABASE IF EXISTS "{base.database}" WITH (FORCE)'))
                    try:
                        c.execute(
                            text(f'CREATE DATABASE "{base.database}" TEMPLATE "{dev.database}"')
                        )
                    except Exception as e:  # another session on the dev database
                        pytest.fail(
                            f"cannot copy {dev.database} ({type(e).__name__}): "
                            "close other sessions on it",
                            pytrace=False,
                        )
        elif not recording() and (not directory.is_dir() or not _exists(admin, base.database)):
            pytest.fail(f"{name}: no recording; {_rerecord(name)}", pytrace=False)
        with admin.connect() as c:
            c.execute(text(f'DROP DATABASE IF EXISTS "{work.database}" WITH (FORCE)'))
            c.execute(text(f'CREATE DATABASE "{work.database}" TEMPLATE "{base.database}"'))
    finally:
        admin.dispose()
    _credentials(monkeypatch)
    _profile(monkeypatch)
    url = work.render_as_string(hide_password=False)
    engine = make_engine(url)
    init_db(engine)  # migrations newer than the base
    monkeypatch.setenv("DATABASE_URL", url)
    try:
        yield Recorded(name, directory, url, engine)
    finally:
        engine.dispose()
