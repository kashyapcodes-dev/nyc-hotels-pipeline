-- Spec 18: editorial review aspects.
--   private                         new schema; no app_web grant of any kind
--   content.review_theme            the eleven summarizer themes
--   private.observation_stance      positive | negative | neutral
--   private.observations            one row per kept editorial observation (paraphrase and quote
--                                   are private; the quote is literally in its snapshot, checked
--                                   at write by store/observation_repo.py)
--   content.review_aspects          counts per hotel x theme (code-computed, display only)
--   content.v_published_review_aspects, content.v_public_aspect_sources
--                                   what app_web reads: counts, and source domains/URLs, never text
--   pipeline.v_queue_aspects        published hotels with the start of their last succeeded run
--   pipeline.v_queue_summary        replaced: observations in a theme the summary used re-trigger

CREATE SCHEMA private;

CREATE TYPE content.review_theme AS ENUM (
  'location', 'transit', 'rooms', 'noise', 'service', 'cleanliness', 'amenities', 'dining',
  'views', 'value', 'accessibility');
CREATE TYPE private.observation_stance AS ENUM ('positive', 'negative', 'neutral');

CREATE TABLE private.observations (
  id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  hotel_id       uuid NOT NULL REFERENCES core.hotels(id) ON DELETE CASCADE,
  theme          content.review_theme NOT NULL,
  stance         private.observation_stance NOT NULL,
  snapshot_id    bigint NOT NULL REFERENCES evidence.snapshots(id),
  paraphrase     text NOT NULL,                      -- private
  evidence_quote text NOT NULL CHECK (length(evidence_quote) >= 8),  -- private
  agent_run_id   uuid NOT NULL REFERENCES pipeline.agent_runs(id),
  observed_at    timestamptz NOT NULL DEFAULT now()
);
-- hotel_id is part of the key: one page may be cited for two hotels
CREATE UNIQUE INDEX observations_dedupe_uq
  ON private.observations (hotel_id, snapshot_id, theme, stance, md5(evidence_quote));
CREATE INDEX observations_hotel_theme_idx ON private.observations (hotel_id, theme, observed_at);

CREATE TABLE content.review_aspects (
  hotel_id    uuid NOT NULL REFERENCES core.hotels(id) ON DELETE CASCADE,
  theme       content.review_theme NOT NULL,
  positive    int NOT NULL,
  negative    int NOT NULL,
  neutral     int NOT NULL,
  sources     int NOT NULL,
  contested   boolean NOT NULL,
  computed_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (hotel_id, theme),
  CHECK (sources >= 2),
  CHECK (positive BETWEEN 0 AND sources),
  CHECK (negative BETWEEN 0 AND sources),
  CHECK (neutral BETWEEN 0 AND sources),
  CHECK (positive + negative + neutral >= sources),
  CHECK (contested = (positive > 0 AND negative > 0))
);

-- Shown aspects of published hotels (counts only).
CREATE VIEW content.v_published_review_aspects AS
SELECT a.hotel_id, a.theme::text AS theme, a.positive, a.negative, a.neutral, a.sources,
       a.contested, a.computed_at
  FROM content.review_aspects a
  JOIN core.hotels h ON h.id = a.hotel_id AND h.status = 'published';

-- The pages behind each shown theme: domain, URL, tier and retrieval date of in-window
-- observations from sources that count (the hotel's own domain and its brand's official domains
-- do not). No stance, paraphrase or quote. The window is 730 days unless the session sets
-- `nychotels.review_window_days` (the aspects code sets it from [reviews] window_days).
CREATE VIEW content.v_public_aspect_sources AS
SELECT DISTINCT o.hotel_id, o.theme::text AS theme, s.domain, s.url, s.trust_tier, sn.retrieved_at
  FROM private.observations o
  JOIN core.hotels h ON h.id = o.hotel_id AND h.status = 'published'
  JOIN content.review_aspects a ON a.hotel_id = o.hotel_id AND a.theme = o.theme
  JOIN evidence.snapshots sn ON sn.id = o.snapshot_id
  JOIN evidence.sources s ON s.id = sn.source_id
  LEFT JOIN core.brands b ON b.id = h.brand_id
 WHERE o.observed_at >= now() - make_interval(days => coalesce(
         nullif(current_setting('nychotels.review_window_days', true), '')::int, 730))
   AND NOT (
     coalesce(
       lower(substring(h.official_url from '^[A-Za-z][A-Za-z0-9+.-]*://([^/:?#]+)')) = s.domain
       OR right(lower(substring(h.official_url from '^[A-Za-z][A-Za-z0-9+.-]*://([^/:?#]+)')),
                length(s.domain) + 1) = '.' || s.domain,
       false)
     OR coalesce(s.domain = ANY (b.official_domains), false));

-- Published hotels and the start of their latest succeeded `review` run (NULL: never). A failed
-- run does not count; a run that found nothing still does.
CREATE VIEW pipeline.v_queue_aspects AS
SELECT h.id AS hotel_id,
       (SELECT max(ar.started_at) FROM pipeline.agent_runs ar
         WHERE ar.hotel_id = h.id AND ar.agent_role = 'review' AND ar.status = 'succeeded')
         AS last_run_at
  FROM core.hotels h
 WHERE h.status = 'published';

-- 011's view, with observations as summarizer input. A published hotel is re-queued when an
-- accepted claim the summarizer uses changed (as before) or when the newest in-window observation
-- in a theme the published summary used (any theme when it has no summary) is newer than the
-- summary. Aspect recomputation and observations aging out never re-trigger. Spec 09's
-- suppression (a succeeded summarizer run newer than the latest input change) uses the same
-- combined time; `review` runs are not summarizer runs and never suppress.
CREATE OR REPLACE VIEW pipeline.v_queue_summary AS
WITH used AS (
  SELECT c.hotel_id, max(c.updated_at) AS changed
    FROM evidence.claims c
   WHERE c.status = 'accepted'
     AND ((c.entity_type = 'nearby_place' AND EXISTS (
             SELECT 1 FROM core.nearby_places np
              WHERE np.id = c.entity_id AND np.kind = 'subway_station'))
          OR (c.entity_type = 'hotel' AND c.attribute IN
              ('name', 'address_line1', 'postal_code', 'official_url', 'geo', 'neighborhood_id')))
   GROUP BY c.hotel_id
), observed AS (
  SELECT o.hotel_id, max(o.observed_at) AS changed
    FROM private.observations o
    LEFT JOIN content.hotel_summaries ps ON ps.hotel_id = o.hotel_id AND ps.status = 'published'
   WHERE o.observed_at >= now() - make_interval(days => coalesce(
           nullif(current_setting('nychotels.review_window_days', true), '')::int, 730))
     AND (ps.id IS NULL OR EXISTS (
           SELECT 1 FROM content.summary_statements st
            WHERE st.summary_id = ps.id AND st.section = o.theme::text))
   GROUP BY o.hotel_id
), changes AS (
  SELECT h.id AS hotel_id, greatest(u.changed, ob.changed) AS changed
    FROM core.hotels h
    LEFT JOIN used u ON u.hotel_id = h.id
    LEFT JOIN observed ob ON ob.hotel_id = h.id
)
SELECT h.id AS hotel_id
  FROM core.hotels h
  LEFT JOIN content.hotel_summaries s ON s.hotel_id = h.id AND s.status = 'published'
  LEFT JOIN changes ch ON ch.hotel_id = h.id
 WHERE h.status = 'published'
   AND (s.id IS NULL OR s.created_at < ch.changed)
   AND NOT COALESCE((
         SELECT ar.status = 'succeeded' AND ar.started_at > COALESCE(ch.changed, '-infinity')
           FROM pipeline.agent_runs ar
          WHERE ar.hotel_id = h.id AND ar.agent_role = 'summarizer'
          ORDER BY ar.started_at DESC LIMIT 1), false);

-- Grants. The pipeline reads and writes observations and aspects; app_web reads only the two
-- content views (no USAGE on `private`, no direct grant on review_aspects).
GRANT USAGE ON SCHEMA private TO app_pipeline;
GRANT SELECT, INSERT ON private.observations TO app_pipeline;
GRANT USAGE ON SEQUENCE private.observations_id_seq TO app_pipeline;
GRANT SELECT, INSERT, UPDATE, DELETE ON content.review_aspects TO app_pipeline;
GRANT SELECT ON content.v_published_review_aspects, content.v_public_aspect_sources,
                pipeline.v_queue_aspects TO app_pipeline;
GRANT SELECT ON content.v_published_review_aspects, content.v_public_aspect_sources TO app_web;
