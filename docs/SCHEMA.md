# NYC Hotels — Database Schema

Postgres 16. `db/schema.sql` is the source of truth (MVP subset only; later objects arrive as `db/migrations/NNN_*.sql`); `src/nychotels/store/models.py` (SQLAlchemy 2.0) mirrors it and `tests/test_schema.py` fails if they drift.

## MVP subset

This document is the **target design**. The MVP builds only part of it; [`plan/00-architecture.md`](plan/00-architecture.md) §2–§6 is authoritative for what ships and for the fixes to this design (`system` role, verifier excerpt, view changes, public provenance view).

| Schema | In MVP | Later (spec) |
|---|---|---|
| `core` | neighborhoods, hotels, nearby_places, brands (spec 13), room_types (spec 14), hotel_airport_access (spec 16) | hotel_external_ids (11), renovations (dropped, spec 14), hotel_fees and tax_rules (dropped, spec 17: fee columns on `hotels`, taxes in config), rate_observations (dropped, spec 17); `cities` not planned until a second city |
| `evidence` | field_policies, sources, snapshots, claims, verifications | — |
| `private` | observations (spec 18) | raw_reviews and review_cursors dropped: no guest reviews (spec 18) |
| `pipeline` | pipeline_runs, tasks, agent_runs, review_queue, onboarding_decisions, research_hints (spec 07, migration) | — |
| `content` | hotel_summaries, summary_statements, statement_citations, review_aspects (spec 18), view `v_chat_search` (read by the website's chat) | — |
| `ops` | — | views (18), eval tables (15), retro_findings (19) |

| Agent | In MVP | Later (spec) |
|---|---|---|
| Orchestrator, Gate | code | — |
| Exploration | identity for seeded hotels | discovery (11) |
| Location | deterministic `system` step (geo, neighborhood, subway) | LLM places agent (17) |
| Verification | yes, claim-aware, code sets verdict | — |
| Summarization | accepted claims + stored editorial observations (spec 18) | — |
| Room / Review | editorial pages, no guest reviews (14, 18) | — |
| Retro / Pricing | — | 19 / 21 |

The sections below describe the full target design. `db/schema.sql` was trimmed to the MVP in spec 01; where they differ, the SQL and the architecture doc win.

## The core idea: claims, not columns

Agents never write facts straight onto a hotel. They write **claims**:

> *source S (fetched at T) says attribute A of entity E has value V*

A **verifier** run checks each claim against a source on a **different domain** and writes a **verification**. The **onboarding gate** scores claims against `evidence.field_policies` and copies **accepted** claims onto the domain columns (`core.hotels.room_count`, `core.room_types.sq_ft_min`, …). So every published value traces back to a claim, its snapshot (URL + retrieved-at), the gatherer run, the verifier runs and their trace IDs.

Postgres enforces this, not convention:

| Invariant | Mechanism |
|---|---|
| Claims only target known fields | FK `claims(entity_type, attribute)` → `field_policies` |
| Only verifier agents can verify | trigger `verifications_independent`: `system` claims need a `system` run, all others a `verifier` run |
| Verification needs an independent source | same trigger: evidence domain ≠ claim's source domain |
| One published value per field | partial unique index `claims_one_accepted_uq` |
| Gate decisions can't be rewritten | `onboarding_decisions` is append-only (UPDATE/DELETE raise) |
| 3 failures → human review | `pipeline.fail_task()` escalates and inserts into `review_queue` |
| Observation text never reaches the site/chatbot | `private` schema; `app_web` / `app_chat` roles have no grant (spec 18) |

## Schema map

| Schema | Tables | Purpose |
|---|---|---|
| `core` | cities, neighborhoods, brands, tax_rules, **hotels**, hotel_external_ids, room_types, renovations, nearby_places, hotel_fees, rate_observations | Published domain entities (projection of accepted claims) |
| `evidence` | field_policies, sources, snapshots, **claims**, **verifications** | Provenance and verification |
| `private` | observations (spec 18) | Editorial observations: private paraphrase and quote per page (input only; never granted to `app_web`) |
| `pipeline` | pipeline_runs, **tasks**, **agent_runs**, review_queue, onboarding_decisions, research_hints | Orchestration, run telemetry, HITL, audit |
| `content` | review_aspects, hotel_summaries, summary_statements, statement_citations; view `v_chat_search` | Original output: summaries with per-statement citations; full-text corpus the website's chat reads |
| `ops` | eval_cases, eval_runs, eval_results, retro_findings; views `v_batch_kpis`, `v_field_interventions`, `v_domain_corrections` (spec 12); `v_batch_spend`, `v_dash_funnel`, `v_dash_batch_kpis`, `v_dash_verification_rates`, `v_dash_cost`, `v_dash_latency` (spec 23, aggregate only, `app_pipeline` SELECT) | Evals in CI, retro agent output, audit KPIs |
| `audit` | claim_events, review_views, review_events | Append-only audit trail (spec 12): claim status changes (trigger), review views and actions |

## Entity relationships (core path)

```mermaid
erDiagram
  hotels ||--o{ room_types : has
  hotels ||--o{ nearby_places : has
  hotels ||--o{ hotel_fees : has
  hotels ||--o{ rate_observations : priced_by
  hotels ||--o{ claims : "evidence for"
  field_policies ||--o{ claims : governs
  snapshots ||--o{ claims : "cited by"
  sources ||--o{ snapshots : fetched_as
  claims ||--o{ verifications : checked_by
  agent_runs ||--o{ claims : gathered
  agent_runs ||--o{ verifications : verified
  tasks ||--o{ agent_runs : "attempt = run"
  hotels ||--o{ onboarding_decisions : audited_by
  hotels ||--o{ hotel_summaries : described_by
  hotel_summaries ||--o{ summary_statements : contains
  summary_statements ||--o{ statement_citations : "grounded by"
  claims ||--o{ statement_citations : cited
  conversations ||--o{ messages : contains
  messages ||--o{ message_citations : "grounded by"
  hotels ||--o{ message_citations : cited
  conversations ||--o{ shortlist_items : shortlists
```

`claims.entity_id` is polymorphic (points at `hotels`, `room_types`, `nearby_places`, `hotel_fees` or `renovations` depending on `entity_type`), so it has no FK. `claims.hotel_id` always does.

## Lifecycles

**Hotel** (`core.hotel_status`):
`discovered → enriching → verifying → published` · below threshold or conflicted → `needs_review` · TTL expiry → `stale` (re-verify, stays live) · `rejected`

**Claim** (`evidence.claim_status`):
`pending → verified | conflicted | insufficient → accepted | rejected` · when a newer claim is accepted → `superseded`
On accept the gate sets `expires_at = clock start + field_policies.ttl_days`, where the clock starts at the later of `observed_at` and the newest supporting verification (spec 13), so a fresh supporting check renews it.

**Child entities** (room types, nearby places, fees, renovations): a gatherer inserts a `candidate` row with identity only (e.g. room name). Attribute columns stay NULL until claims are accepted; the row becomes `verified`.

**Task** (`pipeline.task_status`): `queued → running → succeeded`; on failure `fail_task()` re-queues with exponential backoff (30s · 2^attempt) until `max_attempts` (3), then `escalated` + review-queue row.

## How the diagram maps to tables

Each agent starts with fresh context: its only input is a `tasks.payload`. The orchestrator builds the queue by reading the `pipeline.v_queue_*` views and inserting tasks with an `idempotency_key` (only one *live* task per key, so re-running the orchestrator is safe).

| Agent | Queue source | Reads | Writes |
|---|---|---|---|
| Orchestrator | all `v_queue_*` views, `agent_runs` | tasks, runs | `tasks`, `pipeline_runs` |
| Exploration | active `neighborhoods` | `hotels.dedupe_key`, `hotel_external_ids` | `hotels` (status `discovered`), identity `claims` |
| Places *(code, no LLM; replaces Location, spec 15)* | `v_queue_places` | hotel geo, downloaded DOHMH / OSM / Wikidata / NYS snapshots | `nearby_places` (candidate), `claims`, cross-check `verifications` |
| Review *(spec 18: editorial pages, no guest reviews; run directly, not a task)* | `v_queue_aspects` (role `review`, agents `review_scout`, `review_extract`) | `private.observations` (covered pages) | `private.observations`, `content.review_aspects` |
| Room | `v_queue_room` (spec 14) | — | `room_types`, `hotels.last_renovation_year`, `claims` |
| Pricing *(not in diagram, needed for all-in price)* | `v_queue_enrichment` (role `pricing`) | — | `hotel_fees`, `rate_observations`, `claims` |
| Verification | `v_queue_verification` | `claims` + `evidence_excerpt` | `snapshots`; `verifications` via `evidence/record.py` |
| Gate *(deterministic code, not an LLM)* | `v_queue_gate`, `v_queue_reverify` | `claims`, `verifications`, `sources`, `field_policies` | claim status, domain columns, `hotels.status`, `onboarding_decisions`, `review_queue` |
| Summarization (migration 002 refines the view: a finished summarizer run newer than the latest accepted claim suppresses a hotel that produced no summary) | `v_queue_summary` | accepted claims, `private.observations` (spec 18; replaces the in-memory scout) | `hotel_summaries`, `summary_statements`, `statement_citations` |
| Retro *(spec 22: `hotels retro run --batch B`, tool-less, no web)* | owner, after a batch | structured signals only: `audit.review_events` (no `note`), `ops.v_batch_kpis`, `pipeline.tasks`, `pipeline.agent_runs` (no `error`), `evals/results/latest.json`; per-domain counts via claim and source domain | `ops.retro_findings`, one `agent_runs` row (role `retro`, `hotel_id` null) |

Every row an agent writes carries `agent_run_id`; every `agent_runs` row carries `trace_id`/`span_id` (OTel). Full prompts and tool I/O live in the tracing backend, joined on `trace_id`; Postgres holds tokens, cost, latency and status for dashboards.

## Gate scoring inputs

`pipeline/scoring.py` reads each claim with its source and verifications and counts independent sources after collapsing identical excerpts. Suggested rule for the target design (MVP rules: architecture §6; recorded in `onboarding_decisions.reasons`):

- `contradictions > 0` → `conflicted` → review queue (`conflict`)
- `independent_sources < min_sources` → review queue (`single_source`)
- `confidence < threshold` → review queue (`low_confidence`)
- optional `official_url` with no accepted claim, while the hotel is in review → review queue (`conflict`/`low_confidence` with claims, `missing` without); never blocks publishing
- otherwise `accepted`. Hotel publishes when every `required` policy has an accepted claim; `hotels.confidence` = min over required fields.

Seeded policies live at the bottom of `schema.sql`. Tune thresholds and TTLs there (prices: 30 days, transit lines: 90, identity: 365).

## Prices

Nightly rates change over time, so they aren't claims. `core.rate_observations` stores each observed base rate with its snapshot. `content.v_price_bands` publishes p25/p50/p75 **all-in** prices only when the last 30 days have observations from ≥ 2 domains:

`all_in = (base + mandatory per-night fees) × (1 + Σ percent taxes) + Σ flat per-night taxes`

Fees come from verified `hotel_fees`; taxes come from `core.tax_rules` (dated, so rate changes keep history).

## Observability views (`ops`)

`v_hotel_funnel` (hotels by status) · `v_pipeline_run_stats` (runs, failures, cost, p95 latency, **cost per onboarded hotel**) · `v_verification_rates` (support/contradiction rate by attribute) · `v_chat_daily` (conversations, cost, hand-off rate, cost per hand-off). Point Grafana/Metabase at these.

**Explain this decision** = `onboarding_decisions` (latest for the hotel) → `claim_ids` → `claims` + `snapshots/sources` → `verifications.rationale` → `agent_runs.trace_id` → tracing UI.

## Details and refresh (spec 13)

- `core.brands(id, name unique, parent_id → brands, loyalty_program, official_domains text[], aliases text[])`: seeded from `config/brands.yaml` (upsert by name, parents first) by `hotels db init`; includes an `independent` row. `app_pipeline` reads and writes it.
- `core.hotels`: `brand_id → core.brands`, `room_count int CHECK > 0`, `check_in_time time`, `check_out_time time`, `pets_allowed core.pets_policy` (`yes | no | service_animals_only`). All optional, projected only by the gate.
- `field_policies`: `brand`, `room_count` (TTL 365), `check_in_time`, `check_out_time`, `pets_allowed` (TTL 180); owner `details`, not required, `min_sources` 2, threshold 0.85.
- `pipeline.v_queue_reverify(hotel_id, claim_id, entity_type, entity_id, attribute, owner_role, expires_at)`: accepted claims of published hotels expiring within the window (GUC `nychotels.refresh_window_days`, default 14); skips hotels with a live verifier/explorer/details/system task or a refresh task finished within 7 days.
- `content.v_published_hotels` appends `brand`, `loyalty_program`, `room_count`, `check_in_time`, `check_out_time`, `pets_allowed`.

## Fees (spec 17)

- Enum `core.fee_kind`: `none | per_night | per_stay`.
- `core.hotels`: `mandatory_fee_kind`, `mandatory_fee_amount_usd numeric(7,2)`, `mandatory_fee_name text`, `pet_fee_kind`, `pet_fee_amount_usd numeric(7,2)`, `pet_fee_name text`. All optional, projected only by the gate (and NULLed on un-accept). CHECK `hotels_mandatory_fee_consistent` / `hotels_pet_fee_consistent`: kind NULL implies amount and name NULL; `none` implies amount NULL; `per_night`/`per_stay` imply amount > 0.
- `field_policies`: `mandatory_fee`, `pet_fee`; owner `details`, not required, `min_sources` 2, threshold 0.85, TTL 90.
- `content.v_published_hotels` appends the six fee columns (`app_web` keeps SELECT on the view; no excerpt reaches it). Taxes are config (`config/tax_rules.yaml`), not tables.

## Review aspects (spec 18)

- `private` schema: nothing in it is granted to `app_web` (no USAGE). `app_pipeline` has USAGE, SELECT and INSERT on `private.observations`; rows are never edited or deleted.
- `private.observations(id identity, hotel_id → hotels, theme content.review_theme, stance private.observation_stance, snapshot_id → snapshots, paraphrase, evidence_quote, agent_run_id → agent_runs, observed_at default now())`: `paraphrase` and `evidence_quote` are private; CHECK `length(evidence_quote) >= 8`; the quote is literally in its snapshot (checked at write by `store/observation_repo.py`). Unique on `(hotel_id, snapshot_id, theme, stance, md5(evidence_quote))` (a page may be cited for two hotels; one quote may carry two stances for two themes or the same theme).
- `content.review_theme` has the eleven summarizer themes; `private.observation_stance` is `positive | negative | neutral`; `pipeline.agent_role` gains `review`.
- `content.review_aspects(hotel_id, theme, positive, negative, neutral, sources, contested, computed_at, PK (hotel_id, theme))`: counts of independent sources per theme, computed by code (`domain/aspects.py`); only themes with `sources >= 2` have a row (CHECK). `app_pipeline` has full DML; `app_web` has no grant on the table.
- Views: `content.v_published_review_aspects` (published hotels; counts only); `content.v_public_aspect_sources` (published hotels; domain, URL, trust tier and retrieval date of the in-window pages behind each shown theme, excluding the hotel's own and its brand's domains; no stance, paraphrase or quote); `pipeline.v_queue_aspects` (published hotels with the start of the latest succeeded `review` run). The window is the session setting `nychotels.review_window_days` (default 730); the pipeline and the site build set it from `[reviews] window_days`. `pipeline.v_queue_summary` is replaced: observations in a theme the published summary used (any theme without a summary) re-queue a hotel. `app_web` reads the two content views only.

## Rooms (spec 14)

- `core.room_types(id, hotel_id → hotels, name, sq_ft_min, sq_ft_max, bed_config core.bed_config, max_occupancy, status core.entity_status, UNIQUE(hotel_id, name))`: a room agent inserts a `candidate` with its name; the gate projects accepted values and sets `verified` when `name` and `sq_ft` are accepted. `app_web` has no grant on it: `content.v_published_room_types` (verified types of published hotels) only.
- `core.hotels.last_renovation_year smallint`, optional, projected by the gate. `core.renovations` is not built (one column instead).
- `core.bed_config`: `king, queen, two_queens, double, two_doubles, twin, two_twins, bunk, other`. `evidence.entity_type` gains `room_type`; `pipeline.agent_role` gains `room`; `pipeline.v_queue_room` (published, accepted `official_url`, no room task in 90 days).

## Local places (spec 15)

- `core.place_kind` gains `restaurant, cafe, bar, attraction, grocery`; `pipeline.agent_role` gains `places` (migration 010). `core.nearby_places` gains `category_detail text`, `inspection_grade char(1) CHECK (A, B, C)`, `inspection_date date` (migration 011). `UNIQUE (hotel_id, kind, name)` stays (until migration 022, see Subway stations).
- `evidence.field_policies` gains `authority_of_record boolean`; rows `category_detail`, `inspection_grade` (owner `places`, optional, `min_sources` 1, threshold 0.85, TTL 90, authority true); `walk_minutes` TTL 90.
- Trigger `verifications_independent` generalised: a `system` or `places` run verifies only claims authored by a `system` or `places` run; others need a `verifier` run.
- `pipeline.v_queue_places` (published hotels with accepted `geo`, no `places` task in 90 days); `v_queue_verification` skips system-class authors; `v_queue_summary` is triggered only by subway place claims (since migration 022, the closest station's); `v_queue_reverify` adds `place_kind`; `content.v_published_places(hotel_id, place_id, kind, name, category_detail, inspection_grade, inspection_date, walk_minutes)` (verified places with a live accepted `walk_minutes`, published hotels); `content.v_public_provenance` appends `place_kind`, `place_name`.
- Grants: `app_pipeline` on `v_queue_places`; `app_web` on `v_published_places` and `v_public_provenance` only.

## Airport access (spec 16)

Derived values, not claims: computed by code from the hotel's accepted `geo` (`hotels.lat`/`lng`) with local routing engines, outside claims, verifier and gate. No `claim_events` rows; the row's own `computed_at`, `method_version`, `feed_versions`, `reference_departure` are the record.

- Enums `core.airport ('jfk','lga','ewr')`, `core.access_mode ('transit','car')` (migration 012, same file as the table).
- `core.hotel_airport_access`: PK `(hotel_id, airport, mode)`; `hotel_id` FK `core.hotels` (cascade); `minutes int` (CHECK `NULL OR > 0`); `transfers int` (CHECK `NULL OR >= 0`); `route_summary text`; `geo_lat`, `geo_lng numeric not null` (the accepted coordinates used: staleness input and provenance); `computed_at timestamptz`; `method_version text`; `feed_versions jsonb` (feeds, OSM extracts, engine image tags, with versions/dates/hashes, reference date); `reference_departure timestamptz`. CHECK `airport_access_minutes_rule`: the EWR transit row has `minutes IS NULL` (text-only by owner decision), every other row `minutes IS NOT NULL`.
- `content.v_hotel_airport_access(hotel_id, airport, mode, minutes, transfers, route_summary, computed_at, method_version, feed_versions, reference_departure, geo_lat, geo_lng)`: published hotels only; no snapshot or excerpt columns exist.
- Grants: `app_pipeline` SELECT, INSERT, UPDATE, DELETE on the table (the rows of a hotel are replaced in one transaction by `pipeline/airports.py`, the only writer) and SELECT on the view; `app_web` SELECT on the view only, none on the table.

## Audit trail (`audit`, spec 12)

- `claim_events(id, claim_id, hotel_id, attribute, old_status, new_status, old_confidence, new_confidence, scoring_version, decision_id, trace_id, actor, at, backfilled)`: written by trigger `claims_audit` on every `evidence.claims` insert and status/confidence change. No FKs.
- `review_views(id, review_queue_id, hotel_id, actor, viewed_at)`; `review_events(id, review_queue_id, hotel_id, attribute, action, chosen_claim_id, human_claim_id, human_value, rejected_claim_ids, reason_tag, note, auto_class, first_viewed_at, resolved_at, closed_item_ids, actor, backfilled)`.
- `action`: approve, correct, add_hint, reject_hotel, retry_task, deactivate_hint. `reason_tag`: agent_wrong_value, agent_right_insufficient_sources, stale_source, name_variant, source_conflict, not_found_online, other (text + CHECK). `auto_class`: agent_had_it, agent_wrong, agent_missing.
- Append-only: `app_pipeline` has INSERT and SELECT only; `BEFORE UPDATE OR DELETE` triggers raise for the owner role.

## Retro findings (`ops.retro_findings`, spec 22)

- `ops.retro_findings(id uuid pk default gen_random_uuid(), batch text, category text, title text, recommendation text, evidence jsonb, eval_case_skeleton jsonb, status text default 'open', decided_at timestamptz, note text, applied_commit text, agent_run_id uuid, created_at timestamptz default now())`. `category` CHECK in `prompt, source_tier, comparator, threshold, eval_case, other`; `status` CHECK in `open, accepted, dismissed`; `evidence` is `{signal_ids: [...], trace_ids: [...]}` with CHECK `jsonb_array_length(evidence->'signal_ids') >= 1`. Index `(batch, status)`.
- Trigger `retro_findings_guard`: rows whose status is not `open` cannot be deleted; `batch, category, title, recommendation, evidence, eval_case_skeleton` cannot change after insert.
- `pipeline.agent_role` gains `retro` (migration 018, own file). Grants: `app_pipeline` SELECT, INSERT, DELETE, and UPDATE on `status, decided_at, note, applied_commit` only; `app_web` none.

## Subway stations (issue #7, migration 022)

A hotel has up to three subway rows in `core.nearby_places`: the 3 station complexes closest to it. A 4th never replaces one that fails.

- **Columns.** `mta_complex_id text` (the station's identity) and `distance_m numeric(7,1)` (straight-line metres from the hotel: ordering only, never shown, in no public view). Rank is not stored: it is the order of `distance_m`. `distance_m` is set only while the station is among the 3.
- **Uniqueness** (replaces `UNIQUE (hotel_id, kind, name)`): partial unique indexes `nearby_places_station_uq (hotel_id, mta_complex_id) WHERE kind = 'subway_station'` and `nearby_places_name_uq (hotel_id, kind, name) WHERE kind <> 'subway_station'`. Two complexes can share a name, so they are two rows.
- **Retirement.** A station that leaves the 3 keeps its row, loses `distance_m` and has its claims superseded. A returning station reuses its row. A pre-022 row (no complex id) is adopted by the closest candidate of the same name.
- **`core.v_closest_station(hotel_id, place_id)`**: the one definition of a hotel's closest station, ordered by `distance_m NULLS LAST, mta_complex_id, walk_minutes, id`. A measured row counts even without claims, so a rejected closest station is never replaced by the 2nd; an unmeasured (pre-022) row counts only while it has a live claim. SELECT to `app_pipeline` only.
- **Verified.** A station row is `verified` only when both `lines` and `walk_minutes` are accepted. Only the closest is required to publish; a failing 2nd or 3rd stays `candidate` and raises no review item (`hotels review accept-station` accepts it).
- **`content.v_published_hotels`**: `nearest_subway` is the first verified station by distance; new last column `subway_stations`, a JSON array of the verified stations, nearest first, entries `{name, lines, walk_minutes, place_id}` (`place_id` since migration 023: `core.nearby_places.id`, never NULL, stable per station complex), `[]` when none. Existing columns keep their names and shapes.
- **`content.v_public_provenance`**: a station fact names its station in `place_name`; migration 023 appends the last column `place_id uuid`, the `nearby_places` row of a place fact (station or other place; matches `subway_stations[].place_id` and `v_published_places.place_id`), NULL for every other row. Two same-named stations are told apart by `place_id`. A left-out station that is still among the 3 keeps its facts listed with their status; a retired station's superseded claims are not listed.
- **`pipeline.v_queue_summary`** (queue rule): among place claims only the closest station's re-queue a summary, and the summary input holds no other station.
- **Trigger `claims_touch`** (on `evidence.claims`): fires only `WHEN (OLD.* IS DISTINCT FROM NEW.*)`, so a gate run that rewrites a claim unchanged does not bump `updated_at` and re-queue the hotel.

## Roles

| Role | Access |
|---|---|
| `app_pipeline` | read/write all schemas (`private`: observations SELECT + INSERT only); `audit`: INSERT + SELECT only; `ops` views: SELECT; `ops.retro_findings`: SELECT, INSERT, DELETE, UPDATE of the four decision columns |
| `app_web` (static site build) | published `core` / `content` tables + views; nothing else (no USAGE on `private`) |
| `app_chat` | the website's chat API | SELECT on `v_published_hotels`, `v_published_room_types`, `v_published_places`, `v_hotel_airport_access`, `v_published_review_aspects`, `v_chat_search`. Its grants on the `chat` tables are in the website repo |

Roles are `NOLOGIN`. `hotels db roles` (spec 24) creates the login roles that inherit them: `pipeline_owner` in `app_pipeline` (`hotels run`, review UI, retro), `site_reader` in `app_web` (site build), `chat_api` in `app_chat` (the website's chat API). Passwords come from `PIPELINE_OWNER_PASSWORD`, `SITE_READER_PASSWORD`, `CHAT_API_PASSWORD`. `hotels db roles --verify` checks that `site_reader` and `chat_api` are denied `SELECT` on `evidence`, `private`, `audit`, `ops` and every `pipeline` table, that neither can write outside `chat` (`site_reader`: nowhere), and that each can read its views.

## Conventions

- PKs: `uuid` (`gen_random_uuid()`) for entities agents create; identity `bigint` for high-volume logs; `smallint`/`int` identity for small lookups.
- All timestamps are `timestamptz`; `updated_at` is maintained by trigger.
- Money is `numeric(10,2)`; LLM cost is `numeric(12,6)` USD.
- `trace_id char(32)` / `span_id char(16)` are OTel hex IDs.
- Postgres enums mirror the Python `StrEnum`s in `models.py`. To add a value: `ALTER TYPE … ADD VALUE` in a migration, then add it to the enum class.

## Getting started

```bash
make bootstrap db-up        # uv sync; Postgres 16 on localhost:5433
uv run hotels db init       # schema.sql once, then pending db/migrations/*.sql
make check                  # tests create and drop their own hotels_test database
```

Migrations are plain SQL files `db/migrations/NNN_name.sql`, applied in order and recorded in `public.schema_migrations` (no Alembic).

| Migration | Spec | Change |
|---|---|---|
| `001_research_hints.sql` | 07 | `pipeline.research_hints` |
| `002_summary_queue_retry.sql` | 09 | replaces `pipeline.v_queue_summary` |
| `003_seed_batch.sql` | 11 | `core.hotels.seed_batch text` (which `seed load --batch` inserted the hotel; set on insert only; existing rows backfilled `seed20`). No new grants; `app_web` views unchanged |
| `004_review_reason_missing.sql` | official URL promotion | `pipeline.review_reason` gains `missing` (no claim for the optional `official_url`; opened by the gate while a hotel awaits review) |
| `005_audit_trail.sql` | 12 | `audit` schema (see Audit trail) |
| `006_agent_role_details.sql` | 13 | `pipeline.agent_role` gains `details` (own file: a new enum value is usable only after commit) |
| `007_details_refresh.sql` | 13 | `core.pets_policy` enum; `core.brands`; `core.hotels.brand_id, room_count, check_in_time, check_out_time, pets_allowed`; five optional `field_policies` rows; `v_queue_enrichment` adds `details`; new `pipeline.v_queue_reverify`; `content.v_published_hotels` appends the new columns; grants |
| `008_agent_role_room.sql` | 14 | `pipeline.agent_role` gains `room`; `evidence.entity_type` gains `room_type` (own file) |
| `009_room_types.sql` | 14 | `core.bed_config`; `core.room_types`; `core.hotels.last_renovation_year`; five optional `field_policies` rows; `pipeline.v_queue_room`; `v_queue_summary` replaced; `content.v_published_room_types`; `v_published_hotels` and `v_public_provenance` extended; grants |
| `010_agent_role_places.sql` | 15 | `pipeline.agent_role` gains `places`; `core.place_kind` gains five kinds (own file) |
| `011_local_places.sql` | 15 | `nearby_places` columns; `field_policies.authority_of_record` and two rows; trigger generalised; `v_queue_places`; queue views replaced; `v_published_places`; `v_public_provenance` replaced; grants |
| `012_airport_access.sql` | 16 | enums `airport`, `access_mode`; `core.hotel_airport_access`; `content.v_hotel_airport_access`; grants |
| `013_fees.sql` | 17 | enum `core.fee_kind`; six `core.hotels` fee columns with CHECKs; two optional `field_policies` rows; `content.v_published_hotels` appends the six columns |
| `014_agent_role_review.sql` | 18 | `pipeline.agent_role` gains `review` (own file) |
| `015_review_aspects.sql` | 18 | `private` schema; enums `content.review_theme`, `private.observation_stance`; `private.observations`; `content.review_aspects`; views `v_published_review_aspects`, `v_public_aspect_sources`, `v_queue_aspects`; `v_queue_summary` replaced; grants |
| `018_agent_role_retro.sql` | 22 | `pipeline.agent_role` gains `retro` (own file) |
| `019_retro_findings.sql` | 22 | `ops.retro_findings`, its guard trigger and grants (see Retro findings) |
| `021_agent_run_web_searches.sql` | scout-empty fix | `pipeline.agent_runs.web_search_requests integer NOT NULL DEFAULT 0`: server-side searches (the `claude -p` backend searches inside the call, so `tool_calls` does not count them); telemetry only |
| `022_subway_stations.sql` | issue #7 | `core.nearby_places.mta_complex_id, distance_m`; station uniqueness by complex; `core.v_closest_station`; `content.v_published_hotels` (`nearest_subway` by distance, appends `subway_stations`); `v_queue_summary` replaced; `claims_touch` recreated (see Subway stations) |
| `023_station_place_id.sql` | issue #7 | `content.v_published_hotels` (`subway_stations` entries gain `place_id`); `v_public_provenance` appends `place_id` (see Subway stations) |

## Open decisions

- **PostGIS**: `neighborhoods.boundary` is GeoJSON and hotels use lat/lng numerics. Switch to `geometry` when you need point-in-polygon or radius queries.
- **Raw snapshot storage**: `snapshots.storage_uri` assumes object storage (R2/S3) keyed by `content_hash`. Keeping bodies in Postgres works at this scale but bloats backups.
- **Human corrections**: a `corrected` review-queue item becomes a claim with `asserted_by = <reviewer>` (instead of `agent_run_id`) and a snapshot from a `human` source, plus a gate decision with `decided_by = <reviewer>`. That keeps "nothing published without a claim", but a human outranks the two-source rule. Decide whether pages should show that.

## Chat tables

The `chat` schema (conversations, messages, citations, shortlists, guardrail events, rate-limit windows) is not defined here. It lives in the website repo (`hotelsite/chat/schema.sql`, applied by `hotelsite chat init-db` after `hotels db init`), which documents it in its own `docs/SCHEMA.md`.
