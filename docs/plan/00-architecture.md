# 00 — Architecture and shared contracts

Source of truth for every spec. Change a contract here and in code in the same PR.

Data model: [`docs/SCHEMA.md`](../SCHEMA.md) (design) and `db/schema.sql` (DDL). This file does not repeat table definitions; it fixes the MVP subset and the behavior around it.

## 1. MVP in one picture

```
data/seed/hotels_20.yaml ──► core.hotels (discovered)
        │
        ▼
 orchestrator (code) ── v_queue_* views ──► pipeline.tasks
        │
        ├─► explorer: scout → extractor ──► identity claims
        ├─► system (code): geocode, neighborhood, 3 subway stations ──► claims + cross-check verifications
        ├─► verifier: scout → extractor (claim-aware) ──► verifications (code decides verdict)
        │
        ▼
 gate (code) ── accept claims, project columns, publish ──► onboarding_decisions
        │                    └──► review_queue ──► review web UI ──► gate
        ▼
 summarizer ──► hotel_summaries + statements + citations
        │
        ▼
 site build (role app_web) ──► static pages + provenance pages ──► Cloudflare Pages

 Everything emits OTel spans ──► Langfuse; JSON logs carry trace_id.
```

## 2. MVP scope

In: ~20 hand-listed hotels in one neighborhood (spec 11 widens coverage to all of Manhattan: 11 active neighborhood groups in `config/neighborhoods.yaml`, plus Kaggle-derived seed batches of name + address hints, §5); fields in §5; agents `explorer` (identity only, no discovery), `verifier`, `summarizer`; `system` code step; task queue; review web UI; `hotels explain`; evals; static site with provenance.

Not in MVP: explorer discovery, optional hotel fields (star rating, room count, brand, check-in/out, pets, renovations), refresh, metrics dashboard and `ops` views, retro, pricing, guest reviews (Google, TripAdvisor, Yelp, Booking: never; spec 18 adds counts from editorial pages only), pgvector and embeddings (the website's chat uses typed filters + Postgres full-text), Alembic. Do not create their tables, columns or enum values early. Chat (spec 19) is built as a backend API with its guardrails (spec 20); its UI (spec 21) is not.

## 3. Stack and layout

- Python 3.13, `uv`, pydantic v2, `anthropic` (pinned, `==2.14.0`) and its `httpx2` (declared: harness transports import it), `httpx`, `typer`, `jinja2`, FastAPI + uvicorn + `python-multipart` (review UI; form parsing), SQLAlchemy 2.0 + `psycopg`, `opentelemetry-sdk` + OTLP/HTTP exporter, `structlog`, `shapely`, `pytest`, `ruff`, `pyright`.
- Postgres 16: Docker Compose for dev and CI; Neon at deploy. The pipeline runs on the owner's machine.
- No agent framework. No front-end build step.

```
db/            schema.sql  migrations/NNN_*.sql
config/        settings.toml  neighborhoods.yaml  sources.yaml  places.yaml  routing.yaml   # routing: spec 16
src/nychotels/
  domain/      models.py base.py scope.py text.py geo.py parsing/{times,rooms}.py fields.py ids.py collapse.py audit.py aspects.py brands.py fees.py quotes.py places.py routing.py taxes.py gate_reason.py roles.py display.py   # display: pure display wording shared by site and chat (clock, walk, fee, room lines, `display_value()` per-attribute dispatch, airport names); quotes: per-field quote checks (`FieldSpec.quote_check`, required), `QuoteContext`; gate_reason: typed `onboarding_decisions.reasons` (`FieldReason`, `RejectReason`, ...); base: `FrozenModel` / `StrictFrozenModel`; scope: `Scope` (`--hotel`/`--limit` narrowing); text, geo, parsing: normalizers, haversine and page-text parsers (fields.py keeps `FieldSpec`/`FIELDS`, comparators and value models); collapse: syndication collapse shared by scoring, the summarizer and aspects; aspects (spec 18): pure aggregation and `describe()`; roles: `ROLES` registry (`RoleSpec`: optional-pass, gatherer; row order = task order; derives `ROLE_ORDER`, `OPTIONAL_PASS_ROLES`, `GATHERERS`) and `fields_gathered_by` in fields.py; brands (13), fees and taxes (17), places (15), routing (16): pure rules, no file I/O (config is read by `settings.py`)
  store/       models.py db.py catalog_repo.py evidence_repo.py hotel_repo.py pipeline_repo.py review_repo.py summary_repo.py claim_query.py publication.py gate_rows.py audit_repo.py observation_repo.py airport_repo.py windows.py
  audit/       context.py classify.py report.py backfill.py backup.py   # spec 12
  paths.py     # PROJECT_ROOT / REPO_ROOT, single source
  env_check.py db_roles.py   # spec 24: host classification + refusal matrix (pure); login roles and the grant test (layer 2, beside store)
  harness/     llm.py agent.py tools.py llm_cli.py retry.py tracing.py cost.py cassette.py untrusted.py smoke.py
  evidence/    record.py quote_validator.py   # record: only writer of claims and verifications (`Recorder.from_session`); quote_validator: pure `QuoteValidator` (length, literal in snapshot, `quote_check`)
  sources/     fetcher.py snapshots.py sanitize.py injection.py search.py geocode.py subway.py neighborhoods.py kaggle.py fetch_log.py (RecordingFetcher wraps, ReplayFetcher standalone) ports.py (FetchPort, SnapshotReader; FetchPort.store stays concrete for the writers) places.py locate.py
  routing/     otp.py osrm.py summary.py feeds.py models.py   # spec 16: local engines (not third-party fetches); sources layer, imports domain only
  agents/      common/ explorer/ details/ room/ verifier/ summarizer/ review/   # common: scout, extractor, `pipeline.py` (`scout_then_extract`, `role_pair`), `results.py` (`RunCost`, `Finding`, `GatherResult`), `ScoutContext`; summarizer: eligibility, originality, numbers, summarize (writer + judge); review (spec 18): the editorial scout and extractor of the aspects pass: observe (role specs), engine (`observe()`), schemas (`Observation`, `PageObservations`), prompts
  pipeline/    orchestrator.py worker.py roles.py system_step.py summaries.py scoring.py gate.py gate_decide.py review/ airports.py aspects.py places_step.py refresh.py scheduler.py note_reader.py note_backfill.py session.py composition.py live_check.py passes.py run_report.py taskqueue.py payloads.py claim_tally.py code_runner.py stations.py   # stations: the 3 closest subway stations (rows, claims, retirement, backfill); gate_decide: the pure `decide` (named steps: scored, winners, required fields, `RULES` hard rejects, reasons, reviews, updates) with `GateInput`/`Plan`; gate keeps `evaluate` + `_apply` and is the only importer of `store/publication.py`; review/: `models` (`ReviewError`, `Resolution`, `ItemView`), `deps` (`ReviewDeps`, `check_serve`), `queries` (read model), `actions` (all async; approve and correct share `_resolve_with_claim`), `__init__` re-exports the public API; payloads: typed `tasks.payload` models per role (`ExplorerPayload`, `DetailsPayload`, `TaskPayload`, `RefreshPayload`); same JSON as before; passes: the `PASSES` registry, the one list of after-publish steps (room, aspects, summary, places, airports; `Pass` protocol, `refreshable` ones also run in refresh, `free` ones (places, airports: no model call) also when a review publishes); run_report: `RunReport`/`RunState`/`RunSummary` accumulators shared by run and refresh (rejections counted by reason); taskqueue: `payload`, `requeue`, `refresh`, `enqueue_once` (orchestrator re-exports `requeue`/`refresh`); claim_tally: `ClaimCount`/`ClaimTally` (record-claim and count-rejected, one place); code_runner: `CodeRunner` template for the `system` and `places` run-row lifecycle; scheduler: `BudgetGuard` (the one run-budget check), `TaskDriver` (drain/backoff shared by run and refresh), `GateMode`, `Done` (a hotel step has nothing left); composition: the wiring root (`runtime()` store/fetcher/LLM for live, record or replay; `orchestrator()`); live_check: one hotel recorded or replayed (`hotels gather`/`verify`); airports: spec 16, derived values outside the gate; aspects: spec 18, observations -> counts
  obs/         logging.py explain.py
  review_ui/   app.py security.py templates/   # security: `LoopbackOnly` middleware, `Csrf` + `csrf_guard` dependency
  retro/       models.py signals.py validate.py repo.py report.py run.py   # spec 22: signals (SQL) -> findings (agent, validated) -> `ops.retro_findings` and `var/retro/<batch>.md`; only `cli` imports it. The agent is `agents/retro/` (`schemas.py`, `prompts.py`, `retro.py`)
  cli/         __init__.py (the `app`) common.py render.py env.py db.py audit.py seed.py sources.py pipeline.py airports.py review.py harness.py retro.py   # one Typer sub-app per command group (`eval` is `evals/cli.py`, mounted here); render: printed blocks; common: `traced()`, `run_async_closing()`, `require_api_key()`
evals/         cases/<suite>/*.yaml  fixtures/{pages/, sources.yaml, web.py}  runner.py graders.py cases.py
               gate_suite.py spend.py compare.py cli.py env.py thresholds.toml  results/
               suites/  __init__.py verify.py gather.py summarize.py aspects.py gate.py retro.py (`retro_grounding`, spec 22; fixture loader `fixtures/retro_db.py`)   # `Suite` protocol + `SUITES` registry (one module per kind, one line per suite); env: `CaseRun`, `eval_env()` (hotel on the fake web, shared setup); spend: `SpendPolicy` (cap + ledger file, default spec 17); cli: the `hotels eval` Typer app (the `evals` package is installed with `nychotels`, no sys.path edit)
scripts/hooks/ pre-commit                       # installed by `make hooks`
scripts/       qa_live.py qa_security.py qa_trace_audit.py lighthouse.py   # spec 24: `make qa-live`, `make lighthouse`
data/          seed/ reference/                    # data/seed/kaggle/ and the Kaggle CSV are gitignored
var/           snapshots/ logs/ cassettes-live/ seed/ e2e/   # gitignored
tests/cassettes/  committed LLM cassettes (tests, `harness smoke`, evals under `evals/<suite>/<case>/`)
tests/e2e/     scenario_registry.py plugin.py recording.py scenarios/<spec>_<name>.py   # spec 11; `make e2e-live` replays marker `live` ($0), `make e2e-record` re-records (paid)
```

**Layering** (an import test enforces it; a layer imports only layers to its left):
`domain` ← `store`, `harness` ← `sources`, `routing`, `evidence`, `audit` ← `agents` ← `pipeline` ← `cli`, `review_ui`.
`harness` imports no `store`: it declares a `RunLog` protocol that `store` implements (`AgentRunRepo`); the row models it passes, `AgentRunStart`/`AgentRunEnd`, live in `domain` so both sides can import them. `agents` never import `evidence` or `store` (so `Theme` and `Stance` live in `domain/models.py`, spec 18).

### Repository split

This repository is the pipeline and the one definition of the hotel data format. The website and the chatbot are a separate project, package `hotelsite`, in the `hotel-project` repository; they are not part of this one.

- **Dependency.** `hotelsite` depends on this repo's package `nychotels` through an editable path dependency (`nychotels = { path = "../nyc-hotels-pipeline", editable = true }` in its `pyproject.toml`). Shared code (domain values, settings, harness, store, `db/`) lives only here; nothing is copied.
- **`NYCHOTELS_HOME`.** A project that depends on the package sets this env var to its own root before importing it. Its dotenv file, `var/`, `dist/`, `config/settings*.toml`, cassettes and eval results then live there; its `config/` holds only its own sections, overlaid on this repo's. Unset, it is this repo's root. `db/`, `data/reference/` and the reference YAML always come from this repo.
- **Schema.** `db/schema.sql`, `db/migrations/` and `docs/SCHEMA.md` are here; the website's `docs/SCHEMA.md` is a pointer. The `chat` schema is the one exception: the website owns it (`hotelsite/chat/schema.sql`, applied by `hotelsite chat init-db`). This repo's migration 016 keeps the `app_chat` role and the `content.v_chat_search` view it reads.
- **Reference data is downloaded at setup** (`make bootstrap`, `data/reference/vendor.py`) and stays under its owners' terms (`DATA.md`). The JFK AirTrain list is not distributed; `DATA.md` says where to get it, and the tests and the routing build run without it.
- **License.** MIT for the code (`LICENSE`); the data is not covered.

## 4. Database

`db/schema.sql` holds **only what the MVP uses**. Each later spec adds its objects as `db/migrations/NNN_name.sql`; `hotels db init` applies the schema, then unapplied migrations in order.

### MVP tables (17)

| Schema | Tables |
|---|---|
| `core` | neighborhoods, hotels, nearby_places |
| `evidence` | field_policies, sources, snapshots, claims, verifications |
| `pipeline` | pipeline_runs, tasks, agent_runs, review_queue, onboarding_decisions, research_hints (spec 07, migration) |
| `content` | hotel_summaries, summary_statements, statement_citations |

Views (6): `pipeline.v_queue_enrichment`, `v_queue_verification`, `v_queue_gate`, `v_queue_summary`, `content.v_published_hotels`, `content.v_public_provenance`.

**Spec 13 (migrations 006, 007)** adds `core.brands` (`id, name unique, parent_id, loyalty_program, official_domains text[], aliases text[]`, seeded from `config/brands.yaml` by `hotels db init`; 18 tables), enum `core.pets_policy` (`yes, no, service_animals_only`), `agent_role` value `details`, `core.hotels` columns `brand_id` (FK), `room_count`, `check_in_time`, `check_out_time` (`time`), `pets_allowed`, and view `pipeline.v_queue_reverify` (7 views). `content.v_published_hotels` appends `brand`, `loyalty_program` (from `core.brands`, never a claim), `room_count`, `check_in_time`, `check_out_time`, `pets_allowed`.

**Spec 14 (migrations 008, 009)** adds `agent_role` value `room`, `entity_type` value `room_type`, enum `core.bed_config` (`king, queen, two_queens, double, two_doubles, twin, two_twins, bunk, other`), table `core.room_types` (`id, hotel_id, name, sq_ft_min, sq_ft_max, bed_config, max_occupancy, status` candidate/verified; unique `(hotel_id, name)`; 19 tables), `core.hotels.last_renovation_year`, five optional `field_policies` rows, view `pipeline.v_queue_room` and `content.v_published_room_types` (verified types only; 9 views). `v_queue_summary` is replaced so that only identity, system and station claims re-trigger a summary. `v_public_provenance` includes room claims.

Trimmed to match: `core.cities` and every `city_id` removed (unique key becomes `hotels.dedupe_key`); `core.hotels` drops `brand_id`, `star_rating`, `room_count`, `address_line2`, `last_verified_at` and adds `seed_address` (explorer hint); `core.neighborhoods` keeps only `slug, name, is_active`; `core.nearby_places` drops `distance_m`, `details`; `pipeline.tasks` drops `parent_task_id`, `priority` and `hotel_id` is NOT NULL; `claims.evidence_excerpt` is NOT NULL; enums keep only used values (`agent_role` = `explorer, verifier, summarizer, system`; `evidence.entity_type` = `hotel, nearby_place`; `core.place_kind` = `subway_station`).

**Spec 15 (migrations 010, 011)** adds `agent_role` value `places`, `place_kind` values `restaurant, cafe, bar, attraction, grocery`, `nearby_places.category_detail, inspection_grade, inspection_date`, `field_policies.authority_of_record` with rows `category_detail` and `inspection_grade`, views `pipeline.v_queue_places` and `content.v_published_places` (10 views), a replaced `v_public_provenance` (+ `place_kind`, `place_name`). `v_queue_verification`, `v_queue_summary` and `v_queue_reverify` are replaced so that place claims of the `places` role are never offered to a verifier and only subway claims re-trigger a summary.

**Spec 16 (migration 012)** adds enums `core.airport (jfk, lga, ewr)` and `core.access_mode (transit, car)`, table `core.hotel_airport_access` (20 tables) and view `content.v_hotel_airport_access` (published hotels; 11 views); grants: `app_pipeline` read/write on the table and SELECT on the view, `app_web` SELECT on the view only. Details in `docs/SCHEMA.md`.

**Derived values (spec 16, outside claims and the gate).** Estimated airport times are computed by `pipeline/airports.py` from a published hotel's accepted `geo` (its projected `lat`/`lng`) with local OpenTripPlanner (transit) and OSRM (car) engines and stored in `core.hotel_airport_access`. No model, claim, verifier, gate, score or audit row is involved; the table is written only by `pipeline/airports.py` (never by `gate.py`) and no projected column or status is touched. Values are labelled "estimated"; provenance shows method, inputs (verified coordinates, feed versions and dates, reference departure) and credits, never a quote. A hotel with no row has no "Getting here" row; publishing is never blocked. `METHOD_VERSION` (`airports-1`) is bumped by a human when the method, a destination or the EWR text changes; a row is stale when it is missing, its method or feed versions differ from the code and `var/routing/feeds.json`, or the hotel's accepted lat/lng differ from the stored `geo_lat`/`geo_lng`. EWR transit is a text-only row (`Rail: NJ Transit via AirTrain Newark`, null minutes): no NJ Transit, PATH or Newark AirTrain data (owner decision; the graph build refuses such a feed).

**Spec 18 (migrations 014, 015)** adds `agent_role` value `review`, schema `private` with `private.observations` (private paraphrase and quote; the quote is literally in its snapshot) and `content.review_aspects` (counts per hotel x theme; only themes with >= 2 independent sources; 22 tables), enums `content.review_theme` and `private.observation_stance`, views `content.v_published_review_aspects`, `content.v_public_aspect_sources` and `pipeline.v_queue_aspects` (14 views), and a replaced `v_queue_summary` (observations in a theme the published summary used re-trigger it). Grants: `app_pipeline` USAGE on `private`, SELECT and INSERT on observations, full DML on aspects; `app_web` SELECT on the two content views only, no USAGE on `private`. Details in `docs/SCHEMA.md`.

**Issue #7 (migration 022)** adds `core.nearby_places.mta_complex_id, distance_m` and view `core.v_closest_station`, makes station rows unique by (hotel, complex), appends `subway_stations` to `content.v_published_hotels`, limits `v_queue_summary` to the closest station and narrows the `claims_touch` trigger. Details in `docs/SCHEMA.md`. Migration 023 adds `place_id` (`nearby_places.id`) to each `subway_stations` entry and, as a last column, to `v_public_provenance` (NULL except on place facts).

**Spec 22 (migrations 018, 019)** adds `agent_role` value `retro` (own file) and `ops.retro_findings` (`id, batch, category prompt|source_tier|comparator|threshold|eval_case|other, title, recommendation, evidence jsonb {signal_ids, trace_ids}, eval_case_skeleton jsonb, status open|accepted|dismissed, decided_at, note, applied_commit, agent_run_id, created_at`; trigger: content columns immutable, non-open rows undeletable). `app_pipeline`: SELECT, INSERT, DELETE, UPDATE on `status, decided_at, note, applied_commit`; `app_web` none. The retro agent (role `retro`, model role `retro` = sonnet-5-5 effort high, optional feature `retro`, `[retro] min_count, cost_outlier_x, budget_usd`) is tool-less and reads only code-computed signals (`retro/signals.py`: batch KPIs, per-domain overrides, field class and reason counts, escalations, cost outliers, eval results; never snapshots text, excerpts, claim values or notes). Findings must cite computed signal ids (`retro/validate.py` drops the rest); `trace_ids` are code-derived. Accepting records the owner's decision and applies nothing. Details in `docs/plan/22-retro-agent.md`.



### Fixes to the existing design (built in spec 01)

1. `agent_role` gains `system` (deterministic code). The verification trigger lets a system-class run (`system` or, spec 15, `places`) verify **only** claims authored by a system-class run; all other claims still need a `verifier` run. The different-domain rule applies to both.
2. `verifications.evidence_excerpt text` (private): the verifier's quote, checkable against its snapshot.
3. Field policies replaced by the table in §5.
4. `evidence.v_claim_support` is removed. Support counting needs excerpts (syndication collapse), so it lives only in `pipeline/scoring.py`.
5. `v_queue_enrichment`: `explorer` and `system`, plus `details` (spec 13) once the hotel's explorer task succeeded; skips a (hotel, role) that already has a `succeeded` or `escalated` task in the last 90 days, so "found nothing" does not loop. `details` also queues for `published` hotels (optional-field rule, §7).
6. `v_queue_verification`: pending claims authored by an agent run other than `system` (never human claims) that have no verification row, and no `escalated` verifier task finished after the claim was created.
7. `v_queue_gate`: a hotel qualifies when it has no `v_queue_verification` row, no `queued`/`running` tasks, no `v_queue_enrichment` row and at least one finished task, even if nothing is `verified`.
8. `statement_citations`: add `snapshot_id` and private `excerpt` as a third citation kind (editorial); exactly one of `claim_id`, `snapshot_id`.
9. New `content.v_public_provenance`, published hotels only: `hotel_id, kind ('fact'|'summary_editorial'), statement_id, attribute, value, claim_status, confidence, domain, url, trust_tier, retrieved_at, role, verdict, confirmed_by_person`. Never excerpts.

### Roles

| Role | Used by | Access |
|---|---|---|
| `app_pipeline` | worker, gate, review UI | read/write all MVP schemas |
| `app_pipeline` (spec 12) | worker, gate, review UI | `INSERT, SELECT` only on `audit.*`; `SELECT` on `ops.*` |
| `app_pipeline` (spec 18) | aspects pass, summarizer | USAGE on `private`; `SELECT, INSERT` on `private.observations`; read/write `content.review_aspects` |
| `app_web` | site build | `v_published_hotels`, `v_public_provenance`, `core.neighborhoods`, `content.hotel_summaries`, `content.summary_statements`, `content.statement_citations` (all columns except `excerpt`, column-level grant), `content.v_published_review_aspects`, `content.v_public_aspect_sources` (spec 18); nothing else, no USAGE on `private` |
| `pipeline_owner`, `site_reader`, `chat_api` (spec 24) | `hotels db roles` | LOGIN roles, members of `app_pipeline`, `app_web`, `app_chat` (the website's roles); no grants of their own. Passwords from `PIPELINE_OWNER_PASSWORD`, `SITE_READER_PASSWORD`, `CHAT_API_PASSWORD`; `db init` and `db restore` use the Neon project-owner connection |

## 5. Fields

`domain/fields.py` has one `FieldSpec` per row (`entity_type, attribute, value_model, comparator, gathered_by, columns`; `columns` is what the gate projects, so `geo` is not a special case in the gate); policy values live in `evidence.field_policies`. A test fails if the two disagree.

| Entity | Attribute | Gathered by | Required | min_sources | threshold | TTL | Comparator |
|---|---|---|---|---|---|---|---|
| hotel | `name` | explorer | yes | 2 | 0.90 | 365 | normalized name (ignores "the", "hotel") |
| hotel | `address_line1` | explorer | yes | 2 | 0.90 | 365 | normalized address |
| hotel | `postal_code` | explorer | no | 2 | 0.80 | 365 | equality |
| hotel | `official_url` | explorer | no | 2 | 0.85 | 180 | same registrable domain |
| hotel | `geo` {lat,lng} | system | yes | 2 | 0.80 | 365 | within 150 m |
| hotel | `neighborhood_id` | system | yes | 2 | 0.80 | 365 | equality |
| nearby_place | `walk_minutes` | system | yes | 2 | 0.80 | 90 | within 2 min |
| nearby_place | `lines` | system | yes | 2 | 0.90 | 90 | set equality |
| nearby_place | `category_detail` (cuisine; spec 15) | places | no | 1 (authority of record) | 0.85 | 90 | string equality |
| nearby_place | `inspection_grade` {grade, date} (spec 15) | places | no | 1 (authority of record) | 0.85 | 90 | grade equality |
| hotel | `brand` | details | no | 2 | 0.85 | 365 | canonical brand name (aliases resolved through `core.brands` at write) |
| hotel | `room_count` | details | no | 2 | 0.85 | 365 | within max(5, 5%) |
| hotel | `check_in_time` | details | no | 2 | 0.85 | 180 | equal to the minute (parses "3 PM", "15:00", "noon"; a range gives its start) |
| hotel | `check_out_time` | details | no | 2 | 0.85 | 180 | equal to the minute (a range gives its deadline) |
| hotel | `pets_allowed` | details | no | 2 | 0.85 | 180 | enum equality (`yes, no, service_animals_only`) |
| room_type | `name` | room | no | 2 | 0.85 | 365 | normalized (case, punctuation, "the", "room" ignored) |
| room_type | `sq_ft` {min,max} | room | no | 2 | 0.85 | 365 | min and max each within 5% (m² converted at 10.7639); value needs a unit, one size or range |
| room_type | `bed_config` | room | no | 2 | 0.85 | 365 | enum equality (parsed from "1 King Bed", "two queens", ...) |
| room_type | `max_occupancy` | room | no | 2 | 0.85 | 365 | equality (1 to 12) |
| hotel | `last_renovation_year` | room | no | 2 | 0.85 | 365 | within 1 year; not in the future |
| hotel | `mandatory_fee` | details | no | 2 | 0.85 | 90 | kind equal and amount within $1 (total per night or stay) |
| hotel | `pet_fee` | details | no | 2 | 0.85 | 90 | same as `mandatory_fee` |

**Rooms (spec 14).** The room role reads only pages on the accepted `official_url` domain (findings from other domains are dropped and noted); other domains only verify. At most 8 room types per hotel (`MAX_ROOM_TYPES`). A room type is `verified` when its `name` and `sq_ft` are accepted (pure output of `gate.decide`); only verified types reach `v_published_room_types`; other accepted attributes of a verified type show, the rest render "not verified". Key tokens: the room's name, the size's number, the bed's words, the occupancy number, the year. The verifier gets `ClaimToCheck.subject` (room name, plus the bed for size and occupancy claims) so it matches the same room type on another site. Room claims never block publishing and never change hotel status.

**Fees and taxes (spec 17, migration 013).** `mandatory_fee` and `pet_fee` values are `{kind: none|per_night|per_stay, amount_usd, name}` (domain/fees.py). A fee field projects onto three `hotels` columns (`*_fee_kind`, `*_fee_amount_usd`, `*_fee_name`; the multi-column projection `geo` already uses, now data-driven by `FieldSpec.columns`); the gate NULLs them on un-accept. `mandatory_fee` is the total mandatory amount; the extractor sums components and quotes each one on its own line (`evidence_excerpt` lines), `record.py` checks each line is in the snapshot and that the distinct amounts on those lines sum to the claimed amount (each line names a fee, carries exactly one amount and no optional or unrelated-charge word such as parking or breakfast, so a number elsewhere cannot satisfy it). `kind none` is writable only with a quote that states no such fee exists (`none_phrase`); silence is `insufficient` at write and at verification. A human correction (author role `human`) skips the key-token check, including for `none`: the person is the authority and the page may be silent or changed; it remains a claim with a snapshot and excerpt and goes through the gate. Percent, range, capped, per-person, per-pet-count and mixed-period fees are rejected at write with `unsupported_fee_shape` and counted by shape in the run and refresh summaries and the CLI. Fee claims never block publishing and never re-trigger summaries (the `v_queue_summary` allowlist is unchanged). Taxes are not claims: `config/tax_rules.yaml` (validated by `domain/taxes.py`: unique ids, citation URLs, no gaps or overlaps per rule) is read by `hotels site build`, which shows the rules in force on the build date; no model, no gate. Migration 013 adds enum `core.fee_kind`, six `hotels` columns with CHECKs, two `field_policies` rows, and appends the six columns to `content.v_published_hotels`.

**Brands (spec 13).** A `brand` claim value is a brand name from `core.brands` or `independent`; `evidence/record.py` resolves aliases ("Courtyard by Marriott", "MOXY Hotels") to the canonical name and rejects an unknown brand (`unknown_brand`, counted in the run summary). A sub-brand never matches its parent. The gate projects `brand` to `hotels.brand_id`; the loyalty program comes from the brand row.

`geo` projects to `hotels.lat` and `hotels.lng` (the one attribute that is not a single column). A hotel records its 3 closest subway stations (§6); to publish, the closest by distance needs both attributes accepted.

`core.hotels.name` and `core.hotels.seed_address` are set from the seed at insert (identity hints, never public until `published`); the gate overwrites `name` from the accepted claim and never reads `seed_address`. The explorer receives both in its task payload.

`core.hotels.seed_batch` (migration `003_seed_batch.sql`, spec 11) records which `seed load --batch` inserted the hotel (the original 20 = `seed20`); set on insert only, never projected or public.

**Bulk import (spec 11).** `hotels seed convert-kaggle` reads only `name`, `latitude`, `longitude` from the local Kaggle CSV (never committed; descriptions, reviews and ratings are never read into output). It keeps rows whose point lies in an active neighborhood group (by coordinates), drops duplicates of existing hotels (normalized name, or within 50 m of the projected point with a similar name) and within the CSV, and drops rental listings (bedroom/bath count in the name), and sets `address` to the GeoSearch `/v2/reverse` label (hit within 100 m). Output: gitignored `data/seed/kaggle/batch-NN.yaml` (`SeedHotel` with optional `seed_geo`, used for dedupe only and ignored by `seed load`) and a counts-only report `var/seed/kaggle-report.json`. Kaggle values never become claims.

**Neighborhoods.** `config/neighborhoods.yaml` holds 11 active groups covering every Manhattan NTA except Randall's Island, Highbridge Park and Inwood Hill Park (`sources/neighborhoods.EXCLUDED_NTAS`). Groups are upserted by slug, so existing ids (and `neighborhood_id` claims) stay valid. The site lists only active groups with at least one published hotel.

## 6. Claims, verification, scoring, gate

**One writer.** `evidence/record.py` is the only path to claims and verifications, called by pipeline code, never by agents:
- `Recorder.record_claim(NewClaim) -> ClaimRef | Rejected` (`Recorder.from_session(...)` is the one way to build it)
- `Recorder.record_check(claim_id, run_id, observed, quote, snapshot_id, rationale) -> Verdict`

It owns every check: value parses, quote is in the snapshot and long enough, quote contains the value's key token (for `pets_allowed`, wording that states the claimed policy, not just a pet word; spec 13), evidence domain differs, comparator verdict, tier confidence. Callers pass what was seen, never a verdict.

**Claim.** Needs a snapshot and an `evidence_excerpt` that literally appears in it (whitespace-normalized). Also enforced in the repository layer.

**Every checked claim gets a row.** A verifier or system run writes at least one verification per claim it was given; nothing found is an `insufficient` row.

**Claim-aware verification.** The verifier receives the claim value and excerpt, and must find evidence on a different domain. It returns `observed_value`, a literal quote and a rationale. **Code** sets the verdict: comparator match → `supports`; mismatch → `contradicts`; nothing found or quote invalid → `insufficient`. The model never chooses a verdict or a number.

**Reviewer guidance.** A reviewer may attach a note and links to a hotel, optionally one field (`pipeline.research_hints`). Every explorer and verifier task payload carries the hotel's active hints, loaded by the orchestrator when it builds the payload (`guidance: [{attribute | null, note, urls}]`; deactivated hints drop out). A verifier recheck is narrowed to the union of the hints' attributes (any null hint = all fields; system-field hints are ignored, and with no other hint all fields are checked). Scouts see the notes; extractors never do. Code fetches up to 3 links per hint through the fetcher, on top of the scout's pages. Links get no extra trust: same tiers, robots and different-domain rules. A hint never asserts a value (use *correct*).

**Link targets in snapshot text.** The body text of `html_to_text` is unchanged by links. After it comes a `# Links` section: one line per unique absolute http(s) link target in document order, `- link text <https://url>` (just `- <https://url>` when the text is empty or already the URL); omitted when there are none. A quote can therefore carry the hotel's own URL, and the explorer may quote `official_url` from a line there. Snapshot text is recomputed from the stored HTML on read; older text is a byte-identical prefix of the new.

**Official-domain promotion.** A claimed official URL grants no trust. `sources` assigns tiers from config only. When the gate accepts `official_url`, it promotes that domain to tier 1 and only then scores the hotel's other fields. Promotion is global, so it never applies to OTA, news or map-provider domains in `sources.yaml`, nor to its `never_official` list (encyclopedia, social). Because promotion is global, a review resolution (approve or correct) of `official_url` that promoted a domain also re-runs the gate, inline and as pure code, for every other non-rejected hotel with claims or verification evidence on that domain; no agent task is requeued. The resolution reports those hotels and their decisions.

**Source tiers** (`config/sources.yaml` → `sources.trust_tier`): 1 = the hotel's own/brand domain, government, transit authority, geocoder of record; 2 = OTA, news/editorial, map provider, official tourism body; 3 = everything else. Brand official domains come from `config/brands.yaml` (spec 13): `load_sources` adds each as a tier 1 `official_site` and refuses a brand domain that is on `never_official` or already listed in `sources.yaml`.

**Scoring** (`pipeline/scoring.py`, pure; constants in `config/settings.toml [scoring]` with `scoring_version`):

| Situation | Claim status | Confidence |
|---|---|---|
| ≥1 support, no blocking contradiction | `verified` | by best tier among claim + supports: 1 → 0.92, 2 → 0.85, 3 → 0.75; +0.03 per extra supporting domain; cap 0.97 |
| blocking contradiction | `conflicted` | 0.20 |
| no support, no blocking contradiction | `insufficient` | 0.50 if claim tier 1, else 0.35 |
| system claim, cross-check agrees | `verified` | 0.92 |
| human claim | `verified` | 1.0 |

- A contradiction **blocks** only if its tier is equal to or better than the best supporting tier (or than the claim's own tier when unsupported). Lower-tier dissent is kept and shown.
- Only verifications count as support; other claims with the same value never do.
- Identical excerpts (normalized) of at least 12 words (`[scoring] syndication_min_words`) on different domains count as one source; a copy of the claim's own excerpt adds no support.
- A domain with both a support and a contradiction counts only as a contradiction.
- Competing claims for the same field: if two non-matching values are both `verified`, both become `conflicted`. Except: a human claim stays `verified`; non-matching ones become `conflicted`.
- Older than `ttl_days` → ×0.5. The TTL clock (spec 13) starts at the later of the claim's `observed_at` and its newest supporting verification, so a fresh supporting check renews a field without changing its value. The penalty is deferred for a field with a live refresh task (`deferred_stale`). `scoring_version` bumped to `2026-12-01.1`.
- **Authority of record** (spec 15, `[scoring] authority_domains`, field policy flag `authority_of_record`): a claim on such a field whose evidence domain is a listed agency (`cityofnewyork.us`) is `verified` (confidence 0.92, rule `authority_of_record`, one source) only when the same place's `walk_minutes` claim is `verified` by a system-class cross-check with at least 2 sources; otherwise `insufficient` (`authority_unconfirmed`). Its TTL clock also uses that walk claim's checks. `scoring_version` is `2026-12-02.1`.
- `verifications.confidence` is the tier value of that evidence alone; `claims.confidence` is the table result.

**Gate** (`pipeline/gate.py`, code). One entry point, `evaluate(hotel_id, deps, additive_to=None) -> GateResult`: load evidence, score every pending claim (`scoring.py`, used only here), set claim status and confidence, decide, apply, in one transaction. Callers have no ordering to get right.
- `independent_sources` is counted by `scoring.py` after syndication collapse. There is no second count in SQL.
- A pending claim with no verification (verifier escalated) scores `insufficient`.
- Each reason records the scoring `rule_id`; `explain` prints it and never re-derives it.
- Domain, publication and `accepted` writes live in `store/publication.py`, which only `gate.py` imports (import test). The projected column lists, the clear-lists for places and rooms and the value coercions (`HH:MM` -> time, date, money -> Decimal) are derived from `FieldSpec.columns` and the column type, not hand-written; the gate resolves a `brand` name to `brand_id` (`BrandRepo.id_of`) and hands `store/gate_rows.py::ProjectedValues` to `PublicationRepo.project`.
- Accepting a `nearby_place` claim sets that row's `status = 'verified'`; a `subway_station` row needs both `lines` and `walk_minutes` accepted, else it stays `candidate`.
- Accept a claim iff `verified`, `independent_sources >= min_sources` and `confidence >= confidence_threshold`; human claims are accepted directly.
- On accept: set `expires_at` (TTL clock start + `ttl_days`; recomputed for an already accepted claim, so renewal moves it), supersede the previous accepted claim, project onto the domain column.
- **Optional fields after a failed refresh** (spec 13): an accepted, agent-authored optional field whose refresh task has finished (within 7 days, none live) and that still expires inside the refresh window is un-accepted (`superseded`, reason `refresh_not_renewed`) and its column set to NULL. Required fields are left to the stale rule, which demotes a published hotel to `needs_review`.
- One winner per field: highest confidence, then best source tier, then most independent sources, then source URL. Other acceptable claims stay `verified`.
- Publish iff every required hotel field and both facts of the closest subway station (`core.v_closest_station`, never picked from the claims) are accepted. The 2nd and 3rd are judged one by one: a failing one is left out, raises no review item, and no 4th replaces it. `hotels.confidence` = **minimum** over required fields.
- Otherwise `needs_review`, one open `review_queue` row per failing required field (`conflict`, `single_source`, `low_confidence`). A required field with no claim is `low_confidence` with `detail.rule = 'no_claim'`. While the decision is `needs_review` and the hotel has no accepted `official_url`, the gate also opens one item for `official_url` (not required, so it never changes whether the hotel publishes): `conflict` / `low_confidence` / `single_source` when claims exist, else `missing` (no claim; `claim_id` null). Same dedupe and auto-close as the other items; a published hotel has none. A published hotel that now fails is demoted to `needs_review`; the gate closes open rows for fields that now pass (`approved`, `resolved_by = 'gate'`).
- `rejected` on hard rules: the accepted `geo` is outside every active neighborhood; or a duplicate of a **published** hotel (same dedupe key from accepted name and address, or within 25 m with half or more of the name words shared, ignoring generic words). The later hotel is rejected.
- Every outcome appends to `onboarding_decisions` with `claim_ids`, `reasons`, `policy_version`, `trace_id`.
- **Additive mode** (`additive_to`, the station backfill): runs in the caller's transaction and raises `GateRefused` (the caller rolls back) unless the hotel stays published and every claim that was not `pending` keeps its status; it writes only the pending claims' updates, and no official-domain promotion or review row.

**Subway stations** (issue #7, `pipeline/stations.py`, code only). The system step records the 3 complexes of the MTA stations dataset closest to the hotel's point (by distance, then complex id), each with `walk_minutes` and `lines` claims, cross-checked against the GTFS complex nearest that station's coordinates (not the same rank; walk time measured from the hotel). A station that left the 3 is retired on the next run (`docs/SCHEMA.md`, Subway stations). Summaries use, and are re-triggered by, the closest station only.
- **Backfill** (`hotels backfill-stations`): gives already published hotels their 2nd and 3rd station with no model call or network request, one transaction per hotel in slug order, from the accepted `geo`, through the additive gate. The closest station's claims (human-accepted ones too) are not touched. It leaves and reports a hotel with no accepted location, one whose published station is not the computed closest, and one the gate refuses; a hotel that already has exactly these stations is not written, so a rerun changes nothing.
- **Accepting a left-out station** (`hotels review accept-station SLUG --rank 2|3 --reason TAG`): published hotels, needs `REVIEWER_ID`. Each fact not yet accepted gets a review item approved at once with the system claim's value as the reviewer's claim; then the gate runs once.

## 7. Orchestration

- Orchestrator and gate are code, not agents.
- The worker knows one contract, `RoleRunner.run(task, ctx) -> TaskOutcome`, looked up by role (`pipeline/roles.py`: explorer, system, details, room, places, verifier). A runner calls its agent or code step, then `evidence.record_*`. A new role is a new runner; the worker does not change.
- `orchestrator.requeue(hotel_id, role)` is the only way to repeat finished work: it marks that role's live claims `superseded` and inserts the task directly (the queue views would skip it). A `verifier` requeue supersedes nothing: it re-checks every live unaccepted explorer claim (narrowed to the hints' fields), keeps old verifications and sets the hotel `verifying`. Hints come from the payload builder, not a parameter.
- `orchestrator.refresh(hotel_id, role, attributes, claim_ids=())` (spec 13) inserts a task with payload `refresh: {attributes, claim_ids}`; it retires nothing and leaves hotel status alone (returns None if that role already has a live task). A verifier refresh with claim ids re-checks those accepted claims; a gatherer refresh records findings only for its attributes.
- **Optional-field roles on published hotels** (spec 13): a role that gathers only optional fields (`details`) runs on `published` hotels without a status change; the run gates such a hotel directly once its work is done.
- **Refresh** (`hotels refresh`, `pipeline/refresh.py`, spec 13): reads `pipeline.v_queue_reverify` (accepted claims of published hotels expiring within `[refresh] window_days` = 14; skips hotels with a live verifier/explorer/details/system task or a refresh task finished within 7 days), hotel by hotel in slug order under the run budget, one `pipeline_runs` row. Per hotel: (1) recheck: a `verifier` refresh over the accepted explorer/details claims, a `system` refresh for system fields; (2) only fields with no supporting verification in step 1 go back to their owning gatherer, then a verifier for the new claims; (3) `gate.evaluate`. The hidden `--force-expire FIELDS` ages accepted claims, and their verifications, into the window first (test only; refuses unless the database name ends in `_e2e` or `_test`).
- **Human claims win upstream too.** The system step geocodes a live human `address_line1` claim when one exists, ahead of any agent claims. A new human address supersedes live human claims on system fields (they were for the old address).
- Hotel status: the orchestrator sets `enriching` and `verifying`; the gate sets `published`, `needs_review` and `rejected`; review sets `rejected` and drops the hotel's queued tasks (`workable()` never returns a rejected hotel). `hotels run` creates a `pipeline_runs` row, turns queue views into `tasks` (`idempotency_key = '{role}:{hotel_id}'`), then one local worker drains them with `claim_next_task` / `complete_task` / `fail_task` (backoff; third failure → `escalated` + review row), looping until no view yields work.
- Order per hotel: explorer → system → details → verifier → gate → summarizer. The system and details tasks are created only after the explorer task succeeds. The room pass (spec 14) runs after the gate on published hotels with an accepted `official_url` (`v_queue_room`), then verifier and gate again, no status change.
- **Places pass** (spec 15): a `free` pass of `PASSES`: it runs after the summary drain, on published hotels with accepted `geo` (`v_queue_places`), the code-only `places` role claims `walk_minutes`, `category_detail` and `inspection_grade` for places two publishers agree on (downloaded snapshots, `hotels sources refresh-places`); cross-check verifications come from the same role; then the gate. No status change; skipped with a note when snapshots are missing or older than `[places] snapshot_stale_days`. `hotels refresh` routes expiring place claims to the `places` role.
- **Airports pass** (spec 16): the last pass of `PASSES`, `free`: with both routing engines reachable it computes stale hotels, otherwise the run reports `N published hotels need \`hotels airports compute\``. It never fails the run, changes the exit code, hotel statuses or budget, and costs no LLM spend.
- **After a review publish** (spec 07): the review actions run the `free` passes for the hotels they published (`session.run_free_steps`: `RunOptions(free_only, slugs)`; `GateMode.FREE` works only the `places` task, so no queued model task runs). The paid passes wait for the next `hotels run`.
- **Aspects pass** (spec 18, `pipeline/aspects.py`): after the room pass and before the summary drain, `hotels run` first recomputes `content.review_aspects` for every published hotel with observations or aspect rows (free: applies the two-year window and un-publishing), then runs the paid pass directly (not as tasks, no `state.enqueued` bookkeeping, slug order, run budget) for hotels in `v_queue_aspects` with no succeeded `review` run or one older than `[reviews] ttl_days` (180). `hotels refresh` runs it for hotels older than `ttl_days - [refresh] window_days`. Per hotel the `review_scout` finds up to `[reviews] max_pages - covered` editorial pages not yet covered (already covered ones are listed to it and dropped in code), the tool-less `review_extract` reads each, code keeps observations whose quote is literally on the page and `ObservationRepo` stores them again checking it. Guest-review platforms (`guest_review_domains`) are refused by `fetch_page`. The pass never changes hotel status; a failure is that hotel's only. Aggregation (`domain/aspects.py`, no I/O): drop the hotel's own and its brand's domains, drop observations older than `[reviews] window_days` (730), group per theme with `collapse_sources`, count sources per stance (a source with both counts in both), show a theme only with >= 2 sources.
- Gate and summary work is run directly from their views (no tasks). After the aspects pass `hotels run` drains `v_queue_summary` (§13); it never blocks publishing and leaves hotel status alone.
- One task at a time, hotel by hotel in slug order (explorer → system → verifier → gate, then the next hotel); concurrency is post-MVP. A per-run budget cap (`[budgets] run_usd`, model and web search fees) is checked before each task; unstarted tasks stay `queued` and the next run resumes them. `hotels run --batch bN` (spec 23) adds `[batches] batch_usd` and `total_usd`: the effective cap is the min of run, batch-remaining and total-remaining (total = `ops.v_batch_spend` summed over b1..b4), and the run stops naming which cap. The ledger is a view over `pipeline.agent_runs` (retro runs have no hotel and stay outside it).
- Transactions: claiming a task commits on its own; `agent_runs` rows and snapshots autocommit (they survive a crash and count toward the budget); a task's claims, verifications and `complete_task` / `fail_task` share one transaction.
- Hotel status: `discovered → enriching → verifying → published | needs_review | rejected`.

### 7a. Review notes and unchanged addresses

- **Reviewer notes are read for stated facts.** After `approve`, `correct` or `research_again` the review UI calls `pipeline/note_reader.py` (model role `note_reader`, one `harness/llm.py` call, no tools, input = the reviewer's note only). It returns typed `NoteFacts` (`official_url`, `name`, `postal_code`, each with a quote) and no confidence. Code drops a fact whose quote is not in the note, whose value fails the field's validation, whose attribute is the one just resolved, or that the model reported with two different values. Each survivor becomes a human claim (the reviewer's own source, as `approve`/`correct` do) and the gate runs again, so the claim scores 1.0 like any human claim and an `official_url` promotes its domain. A failed or empty read changes nothing. The street address is not read from notes: a new address goes through its own item.
- **`hotels review backfill-notes`** runs the same step over every past note in `audit.review_events`, attributed to the reviewer who wrote it, once per note; a fact the reviewer already has live is skipped, so reruns add nothing.
- **An address that did not change keeps the system facts.** `approve`/`correct` on `address_line1` retire the reviewer's geo and subway claims and requeue the system step only when the new street line (normalized) differs from the one the system step used (`pick_address`) or no live `geo` exists.
- **A retired claim is not a duplicate.** `ClaimRepo.add` ignores `superseded` claims when it looks for an identical claim, so a requeued role that re-derives the same value makes it live again.

## 8. Harness contracts

- `LLMClient.call(spec) -> CallResult`: only path to the API. Model/effort per role from config (`NYCHOTELS_PROFILE=<name>` merges `config/settings.<name>.toml` over the defaults; the profile is recorded in `pipeline_runs.config`), structured output, retries, timeout, `stop_reason` handling, cost, span, cassette. Agents depend on the `LLM` protocol (`call`, `model_for(role)`); tests use a fake.
- **Local subscription backend** (`harness/llm_cli.py`, `ClaudeCLILLM`): a second `LLM` implementation over `claude -p`, selected only by env `NYCHOTELS_LLM_BACKEND=claude-cli` through `make_llm(settings)` (never in committed config; cassette record/replay and the public chat stay on `LLMClient`). One call = one `claude -p` process with built-in tools off; client tools are rendered into the prompt and a JSON schema forces either `tool_calls` or the typed `final`, so `Agent._loop`, tool validation, the gate and provenance are unchanged. Hosted `web_search` maps to the CLI's WebSearch; other server tools are dropped. `ANTHROPIC_API_KEY`/`ANTHROPIC_AUTH_TOKEN` are removed from the child env; `require_api_key()` accepts the backend. `cost_usd` is the CLI's notional list-price figure, not money (budgets and the spec 23 ledger are a usage proxy). A subscription limit raises `UsageLimitError`, which stops the run; other CLI failures are `api_error` outcomes.
- **Settings shape.** `[models.*]` must bind every *core* `ModelRole`; roles of an optional feature (`domain/roles.py` `FEATURE_MODEL_ROLES`) may be unbound and fail with `MissingConfig` only where used (`Settings.model_settings(role)`). A feature's own `[section]` is registered in `settings.FEATURE_SECTIONS`, may be absent, and is validated where used (`Settings.section(name, model)`), so `hotels site build` needs no chat section. Database logins are `runtime.db_urls: dict[DbRole, str]` (`OWNER` from `DATABASE_URL`, `WEB` from `DATABASE_URL_WEB`, `CHAT` from `DATABASE_URL_CHAT` (spec 19); read with `runtime.db_url(role)`, `MissingConfig` when unset). Env var names are unchanged.
  - `CallSpec`: `agent` (name, for errors such as `CassetteMiss`), `role` (model role), `system`, `messages`, `tools`, `output_model`.
  - `CallResult`: `parsed`, `parse_error`, `content`, `tool_uses`, `stop_reason`, `usage`, `cost_usd`, `latency_ms`, `model`, `replayed`.
  - Refusals: server-side fallbacks on (`fallbacks="default"`, beta `server-side-fallback-2026-07-01`) unless the role sets `server_fallback = false` (no fallback exists for the model; a refusal fails the task). `[pricing]` also holds `web_search_per_1k`; server searches are part of `cost_usd`. A fallback model needs a `[pricing]` row: an unpriced model raises, never costs $0 (Sonnet 5.5 falls back to `claude-sonnet-5`).
  - Errors: `RefusalError(category)`, `MaxTokensError`, `UnexpectedStopError`, all `LLMError` carrying usage and cost.
- `Agent[InputT, OutputT]`: declarative (prompt, tools, `server_tools` (server tool definitions such as capped web search, sent after the client tools), `role` (agent_runs role) + `model_role` (config key: scout and extractor share a role but not a model), `max_turns`, `budget_usd`); manual tool loop; writes one `pipeline.agent_runs` row through `RunLog`; returns typed output or typed failure. Agents never write claims, verifications, summaries or domain data. Snapshots captured by `fetch_page` are provenance, written by `sources`.
  - `AgentContext`: `llm`, `run_log`, `pipeline_run_id`, `task_id`, `hotel_id`. The `ToolContext` (`agent_run_id`, `hotel_id`, `task_id`) is built per run, after the row exists; tool dependencies come by closure.
  - `AgentResult` = `Ok(output)` | `Failed(kind, detail)`; both carry `usage`, `cost_usd`, `turns`, `run_id` (claims attach to it), `trace_id`.
- `Tool`: name, description, args model, handler, `trust`. Untrusted output goes through `untrusted.wrap()`.
- The scout's search tool is a seam with two adapters: server web search (live) and a `FixtureSearch` client tool (tests, evals).
- Scout/extractor split: a **scout** has search + `fetch_page` and returns URLs/snapshot ids; an **extractor** has **no tools** and reads one wrapped snapshot. An explorer scout that ends with no page (none fetched, no reviewer link) is a retryable failure (`scout empty: no page fetched`, `scout_then_extract(require_pages=True)`), so a human sees the hotel only after the last attempt. Room and details scouts may still end empty. `agent_runs.web_search_requests` (migration 021) records server-side searches from the API backend; the `claude -p` CLI reports 0 for its internal WebSearch, so on that backend `output_summary.cli_turns` (the CLI's `num_turns`, summed over the run's calls) is the signal: a schema call with no search is 2 turns, each search round adds one.
- Model roles: `explorer_scout, explorer_extract, details_scout, details_extract, verifier_scout, verifier_extract, room_scout, room_extract, summarizer_scout, summarizer_extract, summarizer, judge, note_reader`, plus the optional feature roles `chat` (the website's chat advisor, `[models.chat]`, feature `chat`) and `retro` (spec 22, `[models.retro]`, feature `retro`) (summarizer scout and extractor are separate roles so their effort and model are tuned like the explorer's). The `review` agent role (spec 18) has no model roles of its own: `review_scout` and `review_extract` use `summarizer_scout` and `summarizer_extract`, with the summarizer's prompts.
- Determinism: snapshot cache + LLM cassette; `--replay` = zero network, zero API calls. The cassette key ignores the random `untrusted.wrap()` boundary token, so a replayed run that re-wraps the same page hits the same recording.
- Config `[harness]`: `untrusted_max_chars` (wrap budget) and `[harness.retry]` (`attempts`, `base_delay_s`, `max_delay_s`, `attempt_timeout_s`); the SDK's own retries are off. `[harness] child_tracing` (default false, claude-cli backend only): enables the Langfuse Claude plugin in each child so it traces to the Langfuse named by the process env `LANGFUSE_*`; the session then persists on disk. Child prompts carry fetched page text, so the owner enables it only for a Langfuse on a machine they trust (a deliberate, owner-approved exception to the off-machine rule below).
- `hotels gather SLUG`: explorer + system step for one hotel (spec 04). Live records `var/cassettes-live/gather/SLUG/` (replaced only when the explorer succeeds) and commits; `--replay` reads that cassette plus the recorded fetch outcomes (`fetches.json`, `sources/fetch_log.py`; bodies stay in the snapshot store) offline, then rolls back. Prints claims, cost and trace URL.
- `hotels run`: a run that starts with no claims and no tasks records `var/cassettes-live/run/` (cassette, fetch log, seeds, decisions). `--replay` (same profile) builds a throwaway database, seeds it, re-registers snapshots from `var/snapshots`, replays that run offline, fails if any decision differs, and drops the database. Resumed runs are not recorded.
- `hotels harness smoke`: toy echo agent (role `explorer`, model role `explorer_scout`), run row kept in memory and printed, not stored. A live run records into `tests/cassettes/smoke/`, replacing it only on success; `--replay` reads it.

## 9. Tracing and logs

One trace per pipeline run per hotel: `pipeline.run → pipeline.hotel → task.<role> → agent.<name> → anthropic.messages.create | tool.<name>`, plus `stage.gate`. Attributes prefixed `nychotels.`. Every span of `hotels run` also carries `langfuse.session.id` (the `pipeline_run_id`, so a Langfuse session is one run), `langfuse.trace.name` (the slug) and `langfuse.trace.tags` (`hotel:<slug>`, `live` or `replay`); the run summary and `explain` print the session. LLM spans come from the SDK. Export OTLP/HTTP to Langfuse; JSONL under `var/logs/` when Langfuse isn't configured. Postgres keeps tokens, cost, latency, status, `trace_id`.


**Environment tag (spec 24):** every span of every trace carries the tag `env:dev` or `env:prod` (merged with the tags `grouped()` sets) and the resource attribute `deployment.environment`. The value comes from `hotels env check`'s classification (`env_check.py`): `prod` when the database is Neon, otherwise `dev`; `init_tracing(env=...)`, default `dev` (replay, tests). The dev self-hosted Langfuse and the prod Langfuse Cloud project are separate; `env check` refuses any mixed setup (Neon with a local Langfuse, a local database with Cloud keys, an unknown host) with exit 2, and runs before every live command.

## 10. Source policy

All outbound requests, geocoders included, go through `sources/fetcher.py`. Hosts listed under `apis` in `config/sources.yaml` are documented APIs: their own rate limit and usage policy apply instead of `robots.txt`. Respect `robots.txt` everywhere else; 1 request / 5 s per domain; per-run cap; cache by URL within TTL; denylist; block private IPs; `[fetch] host_block_limit` (2) consecutive 401/403/429 from one registrable domain make the fetcher refuse that domain (`host_blocked`) for the rest of the run. A failed `fetch` span carries `http_status` and `detail` and is flagged ERROR in Langfuse. Raw bodies in `var/snapshots/`, referenced by `snapshots.storage_uri`.

Open data (confirm URL, license, fields at build time; record in `data/reference/SOURCE.md`): NYC Planning GeoSearch; OSM Nominatim (≤1 req/s); MTA stations (data.ny.gov) and MTA GTFS static (mta.info) — both MTA-published, so this is a consistency check, not true independence, and the provenance page says so; NYC Neighborhood Tabulation Areas; spec 15: NYC DOHMH Restaurant Inspection Results (Socrata `43nn-pn8j`), OpenStreetMap via Overpass (ODbL), Wikidata (CC0), NYS Retail Food Store licenses (data.ny.gov `9a8c-vfzj`). `[apis]` hosts carry a per-host `max_bytes` and `timeout_s` where the defaults are too small.

**Local routing engines (spec 16)** are not third-party fetches: OpenTripPlanner and OSRM run in Docker on the owner's machine (compose profile `routing`, ports on 127.0.0.1, data under `var/routing/`), `routing/` calls them with plain `httpx` at the loopback URLs in `[routing]` (settings reject any other host), and they are never deployed; only stored results are read by the site. Their inputs are open data downloaded by `make routing-build` (not through the fetcher; recorded with hashes in `var/routing/feeds.json`): MTA static GTFS (subway, six bus feeds, LIRR; no MTA branding), Geofabrik New York and New Jersey OSM extracts (ODbL, "© OpenStreetMap contributors"), and a hand-authored AirTrain JFK GTFS from the Port Authority AirTrain JFK page. Licenses and the two open terms questions are in `data/reference/SOURCE.md`.

Walk time: `ceil(haversine_m * 1.3 / 80)`, labelled "estimated".

## 11. CLI

```
hotels db init
hotels seed load FILE --batch bN   # insert only (tags core.hotels.seed_batch); runs no pipeline
hotels seed convert-kaggle CSV [--batch-size 26] [--out data/seed/kaggle]   # spec 11; network: GeoSearch
hotels run [--limit N] [--hotel SLUG] [--queued] [--replay] [--places-only] [--batch bN]   # --batch (spec 23): only that seed batch's hotels, with the [batches] spend caps; gather, verify, gate, aspects (spec 18), then summarize published hotels; --queued: only hotels with a queued or running task
hotels refresh [--limit N] [--hotel SLUG]   # spec 13: re-check accepted claims expiring within [refresh] window_days; spec 18: also the aspects pass for hotels due within that window
hotels review serve                 # http://127.0.0.1:8001 ; /dashboard: local database overview per seed batch, linking to /hotels; /dashboard/batches (spec 23): aggregate batch numbers, server-rendered SVG; not on the site
hotels review backfill-notes        # LIVE: read past reviewer notes, record the facts they state (§7a)
hotels review accept-station SLUG --rank 2|3 --reason TAG [--note TEXT]   # issue #7: accept a left-out 2nd or 3rd subway station (§6)
hotels backfill-stations            # issue #7: record the 3 closest stations of every published hotel; free (§6)
hotels explain SLUG [--json]        # includes the published summary: per statement, citations and checks; review aspects as counts and source domains (spec 18, never text)
hotels eval run [--suite S] [--live [--trials N]] [--record]    # spec 08
hotels eval compare --role R --models a,b [--trials N]          # spec 08, live, report only
hotels eval push [--suite details_gather]                     # spec 27: upsert golden cases as a local Langfuse dataset
hotels eval bench --suite details_gather --name LABEL [--model ID] [--hotel SLUG] [--trials N]   # spec 27, LIVE web + LLM, one Langfuse dataset run, report only
hotels eval diff-runs A B                                       # spec 27: attributes and source domains that differ between two runs
hotels audit report [--batch B] [--json] | backfill     # spec 12
hotels retro run --batch B [--force] | list [--batch B] [--status S] | accept ID [--commit SHA] | dismiss ID --note TEXT   # spec 22 (run is paid: Haiku-scale cost, ~$1 cap); writes var/retro/B.md; ID = unique prefix of 8+ chars
hotels db backup | restore FILE --yes                    # spec 12: pg_dump + tar of var/snapshots; spec 24: onto Neon (target class `neon`) it uses the direct transport with `--no-owner --no-acl`, skips the snapshots tar, then runs `db init` and `db roles`
hotels db roles [--verify]          # spec 24: create login roles pipeline_owner, site_reader, chat_api (passwords from env; idempotent); --verify: grant test as site_reader and chat_api
hotels env check                    # spec 24: print DB host, Langfuse host, profile and their classes; exit 2 on a mixed or unknown setup. Runs first in every live command (run, gather, verify non-replay; eval run --live/--record; eval compare; chat serve; site build; db restore) and in the `make e2e-live` session
hotels harness smoke
hotels gather SLUG [--replay]       # spec 04 live check, one hotel
hotels verify SLUG [--replay]       # spec 05 live check, one hotel
hotels sources fetch URL | locate ADDRESS
hotels sources refresh-places [--only dohmh|osm] [--force]   # spec 15: download place extracts as snapshots
hotels airports compute [--hotel SLUG] [--stale]   # spec 16: estimated airport times (needs the routing engines: make routing-build, make routing-up); also a non-blocking pass of `hotels run` and of a review publish
```

## 12. Evals (spec 08)

- Cases run real pipeline code (`VerifierRunner` / `ExplorerRunner`, `record_check`, `gate.evaluate`) against a throwaway database `<db>_eval_<pid>` (one per case run, so runs never collide), with a fake web: `FixtureSearch` and a fetcher that serves self-authored pages for fictional hotels on `*.example` hosts (`registrable_domain` treats `example`, RFC 2606, as a suffix). `evals/fixtures/sources.yaml` assigns tiers to those hosts; production config never lists them. Only the LLM is replayed or live.
- Modes: replay (default; `tests/cassettes/evals/<suite>/<case>/`; no key; one trial), `--live` (default 3 trials, `--trials N`), `--record` (live, one trial, replaces the cassette only when the case ran to the end).
- Thresholds in `evals/thresholds.toml`. A 100% suite needs every case to pass every trial (pass^k); `extraction_grounding` uses the mean over cases and trials. Spec 18 adds `review_aspects` (100%): the aspects pass for real on the fake web (`AspectCase`, runner `_run_aspects`), graded on the stored rows, the aspect counts and the built hotel page; a permanent test breaks `collapse_sources` and requires the suite to fail. Non-zero exit when a suite is below its floor (1) or the spend cap stopped the run (3).
- Live spend is capped per spec by a `SpendPolicy` in `evals/spend.py` (a cap and its own ledger file under `var/evals/`): $5 each for specs 08 and 09; spec 17's policy, the default, is $2 (its $8 spec cap less the $6 live e2e scenario) counted in `var/evals/spend-spec17.json`. The runner checks the ledger before every live call; a later spec adds a policy.
- `evals/results/latest.json` is the deterministic replay summary (no dates or costs, so a clean re-run changes nothing); live and record runs write one file per suite, `evals/results/live/<suite>.json` (cost, latency, date, trials); a run replaces only the suites it ran, so one spec's live baseline survives another's.
- `hotels eval compare --role R --models a,b` runs `verifier_planted_false` live once per model with only role R swapped; a model other than the configured one runs without the server-side refusal fallback and needs a `[pricing]` row.
- Spec 27 adds `details_gather`, a **live-web benchmark** (not a gated suite: no floor, never in replay, the hook or `make check`): golden hotels in `evals/cases/details_gather/*.yaml` are pushed to a local Langfuse dataset over REST (`httpx`, localhost only); `eval bench` runs the real details pass (explorer, verifier, gate) per hotel in a throwaway DB with real search and fetch, and records one Langfuse dataset run linked to the pipeline traces. Scores are code (`value_match`, `coverage`, `accept_rate`, `not_found_correct`, `provenance_ok`, `official_source`, `domain_precision`, fetches, cost, latency); run metadata carries the fetched source URLs, domains and search queries, never page text, snippets or excerpts. Spend counts against `SPEC27_POLICY` (proposed $3, `var/evals/spend-spec27.json`). Bench runs are tagged `bench`, `run:<name>`, `model:<id>`, `git:<sha>`.
- Local gate (CI deferred): `scripts/hooks/pre-commit` (installed by `make hooks`) runs `make check` and the replay evals without credentials; with Postgres down it fails and says `make db-up`.


## 13. Summaries (spec 09)

- **Flow** (`agents/summarizer/summarize.py`, writes nothing): stored observations (spec 18: `private.observations` in the window, with the pages they cite; the editorial scout and observation extractor now belong to the aspects pass, `agents/review/`, and a summary run makes no scout or extractor call; a hotel without a succeeded `review` run is skipped as `aspects pending`) -> eligibility (code) -> tool-less writer (accepted facts and eligible themes' paraphrases only, inside an untrusted block; never page text or quotes) -> checks per statement -> failing statements get one rewrite with the code's reason (never page text) -> still failing: dropped.
- **Enums.** Themes `location, transit, rooms, noise, service, cleanliness, amenities, dining, views, value, accessibility`, stored in `summary_statements.section` (`facts` for fact-only statements). Stance `positive | negative | neutral`.
- **Eligibility** (`eligibility.py`, pure): sources are counted with `domain/collapse.py` (the same syndication collapse as scoring: identical excerpts of `syndication_min_words`+ words on different domains are one source). A theme needs >= 2 sources, or 1 source plus an accepted claim by code map (`transit` <-> `lines`/`walk_minutes`; `location` <-> `neighborhood_id`/`geo`). A theme with both positive and negative observations is contested: the writer is told and the judge checks mixed wording.
- **Checks, in order**: citations (code: fact ids are offered facts; a theme is an offered eligible theme; `facts` needs a fact; theme statements cite one editorial snapshot per page, with the quote as private excerpt); originality (code, `originality.py`: no shared 6-word sequence or 40-char substring with any source page, accepted claim values masked first); numbers (code, `numbers.py`: digits and number words must equal an accepted value); grounding (the `judge` role, its own prompt, never the writer's; returns `grounded: bool` + reason per statement, no numbers; evidence quotes only in an untrusted block). `grounding_score` = grounded verdicts / verdicts, computed in code.
- **Storage** (`pipeline/summaries.py`, `SummaryRepo`): surviving statements (target 3-6, publish whatever survives, >= 1) are stored in one transaction as the new `published` summary version, the previous one `superseded` (a draft is never visible). `headline` NULL; `body_md` = statements as bullets; `template_version` = writer prompt version; `agent_run_id` = the writer run. Statement citations are `claim_id` (fact) or `snapshot_id` + private `excerpt` (editorial). Zero survivors: no summary row, and the hotel is not retried until an accepted claim changes (migration `002_summary_queue_retry.sql` replaces `v_queue_summary`: a `succeeded` summarizer run newer than the hotel's latest accepted-claim change suppresses it). An agent failure leaves the latest run `failed`, which does not suppress: the next run retries, paying only for the calls that failed.
- **Re-trigger** (spec 18): observations are summarizer input, so `v_queue_summary` also re-queues a published hotel when the newest in-window observation in a theme the published summary used (any theme when it has no summary) is newer than the summary; the suppression rule uses the same combined latest-input time. Aspects, their recomputation and observations aging out never re-trigger.
- **Run**: `hotels run` summarizes the hotels in `v_queue_summary` after the aspects pass, in slug order, under the run budget; `--hotel` and `--limit` apply. Recordings of `hotels run` made before spec 09 contain no summarizer calls and cannot be replayed; record again (likewise those made before spec 18, which contain summarizer scout and extractor calls).
- **Eval suite** `summary_grounding` (threshold 100%): declared accepted facts + fake web; the summarizer agents run for real (replay/live), graders are code. The live spend ledger is per spec (`var/evals/spend-spec09.json`, $5).

## 14. Audit trail (spec 12)

- Schema `audit` (migration `005_audit_trail.sql`), append-only (no UPDATE/DELETE grant; `pipeline.forbid_mutation` triggers for the owner role): `claim_events` (written by trigger `claims_audit` on `evidence.claims`, one row per insert and per status/confidence change; context via transaction-local settings `nychotels.actor|trace_id|decision_id|scoring_version`, set by `audit/context.py` in the gate (`gate`), worker (`worker`) and review code (the reviewer id); otherwise actor `system`), `review_views` (one row per GET of a review item), `review_events` (one row per review action, written by `pipeline/review/actions.py` with the reason tag and, for `correct`, the code-computed `auto_class`: `agent_had_it | agent_wrong | agent_missing`).
- The gate appends its `onboarding_decisions` row before updating claims (same transaction) so claim events carry `decision_id`.
- Views `ops.v_batch_kpis` (primary KPI: human claims per published hotel, per `seed_batch`), `ops.v_field_interventions`, `ops.v_domain_corrections`. `app_web` has no access to `audit` or `ops`.
- Spec 23 adds `ops.v_batch_spend` and the aggregate `ops.v_dash_funnel|v_dash_batch_kpis|v_dash_verification_rates|v_dash_cost|v_dash_latency` (migration `020`, explicit `SELECT` to `app_pipeline` only), read by the review UI's `/dashboard/batches`. No hotel id, name, claim value or text column.
- Audit data is never read back into prompts, config or policy. The retro agent (spec 22) turns aggregates of it into findings for the owner; only the owner's own commit changes anything.
- Backups: `hotels db backup` writes `var/backups/<UTC ts>.dump` (pg_dump -Fc via the compose `db` container) and `<ts>.snapshots.tar`; `restore FILE --yes` restores both.
