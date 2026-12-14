-- =============================================================================
-- NYC Hotels — MVP Postgres schema (PostgreSQL 16+)
--
-- Thesis: nothing is published unless it is backed by a claim that a separate
-- verifier confirmed against a *different* source. Domain columns
-- (hotels.address_line1, nearby_places.lines, ...) are a projection of accepted
-- claims and are written only by the onboarding gate (pipeline/gate.py).
--
-- Holds only what the MVP uses (docs/plan/00-architecture.md §4). Later specs
-- add objects as db/migrations/NNN_name.sql; `hotels db init` applies this file
-- once, then unapplied migrations in order, recording each in schema_migrations.
--
-- Schemas
--   core      published domain entities (neighborhoods, hotels, nearby places)
--   evidence  field policies, sources, snapshots, claims, verifications
--   pipeline  runs, task queue, agent runs, HITL review queue, gate audit log
--   content   original summaries and their citations
-- =============================================================================

CREATE SCHEMA IF NOT EXISTS core;
CREATE SCHEMA IF NOT EXISTS evidence;
CREATE SCHEMA IF NOT EXISTS pipeline;
CREATE SCHEMA IF NOT EXISTS content;

-- Migration bookkeeping: '000_schema' is this file; later rows are db/migrations/*.sql.
CREATE TABLE public.schema_migrations (
  version     text PRIMARY KEY,
  applied_at  timestamptz NOT NULL DEFAULT now()
);

-- Shared trigger: maintain updated_at -----------------------------------------
CREATE FUNCTION core.touch_updated_at() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  NEW.updated_at := now();
  RETURN NEW;
END $$;

-- =============================================================================
-- Enums (mirrored by StrEnums in src/nychotels/domain/models.py)
-- =============================================================================
CREATE TYPE pipeline.agent_role AS ENUM (
  'explorer',    -- gathers identity claims
  'verifier',    -- checks claims against a different domain
  'summarizer',  -- writes original summaries
  'system'       -- deterministic code (geocode, neighborhood, subway) + its own cross-checks
);
CREATE TYPE core.hotel_status AS ENUM (
  'discovered',    -- seeded; identity hint only
  'enriching',     -- gatherers producing claims
  'verifying',     -- claims awaiting verification
  'needs_review',  -- gate failed a required field -> HITL queue
  'published',     -- cleared the gate; page is live
  'rejected'       -- hard rule (outside neighborhoods, duplicate) or human rejected
);
CREATE TYPE core.entity_status AS ENUM ('candidate', 'verified', 'rejected');
CREATE TYPE core.place_kind AS ENUM ('subway_station');

CREATE TYPE evidence.entity_type AS ENUM ('hotel', 'nearby_place');
CREATE TYPE evidence.source_type AS ENUM (
  'official_site', 'ota', 'news', 'map_provider', 'transit_authority', 'government', 'human', 'other'
);
CREATE TYPE evidence.claim_status AS ENUM (
  'pending',      -- gathered, not yet verified
  'verified',     -- scoring says supported; awaiting gate
  'conflicted',   -- blocking contradiction, or competing verified values
  'insufficient', -- no independent support found
  'accepted',     -- promoted by the gate; this is the published value
  'rejected',     -- gate or human rejected
  'superseded'    -- replaced by a newer accepted claim
);
CREATE TYPE evidence.verdict AS ENUM ('supports', 'contradicts', 'insufficient');

CREATE TYPE pipeline.task_status AS ENUM ('queued', 'running', 'succeeded', 'escalated');
CREATE TYPE pipeline.run_status AS ENUM ('running', 'succeeded', 'failed');
CREATE TYPE pipeline.run_trigger AS ENUM ('manual', 'eval');
CREATE TYPE pipeline.review_reason AS ENUM ('low_confidence', 'conflict', 'single_source', 'max_retries');
CREATE TYPE pipeline.review_status AS ENUM ('open', 'approved', 'rejected', 'corrected');
CREATE TYPE pipeline.decision AS ENUM ('published', 'queued_for_review', 'rejected');

CREATE TYPE content.summary_status AS ENUM ('draft', 'published', 'superseded');

-- =============================================================================
-- core
-- =============================================================================
CREATE TABLE core.neighborhoods (
  id          integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  slug        text NOT NULL UNIQUE,                  -- 'midtown'
  name        text NOT NULL,
  is_active   boolean NOT NULL DEFAULT false,        -- gate rejects hotels outside active neighborhoods
  created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE core.hotels (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  slug             text NOT NULL UNIQUE,             -- URL: /hotels/{slug}
  dedupe_key       text NOT NULL UNIQUE,             -- normalized name|street (domain/ids.py)
  status           core.hotel_status NOT NULL DEFAULT 'discovered',
  -- identity from the seed: name (overwritten by the gate on accept) and an
  -- address hint for the explorer. Never public until published.
  name             text NOT NULL,
  seed_address     text,
  -- projected fields (written only by the gate from accepted claims)
  neighborhood_id  integer REFERENCES core.neighborhoods(id),
  address_line1    text,
  postal_code      text,
  lat              numeric(9,6),                     -- with lng: the 'geo' claim
  lng              numeric(9,6),
  official_url     text,
  -- gate output
  confidence       numeric(4,3) CHECK (confidence BETWEEN 0 AND 1), -- min over required fields
  published_at     timestamptz,
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX hotels_status_idx ON core.hotels (status);
CREATE TRIGGER hotels_touch BEFORE UPDATE ON core.hotels
  FOR EACH ROW EXECUTE FUNCTION core.touch_updated_at();

-- The system step creates a 'candidate' row (identity only: kind + name); the
-- attribute columns stay NULL until the gate promotes accepted claims.
CREATE TABLE core.nearby_places (
  id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  hotel_id      uuid NOT NULL REFERENCES core.hotels(id) ON DELETE CASCADE,
  status        core.entity_status NOT NULL DEFAULT 'candidate',
  kind          core.place_kind NOT NULL,
  name          text NOT NULL,                       -- '34 St-Herald Sq'
  lines         text[],                              -- {B,D,F,M,N,Q,R,W}
  walk_minutes  smallint CHECK (walk_minutes >= 0),  -- estimated
  created_at    timestamptz NOT NULL DEFAULT now(),
  updated_at    timestamptz NOT NULL DEFAULT now(),
  UNIQUE (hotel_id, kind, name)
);
CREATE TRIGGER nearby_places_touch BEFORE UPDATE ON core.nearby_places
  FOR EACH ROW EXECUTE FUNCTION core.touch_updated_at();

-- =============================================================================
-- evidence: provenance, claims, verification
-- =============================================================================

-- Per-field gate rules (architecture §5). Claims may only target attributes listed
-- here; domain/fields.py has one FieldSpec per row and a test keeps them equal.
CREATE TABLE evidence.field_policies (
  entity_type          evidence.entity_type NOT NULL,
  attribute            text NOT NULL,                -- column name, except 'geo' -> lat/lng
  owner_role           pipeline.agent_role NOT NULL, -- which gatherer is responsible
  required             boolean NOT NULL,             -- required for a hotel to publish
  min_sources          smallint NOT NULL CHECK (min_sources >= 1),
  confidence_threshold numeric(3,2) NOT NULL CHECK (confidence_threshold BETWEEN 0 AND 1),
  ttl_days             integer NOT NULL CHECK (ttl_days > 0),
  description          text,
  PRIMARY KEY (entity_type, attribute)
);

CREATE TABLE evidence.sources (
  id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  url           text NOT NULL UNIQUE,
  domain        text NOT NULL,                       -- registrable domain; independence is judged by it
  source_type   evidence.source_type NOT NULL,
  trust_tier    smallint NOT NULL CHECK (trust_tier BETWEEN 1 AND 3), -- 1 = most trusted
  first_seen_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX sources_domain_idx ON evidence.sources (domain);

-- One row per fetch: the "retrieved-at" half of provenance. Raw bytes live under
-- var/snapshots/ (storage_uri); content_hash makes re-runs deterministic.
CREATE TABLE evidence.snapshots (
  id                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  source_id         bigint NOT NULL REFERENCES evidence.sources(id),
  retrieved_at      timestamptz NOT NULL DEFAULT now(),
  http_status       smallint,
  content_hash      char(64),                        -- sha256 of body
  storage_uri       text,
  robots_allowed    boolean,
  fetched_by_run_id uuid                             -- FK added after pipeline.agent_runs exists
);
CREATE INDEX snapshots_source_idx ON evidence.snapshots (source_id, retrieved_at DESC);

-- A claim = "source S (fetched at T) says attribute A of entity E has value V".
CREATE TABLE evidence.claims (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  hotel_id         uuid NOT NULL REFERENCES core.hotels(id) ON DELETE CASCADE,
  entity_type      evidence.entity_type NOT NULL,
  entity_id        uuid NOT NULL,                    -- hotels.id or nearby_places.id (polymorphic, no FK)
  attribute        text NOT NULL,
  value            jsonb NOT NULL,                   -- validated by the FieldSpec value model
  snapshot_id      bigint NOT NULL REFERENCES evidence.snapshots(id),
  agent_run_id     uuid,                             -- gatherer run (FK added below)
  asserted_by      text,                             -- human reviewer id, for HITL corrections
  evidence_excerpt text NOT NULL,                    -- private quote found in the snapshot; never published
  status           evidence.claim_status NOT NULL DEFAULT 'pending',
  confidence       numeric(4,3) CHECK (confidence BETWEEN 0 AND 1),
  observed_at      timestamptz NOT NULL DEFAULT now(),
  expires_at       timestamptz,                      -- set on accept: observed_at + ttl_days
  superseded_by    uuid REFERENCES evidence.claims(id),
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (entity_type, attribute) REFERENCES evidence.field_policies (entity_type, attribute),
  CHECK ((agent_run_id IS NULL) <> (asserted_by IS NULL)),  -- exactly one author: a run or a human
  CHECK (length(btrim(evidence_excerpt)) > 0)
);
CREATE INDEX claims_entity_idx ON evidence.claims (entity_type, entity_id, attribute);
CREATE INDEX claims_hotel_status_idx ON evidence.claims (hotel_id, status);
-- At most one published value per (entity, attribute).
CREATE UNIQUE INDEX claims_one_accepted_uq ON evidence.claims (entity_type, entity_id, attribute)
  WHERE status = 'accepted';
CREATE TRIGGER claims_touch BEFORE UPDATE ON evidence.claims
  FOR EACH ROW EXECUTE FUNCTION core.touch_updated_at();

CREATE TABLE evidence.verifications (
  id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  claim_id             uuid NOT NULL REFERENCES evidence.claims(id) ON DELETE CASCADE,
  agent_run_id         uuid NOT NULL,                -- verifier or system run (FK added below)
  evidence_snapshot_id bigint REFERENCES evidence.snapshots(id), -- NULL only when verdict = 'insufficient'
  verdict              evidence.verdict NOT NULL,    -- set by code (comparator), never by a model
  observed_value       jsonb,                        -- what the independent source said
  evidence_excerpt     text,                         -- private quote, checkable against its snapshot
  confidence           numeric(4,3) NOT NULL CHECK (confidence BETWEEN 0 AND 1), -- tier value of this evidence
  rationale            text NOT NULL,                -- feeds `hotels explain`
  created_at           timestamptz NOT NULL DEFAULT now(),
  CHECK (verdict = 'insufficient' OR (evidence_snapshot_id IS NOT NULL AND evidence_excerpt IS NOT NULL))
);
CREATE INDEX verifications_claim_idx ON evidence.verifications (claim_id);

-- =============================================================================
-- pipeline: runs, queue, HITL, audit
-- =============================================================================

-- One `hotels run` invocation. Groups tasks and agent runs.
CREATE TABLE pipeline.pipeline_runs (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  trigger      pipeline.run_trigger NOT NULL,
  git_sha      text,
  config       jsonb NOT NULL DEFAULT '{}',          -- thresholds, model ids, scoring_version
  started_at   timestamptz NOT NULL DEFAULT now(),
  finished_at  timestamptz,
  trace_id     char(32)                              -- root OTel trace
);

-- Work queue. The orchestrator inserts rows from the v_queue_* views; the worker
-- claims with pipeline.claim_next_task() (FOR UPDATE SKIP LOCKED). Each agent
-- starts with fresh context: its input is the task payload, nothing else.
CREATE TABLE pipeline.tasks (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  pipeline_run_id  uuid REFERENCES pipeline.pipeline_runs(id),
  agent_role       pipeline.agent_role NOT NULL,
  hotel_id         uuid NOT NULL REFERENCES core.hotels(id) ON DELETE CASCADE,
  payload          jsonb NOT NULL DEFAULT '{}',
  idempotency_key  text NOT NULL,                    -- '{role}:{hotel_id}'
  status           pipeline.task_status NOT NULL DEFAULT 'queued',
  attempts         smallint NOT NULL DEFAULT 0,
  max_attempts     smallint NOT NULL DEFAULT 3,      -- 3 failures -> escalated to HITL
  run_after        timestamptz NOT NULL DEFAULT now(), -- backoff
  locked_by        text,
  lease_expires_at timestamptz,                      -- reclaimed if a worker dies
  last_error       text,
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now(),
  finished_at      timestamptz
);
-- Only one live task per idempotency key; finished keys can be re-queued later.
CREATE UNIQUE INDEX tasks_live_idem_uq ON pipeline.tasks (idempotency_key)
  WHERE status IN ('queued', 'running');
CREATE INDEX tasks_claim_idx ON pipeline.tasks (agent_role, run_after) WHERE status = 'queued';
CREATE INDEX tasks_hotel_idx ON pipeline.tasks (hotel_id, agent_role, status);
CREATE TRIGGER tasks_touch BEFORE UPDATE ON pipeline.tasks
  FOR EACH ROW EXECUTE FUNCTION core.touch_updated_at();

-- One row per agent (or system step) invocation. Full prompts and tool I/O live
-- in the tracing backend, joined by trace_id.
CREATE TABLE pipeline.agent_runs (
  id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  task_id            uuid REFERENCES pipeline.tasks(id) ON DELETE SET NULL,
  pipeline_run_id    uuid REFERENCES pipeline.pipeline_runs(id),
  agent_role         pipeline.agent_role NOT NULL,
  agent_version      text NOT NULL,
  prompt_version     text NOT NULL,
  model              text NOT NULL,                  -- 'none' for system runs
  hotel_id           uuid REFERENCES core.hotels(id) ON DELETE SET NULL,
  status             pipeline.run_status NOT NULL DEFAULT 'running',
  trace_id           char(32) NOT NULL,
  span_id            char(16),
  input_tokens       integer NOT NULL DEFAULT 0,
  output_tokens      integer NOT NULL DEFAULT 0,
  cache_read_tokens  integer NOT NULL DEFAULT 0,
  cache_write_tokens integer NOT NULL DEFAULT 0,
  tool_calls         integer NOT NULL DEFAULT 0,
  cost_usd           numeric(12,6) NOT NULL DEFAULT 0,
  started_at         timestamptz NOT NULL DEFAULT now(),
  ended_at           timestamptz,
  latency_ms         integer GENERATED ALWAYS AS
                       ((EXTRACT(EPOCH FROM (ended_at - started_at)) * 1000)::integer) STORED,
  error              text,
  output_summary     jsonb                           -- small typed result (counts, ids, replayed), not raw text
);
CREATE INDEX agent_runs_trace_idx ON pipeline.agent_runs (trace_id);
CREATE INDEX agent_runs_hotel_idx ON pipeline.agent_runs (hotel_id);

ALTER TABLE evidence.snapshots
  ADD FOREIGN KEY (fetched_by_run_id) REFERENCES pipeline.agent_runs(id);
ALTER TABLE evidence.claims
  ADD FOREIGN KEY (agent_run_id) REFERENCES pipeline.agent_runs(id);
ALTER TABLE evidence.verifications
  ADD FOREIGN KEY (agent_run_id) REFERENCES pipeline.agent_runs(id);

-- Invariant: verification must be independent of the claim it checks.
--   * claims authored by a `system` run are verified only by a `system` run;
--   * every other claim (explorer, human) is verified only by a `verifier` run;
--   * evidence must come from a different domain than the claim's snapshot.
CREATE FUNCTION evidence.enforce_independent_verification() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
  v_role       pipeline.agent_role;
  claim_role   pipeline.agent_role;
  claim_domain text;
  ev_domain    text;
BEGIN
  SELECT agent_role INTO v_role FROM pipeline.agent_runs WHERE id = NEW.agent_run_id;
  SELECT ar.agent_role INTO claim_role
    FROM evidence.claims c LEFT JOIN pipeline.agent_runs ar ON ar.id = c.agent_run_id
   WHERE c.id = NEW.claim_id;

  IF claim_role = 'system' THEN
    IF v_role IS DISTINCT FROM 'system' THEN
      RAISE EXCEPTION 'system claim % must be verified by a system run (got %)', NEW.claim_id, v_role;
    END IF;
  ELSIF v_role IS DISTINCT FROM 'verifier' THEN
    RAISE EXCEPTION 'verification % must come from a verifier run (got %)', NEW.id, v_role;
  END IF;

  IF NEW.evidence_snapshot_id IS NOT NULL THEN
    SELECT s.domain INTO claim_domain
      FROM evidence.claims c
      JOIN evidence.snapshots sn ON sn.id = c.snapshot_id
      JOIN evidence.sources s    ON s.id  = sn.source_id
     WHERE c.id = NEW.claim_id;
    SELECT s.domain INTO ev_domain
      FROM evidence.snapshots sn JOIN evidence.sources s ON s.id = sn.source_id
     WHERE sn.id = NEW.evidence_snapshot_id;
    IF claim_domain = ev_domain THEN
      RAISE EXCEPTION 'verification evidence must come from a different domain than the claim (%)', ev_domain;
    END IF;
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER verifications_independent BEFORE INSERT OR UPDATE ON evidence.verifications
  FOR EACH ROW EXECUTE FUNCTION evidence.enforce_independent_verification();

-- Human-in-the-loop queue. One open row per failing required field (attribute in detail).
CREATE TABLE pipeline.review_queue (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  hotel_id         uuid REFERENCES core.hotels(id) ON DELETE CASCADE,
  claim_id         uuid REFERENCES evidence.claims(id) ON DELETE CASCADE,
  task_id          uuid REFERENCES pipeline.tasks(id) ON DELETE SET NULL,
  reason           pipeline.review_reason NOT NULL,
  detail           jsonb NOT NULL DEFAULT '{}',      -- attribute, competing values, scores, last error
  status           pipeline.review_status NOT NULL DEFAULT 'open',
  corrected_value  jsonb,                            -- for status = 'corrected'
  resolved_by      text,
  resolution_note  text,
  created_at       timestamptz NOT NULL DEFAULT now(),
  resolved_at      timestamptz,
  CHECK (hotel_id IS NOT NULL OR claim_id IS NOT NULL OR task_id IS NOT NULL),
  CHECK ((status = 'open') = (resolved_at IS NULL))
);
CREATE INDEX review_queue_open_idx ON pipeline.review_queue (created_at) WHERE status = 'open';

-- Append-only audit log of every gate decision: the `hotels explain` path.
CREATE TABLE pipeline.onboarding_decisions (
  id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  hotel_id         uuid NOT NULL REFERENCES core.hotels(id) ON DELETE CASCADE,
  decision         pipeline.decision NOT NULL,
  hotel_confidence numeric(4,3) NOT NULL,
  policy_version   text NOT NULL,                    -- hash of field_policies + scoring_version
  decided_by       text NOT NULL,                    -- 'gate' or a human reviewer id
  pipeline_run_id  uuid REFERENCES pipeline.pipeline_runs(id),
  trace_id         char(32),
  claim_ids        uuid[] NOT NULL DEFAULT '{}',     -- claims backing this decision
  reasons          jsonb NOT NULL DEFAULT '[]',      -- [{attribute, confidence, threshold, outcome}]
  created_at       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX onboarding_decisions_hotel_idx ON pipeline.onboarding_decisions (hotel_id, created_at DESC);

CREATE FUNCTION pipeline.forbid_mutation() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION '% is append-only', TG_TABLE_NAME;
END $$;
CREATE TRIGGER onboarding_decisions_append_only BEFORE UPDATE OR DELETE ON pipeline.onboarding_decisions
  FOR EACH ROW EXECUTE FUNCTION pipeline.forbid_mutation();

-- Queue primitives --------------------------------------------------------------

-- Claim the next runnable task for a role (also reclaims expired leases).
CREATE FUNCTION pipeline.claim_next_task(
  p_role pipeline.agent_role, p_worker text, p_lease interval DEFAULT '10 minutes'
) RETURNS pipeline.tasks
LANGUAGE plpgsql AS $$
DECLARE t pipeline.tasks;
BEGIN
  UPDATE pipeline.tasks SET status = 'queued', locked_by = NULL, lease_expires_at = NULL
   WHERE agent_role = p_role AND status = 'running' AND lease_expires_at < now();

  SELECT * INTO t FROM pipeline.tasks
   WHERE agent_role = p_role AND status = 'queued' AND run_after <= now()
   ORDER BY run_after, created_at
   FOR UPDATE SKIP LOCKED
   LIMIT 1;
  IF NOT FOUND THEN RETURN NULL; END IF;

  UPDATE pipeline.tasks
     SET status = 'running', attempts = attempts + 1, locked_by = p_worker,
         lease_expires_at = now() + p_lease
   WHERE id = t.id
  RETURNING * INTO t;
  RETURN t;
END $$;

CREATE FUNCTION pipeline.complete_task(p_task uuid) RETURNS void
LANGUAGE sql AS $$
  UPDATE pipeline.tasks
     SET status = 'succeeded', finished_at = now(), locked_by = NULL, lease_expires_at = NULL
   WHERE id = p_task;
$$;

-- Record a failure: retry with exponential backoff, or escalate to HITL after max_attempts.
CREATE FUNCTION pipeline.fail_task(p_task uuid, p_error text) RETURNS pipeline.task_status
LANGUAGE plpgsql AS $$
DECLARE t pipeline.tasks;
BEGIN
  SELECT * INTO t FROM pipeline.tasks WHERE id = p_task FOR UPDATE;
  IF t.attempts >= t.max_attempts THEN
    UPDATE pipeline.tasks
       SET status = 'escalated', last_error = p_error, finished_at = now(),
           locked_by = NULL, lease_expires_at = NULL
     WHERE id = p_task;
    INSERT INTO pipeline.review_queue (hotel_id, task_id, reason, detail)
    VALUES (t.hotel_id, t.id, 'max_retries',
            jsonb_build_object('agent_role', t.agent_role, 'attempts', t.attempts, 'last_error', p_error));
    RETURN 'escalated';
  END IF;
  UPDATE pipeline.tasks
     SET status = 'queued', last_error = p_error, locked_by = NULL, lease_expires_at = NULL,
         run_after = now() + (interval '30 seconds' * power(2, t.attempts))
   WHERE id = p_task;
  RETURN 'queued';
END $$;

-- =============================================================================
-- content: original, publishable output
-- =============================================================================
CREATE TABLE content.hotel_summaries (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  hotel_id         uuid NOT NULL REFERENCES core.hotels(id) ON DELETE CASCADE,
  version          integer NOT NULL,
  status           content.summary_status NOT NULL DEFAULT 'draft',
  template_version text NOT NULL,
  headline         text,
  body_md          text NOT NULL,                    -- original prose only
  grounding_score  numeric(4,3),
  agent_run_id     uuid NOT NULL REFERENCES pipeline.agent_runs(id),
  created_at       timestamptz NOT NULL DEFAULT now(),
  published_at     timestamptz,
  UNIQUE (hotel_id, version)
);
CREATE UNIQUE INDEX hotel_summaries_one_published_uq ON content.hotel_summaries (hotel_id)
  WHERE status = 'published';

-- Each "key thing to know" is a statement; each statement cites what grounds it.
CREATE TABLE content.summary_statements (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  summary_id  uuid NOT NULL REFERENCES content.hotel_summaries(id) ON DELETE CASCADE,
  position    smallint NOT NULL,
  section     text NOT NULL,
  text        text NOT NULL,
  UNIQUE (summary_id, position)
);

-- A citation is either an accepted claim (fact) or an editorial page snapshot with
-- a private excerpt. Exactly one of claim_id, snapshot_id.
CREATE TABLE content.statement_citations (
  id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  statement_id  uuid NOT NULL REFERENCES content.summary_statements(id) ON DELETE CASCADE,
  claim_id      uuid REFERENCES evidence.claims(id),
  snapshot_id   bigint REFERENCES evidence.snapshots(id),
  excerpt       text,                                -- private; never granted to app_web
  CHECK ((claim_id IS NULL) <> (snapshot_id IS NULL)),
  CHECK ((snapshot_id IS NULL) = (excerpt IS NULL))
);
CREATE INDEX statement_citations_stmt_idx ON content.statement_citations (statement_id);

-- =============================================================================
-- Views: queue generators (orchestrator) and published read models
-- =============================================================================

-- Per hotel x gatherer role (explorer, system): owned hotel attributes with no live
-- claim. A (hotel, role) with a succeeded/escalated task in the last 90 days is
-- skipped, so "found nothing" does not loop. The system step waits for the
-- explorer to succeed.
CREATE VIEW pipeline.v_queue_enrichment AS
SELECT h.id AS hotel_id, fp.owner_role AS agent_role,
       array_agg(fp.attribute ORDER BY fp.attribute) AS missing_attributes
  FROM core.hotels h
  JOIN evidence.field_policies fp
    ON fp.entity_type = 'hotel' AND fp.owner_role IN ('explorer', 'system')
 WHERE h.status IN ('discovered', 'enriching', 'verifying')
   AND NOT EXISTS (
     SELECT 1 FROM evidence.claims c
      WHERE c.entity_type = 'hotel' AND c.entity_id = h.id AND c.attribute = fp.attribute
        AND c.status NOT IN ('rejected', 'superseded')
        AND (c.expires_at IS NULL OR c.expires_at > now()))
   AND NOT EXISTS (
     SELECT 1 FROM pipeline.tasks t
      WHERE t.hotel_id = h.id AND t.agent_role = fp.owner_role
        AND t.status IN ('succeeded', 'escalated')
        AND t.finished_at > now() - interval '90 days')
   AND (fp.owner_role = 'explorer' OR EXISTS (
     SELECT 1 FROM pipeline.tasks t
      WHERE t.hotel_id = h.id AND t.agent_role = 'explorer' AND t.status = 'succeeded'))
 GROUP BY h.id, fp.owner_role;

-- Claims awaiting a verifier: pending, authored by a non-system run (never a human),
-- not yet checked, and not given up on (a verifier task escalated after the claim).
-- Claims stay 'pending' until the gate scores them, so "checked" means "has a row".
CREATE VIEW pipeline.v_queue_verification AS
SELECT c.hotel_id, array_agg(c.id ORDER BY c.created_at) AS claim_ids, min(c.created_at) AS oldest
  FROM evidence.claims c
  JOIN pipeline.agent_runs ar ON ar.id = c.agent_run_id
 WHERE c.status = 'pending'
   AND ar.agent_role <> 'system'
   AND NOT EXISTS (SELECT 1 FROM evidence.verifications v WHERE v.claim_id = c.id)
   AND NOT EXISTS (
     SELECT 1 FROM pipeline.tasks t
      WHERE t.hotel_id = c.hotel_id AND t.agent_role = 'verifier'
        AND t.status = 'escalated' AND t.finished_at > c.created_at)
 GROUP BY c.hotel_id;

-- Hotels ready for the gate: nothing awaiting verification, nothing running, no enrichment left,
-- and at least one finished task (even if nothing ended up verified).
CREATE VIEW pipeline.v_queue_gate AS
SELECT h.id AS hotel_id
  FROM core.hotels h
 WHERE h.status IN ('discovered', 'enriching', 'verifying')
   AND NOT EXISTS (SELECT 1 FROM pipeline.v_queue_verification v WHERE v.hotel_id = h.id)
   AND NOT EXISTS (SELECT 1 FROM pipeline.tasks t
                    WHERE t.hotel_id = h.id AND t.status IN ('queued', 'running'))
   AND NOT EXISTS (SELECT 1 FROM pipeline.v_queue_enrichment e WHERE e.hotel_id = h.id)
   AND EXISTS     (SELECT 1 FROM pipeline.tasks t
                    WHERE t.hotel_id = h.id AND t.status IN ('succeeded', 'escalated'));

-- Published hotels whose summary is missing or older than the latest accepted claim.
-- Replaced by migration 002 (a finished summarizer run newer than the facts also suppresses).
CREATE VIEW pipeline.v_queue_summary AS
SELECT h.id AS hotel_id
  FROM core.hotels h
  LEFT JOIN content.hotel_summaries s ON s.hotel_id = h.id AND s.status = 'published'
 WHERE h.status = 'published'
   AND (s.id IS NULL OR s.created_at < (
         SELECT max(c.updated_at) FROM evidence.claims c
          WHERE c.hotel_id = h.id AND c.status = 'accepted'));

-- Read model for the static site.
CREATE VIEW content.v_published_hotels AS
SELECT h.id, h.slug, h.name, h.address_line1, h.postal_code, h.lat, h.lng,
       h.official_url, h.confidence, h.published_at,
       n.slug AS neighborhood_slug, n.name AS neighborhood,
       (SELECT jsonb_build_object('name', p.name, 'lines', p.lines, 'walk_minutes', p.walk_minutes)
          FROM core.nearby_places p
         WHERE p.hotel_id = h.id AND p.kind = 'subway_station' AND p.status = 'verified'
         ORDER BY p.walk_minutes NULLS LAST LIMIT 1) AS nearest_subway,
       s.id AS summary_id, s.headline, s.body_md
  FROM core.hotels h
  LEFT JOIN core.neighborhoods n ON n.id = h.neighborhood_id
  LEFT JOIN content.hotel_summaries s ON s.hotel_id = h.id AND s.status = 'published'
 WHERE h.status = 'published';

-- Provenance for the public pages, published hotels only. One row per (claim, source):
-- the claim's own source (verdict NULL) and each verification's evidence source;
-- plus editorial citations of the published summary. Never excerpts or page text.
CREATE VIEW content.v_public_provenance AS
WITH facts AS (
  SELECT c.*
    FROM evidence.claims c
    JOIN core.hotels h ON h.id = c.hotel_id AND h.status = 'published'
   WHERE c.status IN ('accepted', 'verified', 'conflicted', 'insufficient')
)
SELECT f.hotel_id, 'fact'::text AS kind, NULL::uuid AS statement_id,
       f.attribute, f.value, f.status AS claim_status, f.confidence,
       s.domain, s.url, s.trust_tier, sn.retrieved_at,
       coalesce(ar.agent_role::text, 'human') AS role,
       NULL::evidence.verdict AS verdict,
       (f.asserted_by IS NOT NULL) AS confirmed_by_person
  FROM facts f
  JOIN evidence.snapshots sn ON sn.id = f.snapshot_id
  JOIN evidence.sources s    ON s.id = sn.source_id
  LEFT JOIN pipeline.agent_runs ar ON ar.id = f.agent_run_id
UNION ALL
SELECT f.hotel_id, 'fact', NULL,
       f.attribute, f.value, f.status, f.confidence,
       s.domain, s.url, s.trust_tier, sn.retrieved_at,
       ar.agent_role::text, v.verdict,
       (f.asserted_by IS NOT NULL)
  FROM facts f
  JOIN evidence.verifications v ON v.claim_id = f.id
  JOIN evidence.snapshots sn ON sn.id = v.evidence_snapshot_id
  JOIN evidence.sources s    ON s.id = sn.source_id
  JOIN pipeline.agent_runs ar ON ar.id = v.agent_run_id
UNION ALL
SELECT hs.hotel_id, 'summary_editorial', st.id,
       NULL, NULL, NULL, NULL,
       s.domain, s.url, s.trust_tier, sn.retrieved_at,
       'summarizer', NULL,
       false
  FROM content.hotel_summaries hs
  JOIN core.hotels h ON h.id = hs.hotel_id AND h.status = 'published'
  JOIN content.summary_statements st ON st.summary_id = hs.id
  JOIN content.statement_citations sc ON sc.statement_id = st.id
  JOIN evidence.snapshots sn ON sn.id = sc.snapshot_id
  JOIN evidence.sources s    ON s.id = sn.source_id
 WHERE hs.status = 'published';

-- =============================================================================
-- Seed: field policies (architecture §5). domain/fields.py must list the same rows.
-- =============================================================================
INSERT INTO evidence.field_policies
  (entity_type, attribute, owner_role, required, min_sources, confidence_threshold, ttl_days, description) VALUES
  ('hotel',        'name',            'explorer', true,  2, 0.90, 365, 'Marketed hotel name'),
  ('hotel',        'address_line1',   'explorer', true,  2, 0.90, 365, 'Street address'),
  ('hotel',        'postal_code',     'explorer', false, 2, 0.80, 365, 'ZIP code'),
  ('hotel',        'official_url',    'explorer', false, 2, 0.85, 180, 'Hotel or brand page'),
  ('hotel',        'geo',             'system',   true,  2, 0.80, 365, '{lat, lng}; projects to lat and lng'),
  ('hotel',        'neighborhood_id', 'system',   true,  2, 0.80, 365, 'From geocode + NTA polygons'),
  ('nearby_place', 'walk_minutes',    'system',   true,  2, 0.80, 180, 'Estimated walk to nearest station'),
  ('nearby_place', 'lines',           'system',   true,  2, 0.90, 90,  'Subway lines served');

-- =============================================================================
-- Roles
-- =============================================================================
DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_pipeline') THEN CREATE ROLE app_pipeline NOLOGIN; END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_web')      THEN CREATE ROLE app_web NOLOGIN;      END IF;
END $$;

-- Pipeline (worker, gate, review UI): read/write all MVP schemas.
GRANT USAGE ON SCHEMA core, evidence, pipeline, content TO app_pipeline;
GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA core, evidence, pipeline, content TO app_pipeline;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA core, evidence, pipeline, content TO app_pipeline;
GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA pipeline TO app_pipeline;

-- Static site build: published read models only. No evidence schema, no excerpts.
GRANT USAGE ON SCHEMA core, content TO app_web;
GRANT SELECT ON content.v_published_hotels, content.v_public_provenance,
               core.neighborhoods, content.hotel_summaries, content.summary_statements
  TO app_web;
GRANT SELECT (id, statement_id, claim_id, snapshot_id) ON content.statement_citations TO app_web;
