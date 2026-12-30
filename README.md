# nyc-hotels-pipeline

A multi-agent harness that gathers facts about NYC hotels, verifies them independently, and
publishes only verified records to Postgres. A separate website and chatbot read the published
views; they are not part of this repository.

```
seed list -> explorer -> system step -> verifier -> gate -> summarizer -> published views
                                                      \-> review queue (human)
```

## Rules the code enforces

- **Verification gate.** Only `pipeline/gate.py` writes projected columns, accepts a claim or
  publishes a hotel. No flag bypasses it; human corrections are claims that go through it.
- **Separation of roles.** Gatherer and verifier have separate prompts and tools. The verifier
  must use evidence from a different domain; code compares values and sets the verdict.
- **Confidence is code** (`pipeline/scoring.py`), never a model's number.
- **Provenance on every claim:** a snapshot id plus a quote that literally appears in it.
- **Web content is untrusted data.** It reaches a model only inside a delimited block, and models
  that read it have no tools that write, fetch arbitrary URLs or publish.

## The data format

This repository is the one definition of the hotel schema: `db/schema.sql` (and
`db/migrations/`), described in [docs/SCHEMA.md](docs/SCHEMA.md), with the typed values in
`src/nychotels/domain/`. Other projects depend on the `nychotels` package instead of copying it.
The design is in [docs/plan/00-architecture.md](docs/plan/00-architecture.md). The website and
chatbot that consume the data are the separate `hotelsite` project, which also owns the `chat`
tables.

A project that depends on the package sets `NYCHOTELS_HOME` to its own root before importing it,
so that its dotenv file, settings, `var/` and eval results live there. Its `config/` holds only
its own settings sections, which are overlaid on this repository's.

## Quickstart

Needs Docker and [uv](https://docs.astral.sh/uv/); Python 3.13.

```sh
make bootstrap                  # uv sync, then download the reference data (see DATA.md;
                                # the JFK AirTrain list is not included: DATA.md says where to get it)
make db-up                      # Postgres 16 on localhost:5433
uv run hotels db init
uv run hotels seed load data/seed/hotels_20.yaml --batch demo
make check                      # ruff, pyright, pytest (no network, no API key)
uv run hotels eval run          # replay evals from recorded cassettes, $0
```

Environment variables are listed in [docs/.env.example](docs/.env.example). Live runs
(`hotels run`, `eval run --live`) call the Claude API and cost money; replays do not.

`make check` and `eval run` start their own throwaway Postgres on a random port (Docker only, no
`make db-up`). `TEST_DATABASE_URL` points the tests at another server instead. Port 5433 is just
the dev database.

## Commands

`hotels env check`, `db`, `seed`, `run`, `refresh`, `gather`, `verify`, `explain`, `backfill-stations`,
`review serve` (local review UI), `review accept-station`, `harness smoke`, `sources`, `airports`, `audit`, `retro`,
`eval`. `uv run hotels <command> --help` for each.

## Layout

| path | what |
|---|---|
| `src/nychotels/agents/` | LLM roles: explorer, verifier, room, details, review, summarizer, retro |
| `src/nychotels/pipeline/` | orchestrator, worker, gate, scoring, refresh, review actions |
| `src/nychotels/harness/` | the only LLM client: tracing, cost, retries, cassettes |
| `src/nychotels/sources/` | the only web access: robots, rate limits, snapshots |
| `src/nychotels/store/`, `domain/` | database access and typed values |
| `evals/`, `tests/` | replay evals and tests |

Fetched page text is kept under `var/` (gitignored) and is never published.
