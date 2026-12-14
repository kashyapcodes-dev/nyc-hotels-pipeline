-- Spec 12: append-only audit trail + learning-data views.
--   audit.claim_events  one row per claim insert / status or confidence change (DB trigger)
--   audit.review_views  one row per GET of a review item (effort: first view)
--   audit.review_events one row per review action (written by pipeline/review/actions.py)
--   ops.v_*             read-only KPI views over the above and the core tables
-- Nothing here is read back into prompts, config or policy.

CREATE SCHEMA audit;
CREATE SCHEMA ops;

CREATE TABLE audit.claim_events (
  id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  claim_id         uuid NOT NULL,                    -- no FKs: events outlive deleted hotels
  hotel_id         uuid NOT NULL,
  attribute        text NOT NULL,
  old_status       evidence.claim_status,            -- NULL on insert
  new_status       evidence.claim_status NOT NULL,
  old_confidence   numeric(4,3),
  new_confidence   numeric(4,3),
  scoring_version  text,
  decision_id      bigint,                           -- pipeline.onboarding_decisions.id (gate)
  trace_id         text,
  actor            text NOT NULL,                    -- 'gate' | 'worker' | 'system' | reviewer id
  at               timestamptz NOT NULL DEFAULT now(),
  backfilled       boolean NOT NULL DEFAULT false
);
CREATE INDEX claim_events_claim_idx ON audit.claim_events (claim_id, at);
CREATE INDEX claim_events_hotel_idx ON audit.claim_events (hotel_id, at);

CREATE TABLE audit.review_views (
  id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  review_queue_id uuid NOT NULL,
  hotel_id        uuid,
  actor           text NOT NULL,
  viewed_at       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX review_views_item_idx ON audit.review_views (review_queue_id, viewed_at);

CREATE TABLE audit.review_events (
  id                 bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  review_queue_id    uuid NOT NULL,
  hotel_id           uuid,
  attribute          text,                           -- NULL for task items
  action             text NOT NULL CHECK (action IN
                       ('approve', 'correct', 'add_hint', 'reject_hotel', 'retry_task', 'deactivate_hint')),
  chosen_claim_id    uuid,                           -- approve: the agent claim restated
  human_claim_id     uuid,                           -- approve / correct: the new human claim
  human_value        jsonb,
  rejected_claim_ids uuid[] NOT NULL DEFAULT '{}',   -- other live claims on the field at resolution
  reason_tag         text CHECK (reason_tag IN
                       ('agent_wrong_value', 'agent_right_insufficient_sources', 'stale_source',
                        'name_variant', 'source_conflict', 'not_found_online', 'other')),
  note               text,
  auto_class         text CHECK (auto_class IN ('agent_had_it', 'agent_wrong', 'agent_missing')),
  first_viewed_at    timestamptz,
  resolved_at        timestamptz NOT NULL DEFAULT now(),
  closed_item_ids    uuid[] NOT NULL DEFAULT '{}',   -- other rows closed by a hotel reject
  actor              text NOT NULL,
  backfilled         boolean NOT NULL DEFAULT false
);
CREATE INDEX review_events_item_idx ON audit.review_events (review_queue_id);
CREATE INDEX review_events_hotel_idx ON audit.review_events (hotel_id);

-- Append-only guard for owner-role writers (app_pipeline simply has no UPDATE/DELETE grant).
CREATE TRIGGER claim_events_append_only BEFORE UPDATE OR DELETE ON audit.claim_events
  FOR EACH ROW EXECUTE FUNCTION pipeline.forbid_mutation();
CREATE TRIGGER review_views_append_only BEFORE UPDATE OR DELETE ON audit.review_views
  FOR EACH ROW EXECUTE FUNCTION pipeline.forbid_mutation();
CREATE TRIGGER review_events_append_only BEFORE UPDATE OR DELETE ON audit.review_events
  FOR EACH ROW EXECUTE FUNCTION pipeline.forbid_mutation();

-- Context arrives via transaction-local settings (audit/context.py); missing -> NULL / 'system'.
CREATE FUNCTION audit.log_claim_change() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'UPDATE'
     AND NEW.status IS NOT DISTINCT FROM OLD.status
     AND NEW.confidence IS NOT DISTINCT FROM OLD.confidence THEN
    RETURN NULL;
  END IF;
  INSERT INTO audit.claim_events
    (claim_id, hotel_id, attribute, old_status, new_status, old_confidence, new_confidence,
     scoring_version, decision_id, trace_id, actor)
  VALUES (
    NEW.id, NEW.hotel_id, NEW.attribute,
    CASE WHEN TG_OP = 'UPDATE' THEN OLD.status END, NEW.status,
    CASE WHEN TG_OP = 'UPDATE' THEN OLD.confidence END, NEW.confidence,
    nullif(current_setting('nychotels.scoring_version', true), ''),
    nullif(current_setting('nychotels.decision_id', true), '')::bigint,
    nullif(current_setting('nychotels.trace_id', true), ''),
    coalesce(nullif(current_setting('nychotels.actor', true), ''), 'system')
  );
  RETURN NULL;
END $$;
CREATE TRIGGER claims_audit AFTER INSERT OR UPDATE ON evidence.claims
  FOR EACH ROW EXECUTE FUNCTION audit.log_claim_change();

-- ops views -------------------------------------------------------------------------------

-- One row per seed batch. Primary KPI: human claims per published hotel.
CREATE VIEW ops.v_batch_kpis AS
WITH human AS (
  SELECT hotel_id, count(*) AS n FROM evidence.claims WHERE asserted_by IS NOT NULL GROUP BY hotel_id
), reviews AS (
  SELECT hotel_id, count(*) AS n FROM pipeline.review_queue WHERE hotel_id IS NOT NULL GROUP BY hotel_id
), per_hotel AS (
  SELECT h.seed_batch, h.status = 'published' AS published,
         coalesce(human.n, 0) AS human_claims, coalesce(reviews.n, 0) AS review_rows
  FROM core.hotels h
  LEFT JOIN human ON human.hotel_id = h.id
  LEFT JOIN reviews ON reviews.hotel_id = h.id
), minutes AS (
  SELECT h.seed_batch,
         percentile_cont(0.5) WITHIN GROUP
           (ORDER BY extract(epoch FROM e.resolved_at - e.first_viewed_at) / 60.0) AS median_review_minutes
  FROM audit.review_events e JOIN core.hotels h ON h.id = e.hotel_id
  WHERE e.first_viewed_at IS NOT NULL
  GROUP BY h.seed_batch
)
SELECT p.seed_batch,
       count(*)                                                              AS hotels,
       count(*) FILTER (WHERE p.published)                                   AS published,
       sum(p.human_claims)                                                   AS human_claims,
       round(sum(p.human_claims)::numeric / nullif(count(*) FILTER (WHERE p.published), 0), 3)
                                                                             AS human_claims_per_published,
       round(sum(p.review_rows)::numeric / nullif(count(*), 0), 3)           AS review_rows_per_hotel,
       round(count(*) FILTER (WHERE p.published AND p.human_claims = 0)::numeric
             / nullif(count(*) FILTER (WHERE p.published), 0), 3)            AS first_pass_publish_rate,
       round(m.median_review_minutes::numeric, 2)                            AS median_review_minutes
FROM per_hotel p LEFT JOIN minutes m ON m.seed_batch IS NOT DISTINCT FROM p.seed_batch
GROUP BY p.seed_batch, m.median_review_minutes;

-- Human claims (approve / correct) per attribute, by auto-class and by reason tag.
CREATE VIEW ops.v_field_interventions AS
SELECT attribute,
       count(*)                                         AS human_claims,
       count(*) FILTER (WHERE auto_class = 'agent_had_it') AS agent_had_it,
       count(*) FILTER (WHERE auto_class = 'agent_wrong')  AS agent_wrong,
       count(*) FILTER (WHERE auto_class = 'agent_missing') AS agent_missing,
       count(*) FILTER (WHERE reason_tag = 'agent_wrong_value')              AS tag_agent_wrong_value,
       count(*) FILTER (WHERE reason_tag = 'agent_right_insufficient_sources') AS tag_agent_right_insufficient_sources,
       count(*) FILTER (WHERE reason_tag = 'stale_source')                   AS tag_stale_source,
       count(*) FILTER (WHERE reason_tag = 'name_variant')                   AS tag_name_variant,
       count(*) FILTER (WHERE reason_tag = 'source_conflict')                AS tag_source_conflict,
       count(*) FILTER (WHERE reason_tag = 'not_found_online')               AS tag_not_found_online,
       count(*) FILTER (WHERE reason_tag = 'other')                          AS tag_other
FROM audit.review_events
WHERE human_claim_id IS NOT NULL AND attribute IS NOT NULL
GROUP BY attribute;

-- Source domains whose agent claims a human claim on the same field overrode.
CREATE VIEW ops.v_domain_corrections AS
SELECT src.domain, count(*) AS overridden_claims, count(DISTINCT e.id) AS review_events
FROM audit.review_events e
CROSS JOIN LATERAL unnest(e.rejected_claim_ids) AS r(claim_id)
JOIN evidence.claims c ON c.id = r.claim_id AND c.asserted_by IS NULL
JOIN evidence.snapshots s ON s.id = c.snapshot_id
JOIN evidence.sources src ON src.id = s.source_id
WHERE e.human_claim_id IS NOT NULL
GROUP BY src.domain;

-- Roles: pipeline appends and reads; the public site role gets nothing.
GRANT USAGE ON SCHEMA audit, ops TO app_pipeline;
GRANT SELECT, INSERT ON ALL TABLES IN SCHEMA audit TO app_pipeline;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA audit TO app_pipeline;
GRANT SELECT ON ALL TABLES IN SCHEMA ops TO app_pipeline;
