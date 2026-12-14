-- Spec 13: optional hotel facts gathered by the `details` role, the brand catalogue, and
-- the refresh queue.
--   core.brands               seeded from config/brands.yaml by `hotels db init`
--   core.hotels               + brand_id, room_count, check_in_time, check_out_time, pets_allowed
--                             (projected by the gate only; all optional, never block publishing)
--   evidence.field_policies   + five `details` rows (architecture §5)
--   v_queue_enrichment        + `details` (also for published hotels: optional-field rule)
--   v_queue_reverify          accepted claims of published hotels expiring within the window
--   v_published_hotels        + brand, loyalty_program, room_count, times, pets_allowed

CREATE TYPE core.pets_policy AS ENUM ('yes', 'no', 'service_animals_only');

CREATE TABLE core.brands (
  id               integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  name             text NOT NULL UNIQUE,              -- canonical; the `brand` claim value
  parent_id        integer REFERENCES core.brands(id),-- Moxy -> Marriott; never matches its parent
  loyalty_program  text,                              -- read through hotels.brand_id; never a claim
  official_domains text[] NOT NULL DEFAULT '{}',      -- tier 1 official sites (config, not trust)
  aliases          text[] NOT NULL DEFAULT '{}'
);

ALTER TABLE core.hotels
  ADD COLUMN brand_id       integer REFERENCES core.brands(id),
  ADD COLUMN room_count     integer CHECK (room_count > 0),
  ADD COLUMN check_in_time  time,
  ADD COLUMN check_out_time time,
  ADD COLUMN pets_allowed   core.pets_policy;

INSERT INTO evidence.field_policies
  (entity_type, attribute, owner_role, required, min_sources, confidence_threshold, ttl_days, description) VALUES
  ('hotel', 'brand',          'details', false, 2, 0.85, 365, 'Chain brand (core.brands name) or independent; projects to brand_id'),
  ('hotel', 'room_count',     'details', false, 2, 0.85, 365, 'Total rooms and suites'),
  ('hotel', 'check_in_time',  'details', false, 2, 0.85, 180, 'Standard check-in time, HH:MM'),
  ('hotel', 'check_out_time', 'details', false, 2, 0.85, 180, 'Standard check-out time, HH:MM'),
  ('hotel', 'pets_allowed',   'details', false, 2, 0.85, 180, 'yes | no | service_animals_only (policy only, no fees)');

-- Per hotel x gatherer role: owned hotel attributes with no live claim. Skips a (hotel, role)
-- with a succeeded/escalated task in the last 90 days. `system` and `details` wait for the
-- explorer to succeed. `details` gathers optional facts, so it also runs on published hotels
-- (their status never changes for it).
CREATE OR REPLACE VIEW pipeline.v_queue_enrichment AS
SELECT h.id AS hotel_id, fp.owner_role AS agent_role,
       array_agg(fp.attribute ORDER BY fp.attribute) AS missing_attributes
  FROM core.hotels h
  JOIN evidence.field_policies fp
    ON fp.entity_type = 'hotel' AND fp.owner_role IN ('explorer', 'system', 'details')
 WHERE (h.status IN ('discovered', 'enriching', 'verifying')
        OR (h.status = 'published' AND fp.owner_role = 'details'))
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

-- Accepted claims of published hotels expiring within the refresh window
-- (`[refresh] window_days`, passed per transaction as nychotels.refresh_window_days; 14 when
-- unset). A hotel with a live task, or a refresh task (payload `refresh`) finished in the
-- last 7 days, is skipped, so a field that cannot be renewed does not loop every run.
CREATE VIEW pipeline.v_queue_reverify AS
SELECT c.hotel_id, c.id AS claim_id, c.entity_type, c.entity_id, c.attribute,
       fp.owner_role, c.expires_at
  FROM evidence.claims c
  JOIN core.hotels h ON h.id = c.hotel_id AND h.status = 'published'
  JOIN evidence.field_policies fp ON fp.entity_type = c.entity_type AND fp.attribute = c.attribute
 WHERE c.status = 'accepted'
   AND c.expires_at < now() + make_interval(days => coalesce(
         nullif(current_setting('nychotels.refresh_window_days', true), '')::int, 14))
   AND NOT EXISTS (
     SELECT 1 FROM pipeline.tasks t
      WHERE t.hotel_id = c.hotel_id AND t.status IN ('queued', 'running')
        AND t.agent_role IN ('verifier', 'explorer', 'details', 'system'))
   AND NOT EXISTS (
     SELECT 1 FROM pipeline.tasks t
      WHERE t.hotel_id = c.hotel_id AND t.payload ? 'refresh'
        AND t.status IN ('succeeded', 'escalated')
        AND t.finished_at > now() - interval '7 days');

-- Read model for the static site: new columns go last (CREATE OR REPLACE keeps the grants).
CREATE OR REPLACE VIEW content.v_published_hotels AS
SELECT h.id, h.slug, h.name, h.address_line1, h.postal_code, h.lat, h.lng,
       h.official_url, h.confidence, h.published_at,
       n.slug AS neighborhood_slug, n.name AS neighborhood,
       (SELECT jsonb_build_object('name', p.name, 'lines', p.lines, 'walk_minutes', p.walk_minutes)
          FROM core.nearby_places p
         WHERE p.hotel_id = h.id AND p.kind = 'subway_station' AND p.status = 'verified'
         ORDER BY p.walk_minutes NULLS LAST LIMIT 1) AS nearest_subway,
       s.id AS summary_id, s.headline, s.body_md,
       b.name AS brand, b.loyalty_program,
       h.room_count, h.check_in_time, h.check_out_time, h.pets_allowed
  FROM core.hotels h
  LEFT JOIN core.neighborhoods n ON n.id = h.neighborhood_id
  LEFT JOIN content.hotel_summaries s ON s.hotel_id = h.id AND s.status = 'published'
  LEFT JOIN core.brands b ON b.id = h.brand_id
 WHERE h.status = 'published';

-- Pipeline reads and writes the catalogue; the site reads brands only through the view.
GRANT SELECT, INSERT, UPDATE ON core.brands TO app_pipeline;
GRANT SELECT ON pipeline.v_queue_reverify TO app_pipeline;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA core TO app_pipeline;
