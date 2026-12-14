-- Spec 14: room types and the hotel's last renovation year, gathered by the `room` role.
--   core.room_types            one row per (hotel, room type name); columns projected by the gate
--   core.hotels                + last_renovation_year (projected by the gate; optional)
--   evidence.field_policies    + five `room` rows (architecture §5); none is required
--   pipeline.v_queue_room      published hotels with an accepted official_url and no recent room
--                              task; deliberately NOT part of v_queue_enrichment / v_queue_gate
--   v_queue_summary            re-triggers only on accepted claims the summarizer uses
--   content.v_published_room_types, v_published_hotels, v_public_provenance
--   the old design's `core.renovations` table is dropped from the design (one column instead)

CREATE TABLE core.room_types (
  id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  hotel_id      uuid NOT NULL REFERENCES core.hotels(id) ON DELETE CASCADE,
  name          text NOT NULL,                          -- identity, set when the row is created
  status        core.entity_status NOT NULL DEFAULT 'candidate',  -- verified: name + sq_ft accepted
  sq_ft_min     integer,                                -- projected from the accepted `sq_ft`
  sq_ft_max     integer,
  bed_config    core.bed_config,
  max_occupancy smallint,
  created_at    timestamptz NOT NULL DEFAULT now(),
  updated_at    timestamptz NOT NULL DEFAULT now(),
  UNIQUE (hotel_id, name),
  CHECK (sq_ft_min > 0),
  CHECK (sq_ft_max >= sq_ft_min),
  CHECK ((sq_ft_min IS NULL) = (sq_ft_max IS NULL)),
  CHECK (max_occupancy BETWEEN 1 AND 12)
);
CREATE TRIGGER room_types_touch BEFORE UPDATE ON core.room_types
  FOR EACH ROW EXECUTE FUNCTION core.touch_updated_at();

ALTER TABLE core.hotels
  ADD COLUMN last_renovation_year smallint CHECK (last_renovation_year BETWEEN 1900 AND 2100);

INSERT INTO evidence.field_policies
  (entity_type, attribute, owner_role, required, min_sources, confidence_threshold, ttl_days, description) VALUES
  ('room_type', 'name',          'room', false, 2, 0.85, 365, 'Room type name as the hotel markets it'),
  ('room_type', 'sq_ft',         'room', false, 2, 0.85, 365, '{min, max} in sq ft; projects to sq_ft_min and sq_ft_max'),
  ('room_type', 'bed_config',    'room', false, 2, 0.85, 365, 'king | queen | two_queens | double | two_doubles | twin | two_twins | bunk | other'),
  ('room_type', 'max_occupancy', 'room', false, 2, 0.85, 365, 'Guests the room sleeps at most (1..12)'),
  ('hotel',     'last_renovation_year', 'room', false, 2, 0.85, 365, 'Year of the hotel''s last renovation or reopening');

-- Published hotels with an accepted official URL and no `room` task finished (succeeded or
-- escalated) in the last 90 days. Not part of v_queue_enrichment or v_queue_gate: rooms never
-- delay publishing, and a published hotel with pending room claims never re-enters the gate view.
CREATE VIEW pipeline.v_queue_room AS
SELECT h.id AS hotel_id
  FROM core.hotels h
 WHERE h.status = 'published'
   AND EXISTS (
     SELECT 1 FROM evidence.claims c
      WHERE c.entity_type = 'hotel' AND c.entity_id = h.id AND c.attribute = 'official_url'
        AND c.status = 'accepted')
   AND NOT EXISTS (
     SELECT 1 FROM pipeline.tasks t
      WHERE t.hotel_id = h.id AND t.agent_role = 'room'
        AND t.status IN ('succeeded', 'escalated')
        AND t.finished_at > now() - interval '90 days');

-- Summaries are re-made only when an accepted claim the summarizer uses changes: identity and
-- system fields (hotel name, address, ZIP, website, geo, neighborhood) and station facts.
-- Details, room and renovation claims never trigger one. (002's rule otherwise unchanged.)
CREATE OR REPLACE VIEW pipeline.v_queue_summary AS
SELECT h.id AS hotel_id
  FROM core.hotels h
  LEFT JOIN content.hotel_summaries s ON s.hotel_id = h.id AND s.status = 'published'
 WHERE h.status = 'published'
   AND (s.id IS NULL OR s.created_at < (
         SELECT max(c.updated_at) FROM evidence.claims c
          WHERE c.hotel_id = h.id AND c.status = 'accepted'
            AND (c.entity_type = 'nearby_place'
                 OR (c.entity_type = 'hotel' AND c.attribute IN
                     ('name', 'address_line1', 'postal_code', 'official_url', 'geo',
                      'neighborhood_id')))))
   AND NOT COALESCE((
         SELECT ar.status = 'succeeded'
                AND ar.started_at > COALESCE((SELECT max(c.updated_at) FROM evidence.claims c
                                               WHERE c.hotel_id = h.id AND c.status = 'accepted'
                                                 AND (c.entity_type = 'nearby_place'
                                                      OR (c.entity_type = 'hotel' AND c.attribute IN
                                                          ('name', 'address_line1', 'postal_code',
                                                           'official_url', 'geo',
                                                           'neighborhood_id')))),
                                             '-infinity')
           FROM pipeline.agent_runs ar
          WHERE ar.hotel_id = h.id AND ar.agent_role = 'summarizer'
          ORDER BY ar.started_at DESC LIMIT 1), false);

-- Verified room types of published hotels (no excerpts). The site reads rooms only here.
CREATE VIEW content.v_published_room_types AS
SELECT r.hotel_id, r.id AS room_type_id, r.name, r.sq_ft_min, r.sq_ft_max,
       r.bed_config, r.max_occupancy
  FROM core.room_types r
  JOIN core.hotels h ON h.id = r.hotel_id AND h.status = 'published'
 WHERE r.status = 'verified';

-- New columns go last (CREATE OR REPLACE keeps the grants).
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
       h.room_count, h.check_in_time, h.check_out_time, h.pets_allowed,
       h.last_renovation_year
  FROM core.hotels h
  LEFT JOIN core.neighborhoods n ON n.id = h.neighborhood_id
  LEFT JOIN content.hotel_summaries s ON s.hotel_id = h.id AND s.status = 'published'
  LEFT JOIN core.brands b ON b.id = h.brand_id
 WHERE h.status = 'published';

-- Provenance for the public pages (published hotels only). Spec 14 adds the claims of verified
-- room types, with `entity_type` and `room_type_name` (NULL for hotel claims) so `name` is not
-- ambiguous. A room type without an accepted size has no rows. Never excerpts or page text.
CREATE OR REPLACE VIEW content.v_public_provenance AS
WITH facts AS (
  SELECT c.*, rt.name AS room_type_name
    FROM evidence.claims c
    JOIN core.hotels h ON h.id = c.hotel_id AND h.status = 'published'
    LEFT JOIN core.room_types rt ON c.entity_type = 'room_type' AND rt.id = c.entity_id
   WHERE c.status IN ('accepted', 'verified', 'conflicted', 'insufficient')
     AND (c.entity_type <> 'room_type' OR rt.status = 'verified')
)
SELECT f.hotel_id, 'fact'::text AS kind, NULL::uuid AS statement_id,
       f.attribute, f.value, f.status AS claim_status, f.confidence,
       s.domain, s.url, s.trust_tier, sn.retrieved_at,
       coalesce(ar.agent_role::text, 'human') AS role,
       NULL::evidence.verdict AS verdict,
       (f.asserted_by IS NOT NULL) AS confirmed_by_person,
       f.entity_type::text AS entity_type, f.room_type_name
  FROM facts f
  JOIN evidence.snapshots sn ON sn.id = f.snapshot_id
  JOIN evidence.sources s    ON s.id = sn.source_id
  LEFT JOIN pipeline.agent_runs ar ON ar.id = f.agent_run_id
UNION ALL
SELECT f.hotel_id, 'fact', NULL,
       f.attribute, f.value, f.status, f.confidence,
       s.domain, s.url, s.trust_tier, sn.retrieved_at,
       ar.agent_role::text, v.verdict,
       (f.asserted_by IS NOT NULL),
       f.entity_type::text, f.room_type_name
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
       false,
       NULL, NULL
  FROM content.hotel_summaries hs
  JOIN core.hotels h ON h.id = hs.hotel_id AND h.status = 'published'
  JOIN content.summary_statements st ON st.summary_id = hs.id
  JOIN content.statement_citations sc ON sc.statement_id = st.id
  JOIN evidence.snapshots sn ON sn.id = sc.snapshot_id
  JOIN evidence.sources s    ON s.id = sn.source_id
 WHERE hs.status = 'published';

-- The pipeline reads and writes room types; the site reads them only through the view.
GRANT SELECT, INSERT, UPDATE ON core.room_types TO app_pipeline;
GRANT SELECT ON pipeline.v_queue_room TO app_pipeline;
GRANT SELECT ON content.v_published_room_types TO app_web;
GRANT SELECT ON content.v_public_provenance TO app_web;
