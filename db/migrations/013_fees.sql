-- Spec 17: mandatory and pet fees, gathered by the `details` role.
--   core.fee_kind              enum none | per_night | per_stay
--   core.hotels                + three columns per fee, projected by the gate (optional, never
--                              block publishing); CHECKs keep kind, amount and name consistent
--   evidence.field_policies    + `mandatory_fee`, `pet_fee` (owner `details`, optional)
--   content.v_published_hotels + the six fee columns (last, so CREATE OR REPLACE keeps grants)
-- `pipeline.v_queue_enrichment` is data-driven (one row per owned attribute with no live claim),
-- so the new policy rows put the fee attributes in the `details` missing list with no change.
-- `v_queue_summary` is unchanged: fee claims are not in its allowlist.
-- Taxes are config (config/tax_rules.yaml), not tables or claims.

CREATE TYPE core.fee_kind AS ENUM ('none', 'per_night', 'per_stay');

ALTER TABLE core.hotels
  ADD COLUMN mandatory_fee_kind       core.fee_kind,
  ADD COLUMN mandatory_fee_amount_usd numeric(7,2),
  ADD COLUMN mandatory_fee_name       text,
  ADD COLUMN pet_fee_kind             core.fee_kind,
  ADD COLUMN pet_fee_amount_usd       numeric(7,2),
  ADD COLUMN pet_fee_name             text,
  ADD CONSTRAINT hotels_mandatory_fee_consistent CHECK (CASE
    WHEN mandatory_fee_kind IS NULL THEN mandatory_fee_amount_usd IS NULL AND mandatory_fee_name IS NULL
    WHEN mandatory_fee_kind = 'none' THEN mandatory_fee_amount_usd IS NULL
    ELSE coalesce(mandatory_fee_amount_usd > 0, false) END),
  ADD CONSTRAINT hotels_pet_fee_consistent CHECK (CASE
    WHEN pet_fee_kind IS NULL THEN pet_fee_amount_usd IS NULL AND pet_fee_name IS NULL
    WHEN pet_fee_kind = 'none' THEN pet_fee_amount_usd IS NULL
    ELSE coalesce(pet_fee_amount_usd > 0, false) END);

INSERT INTO evidence.field_policies
  (entity_type, attribute, owner_role, required, min_sources, confidence_threshold, ttl_days, description) VALUES
  ('hotel', 'mandatory_fee', 'details', false, 2, 0.85, 90,
   'Total mandatory fee per night or per stay (none | per_night | per_stay, amount_usd, name)'),
  ('hotel', 'pet_fee', 'details', false, 2, 0.85, 90,
   'Charge for one pet per night or per stay (same shape as mandatory_fee)');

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
       h.last_renovation_year,
       h.mandatory_fee_kind::text AS mandatory_fee_kind, h.mandatory_fee_amount_usd,
       h.mandatory_fee_name,
       h.pet_fee_kind::text AS pet_fee_kind, h.pet_fee_amount_usd, h.pet_fee_name
  FROM core.hotels h
  LEFT JOIN core.neighborhoods n ON n.id = h.neighborhood_id
  LEFT JOIN content.hotel_summaries s ON s.hotel_id = h.id AND s.status = 'published'
  LEFT JOIN core.brands b ON b.id = h.brand_id
 WHERE h.status = 'published';
