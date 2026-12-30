-- Issue #7: a station's name does not identify it (two complexes can share one).
--   content.v_published_hotels    each `subway_stations` entry gains `place_id`
--   content.v_public_provenance   appends `place_id`: the `nearby_places` row of a place fact,
--                                 NULL for every other row
-- `place_id` is `core.nearby_places.id`, as in `v_published_places`: one row per complex, reused.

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
                   jsonb_build_object('name', p.name, 'lines', p.lines, 'walk_minutes', p.walk_minutes,
                                      'place_id', p.id)
                   ORDER BY p.distance_m NULLS LAST, p.mta_complex_id, p.walk_minutes, p.id)
            FROM core.nearby_places p
           WHERE p.hotel_id = h.id AND p.kind = 'subway_station' AND p.status = 'verified'),
         '[]'::jsonb) AS subway_stations
  FROM core.hotels h
  LEFT JOIN core.neighborhoods n ON n.id = h.neighborhood_id
  LEFT JOIN content.hotel_summaries s ON s.hotel_id = h.id AND s.status = 'published'
  LEFT JOIN core.brands b ON b.id = h.brand_id
 WHERE h.status = 'published';

CREATE OR REPLACE VIEW content.v_public_provenance AS
WITH facts AS (
  SELECT c.*, rt.name AS room_type_name, np.kind::text AS place_kind, np.name AS place_name,
         np.id AS place_id
    FROM evidence.claims c
    JOIN core.hotels h ON h.id = c.hotel_id AND h.status = 'published'
    LEFT JOIN core.room_types rt ON c.entity_type = 'room_type' AND rt.id = c.entity_id
    LEFT JOIN core.nearby_places np ON c.entity_type = 'nearby_place' AND np.id = c.entity_id
   WHERE c.status IN ('accepted', 'verified', 'conflicted', 'insufficient')
     AND (c.entity_type <> 'room_type' OR rt.status = 'verified')
     AND (c.entity_type <> 'nearby_place' OR np.kind = 'subway_station'
          OR EXISTS (SELECT 1 FROM content.v_published_places pp WHERE pp.place_id = np.id))
)
SELECT f.hotel_id, 'fact'::text AS kind, NULL::uuid AS statement_id,
       f.attribute, f.value, f.status AS claim_status, f.confidence,
       s.domain, s.url, s.trust_tier, sn.retrieved_at,
       coalesce(ar.agent_role::text, 'human') AS role,
       NULL::evidence.verdict AS verdict,
       (f.asserted_by IS NOT NULL) AS confirmed_by_person,
       f.entity_type::text AS entity_type, f.room_type_name,
       f.place_kind, f.place_name, f.place_id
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
       f.entity_type::text, f.room_type_name,
       f.place_kind, f.place_name, f.place_id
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
       NULL, NULL,
       NULL, NULL, NULL
  FROM content.hotel_summaries hs
  JOIN core.hotels h ON h.id = hs.hotel_id AND h.status = 'published'
  JOIN content.summary_statements st ON st.summary_id = hs.id
  JOIN content.statement_citations sc ON sc.statement_id = st.id
  JOIN evidence.snapshots sn ON sn.id = sc.snapshot_id
  JOIN evidence.sources s    ON s.id = sn.source_id
 WHERE hs.status = 'published';
