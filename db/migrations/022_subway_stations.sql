-- Issue #7: the three closest subway stations per hotel.
--   core.nearby_places           + mta_complex_id, distance_m; a station is identified by its complex
--   core.v_closest_station       the one definition of a hotel's closest station
--   content.v_published_hotels   nearest_subway by distance; + subway_stations (last column)
--   pipeline.v_queue_summary     among place claims only the closest station's count
--   evidence.claims_touch        fires only on a real change

ALTER TABLE core.nearby_places
  ADD COLUMN mta_complex_id text,
  ADD COLUMN distance_m     numeric(7,1);  -- metres from the hotel; NULL unless a current top station

-- Two complexes can share a name, so a station's name no longer identifies it.
ALTER TABLE core.nearby_places DROP CONSTRAINT nearby_places_hotel_id_kind_name_key;
CREATE UNIQUE INDEX nearby_places_station_uq ON core.nearby_places (hotel_id, mta_complex_id)
  WHERE kind = 'subway_station';
CREATE UNIQUE INDEX nearby_places_name_uq ON core.nearby_places (hotel_id, kind, name)
  WHERE kind <> 'subway_station';

-- A measured row counts even without claims, so a rejected closest station is never replaced by
-- the second. An unmeasured (pre-022) row counts only while it has a live claim
-- (`store/claim_query.py` LIVE).
CREATE VIEW core.v_closest_station AS
SELECT DISTINCT ON (p.hotel_id) p.hotel_id, p.id AS place_id
  FROM core.nearby_places p
 WHERE p.kind = 'subway_station'
   AND (p.distance_m IS NOT NULL OR EXISTS (
         SELECT 1 FROM evidence.claims c
          WHERE c.entity_type = 'nearby_place' AND c.entity_id = p.id
            AND c.status NOT IN ('rejected', 'superseded')))
 ORDER BY p.hotel_id, p.distance_m NULLS LAST, p.mta_complex_id, p.walk_minutes, p.id;
GRANT SELECT ON core.v_closest_station TO app_pipeline;

CREATE OR REPLACE VIEW content.v_published_hotels AS
SELECT h.id, h.slug, h.name, h.address_line1, h.postal_code, h.lat, h.lng,
       h.official_url, h.confidence, h.published_at,
       n.slug AS neighborhood_slug, n.name AS neighborhood,
       (SELECT jsonb_build_object('name', p.name, 'lines', p.lines, 'walk_minutes', p.walk_minutes)
          FROM core.nearby_places p
         WHERE p.hotel_id = h.id AND p.kind = 'subway_station' AND p.status = 'verified'
         ORDER BY p.distance_m NULLS LAST, p.mta_complex_id, p.walk_minutes, p.id
         LIMIT 1) AS nearest_subway,
       s.id AS summary_id, s.headline, s.body_md,
       b.name AS brand, b.loyalty_program,
       h.room_count, h.check_in_time, h.check_out_time, h.pets_allowed,
       h.last_renovation_year,
       h.mandatory_fee_kind::text AS mandatory_fee_kind, h.mandatory_fee_amount_usd,
       h.mandatory_fee_name,
       h.pet_fee_kind::text AS pet_fee_kind, h.pet_fee_amount_usd, h.pet_fee_name,
       coalesce(
         (SELECT jsonb_agg(
                   jsonb_build_object('name', p.name, 'lines', p.lines, 'walk_minutes', p.walk_minutes)
                   ORDER BY p.distance_m NULLS LAST, p.mta_complex_id, p.walk_minutes, p.id)
            FROM core.nearby_places p
           WHERE p.hotel_id = h.id AND p.kind = 'subway_station' AND p.status = 'verified'),
         '[]'::jsonb) AS subway_stations
  FROM core.hotels h
  LEFT JOIN core.neighborhoods n ON n.id = h.neighborhood_id
  LEFT JOIN content.hotel_summaries s ON s.hotel_id = h.id AND s.status = 'published'
  LEFT JOIN core.brands b ON b.id = h.brand_id
 WHERE h.status = 'published';

CREATE OR REPLACE VIEW pipeline.v_queue_summary AS
WITH used AS (
  SELECT c.hotel_id, max(c.updated_at) AS changed
    FROM evidence.claims c
   WHERE c.status = 'accepted'
     AND ((c.entity_type = 'nearby_place'
           AND c.entity_id IN (SELECT place_id FROM core.v_closest_station))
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

-- A rewrite that changes nothing must not bump `updated_at`: the summary queue reads it.
DROP TRIGGER claims_touch ON evidence.claims;
CREATE TRIGGER claims_touch BEFORE UPDATE ON evidence.claims
  FOR EACH ROW WHEN (OLD.* IS DISTINCT FROM NEW.*) EXECUTE FUNCTION core.touch_updated_at();
