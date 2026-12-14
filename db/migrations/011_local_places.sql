-- Spec 15: verified places to eat, drink, see and shop within a 10-minute estimated walk.
--   core.nearby_places           + category_detail, inspection_grade, inspection_date (gate-projected)
--   evidence.field_policies      + authority_of_record flag; two `places` rows; walk_minutes TTL 90
--   verifications_independent    system-class roles (`system`, `places`) verify only each other's claims
--   v_queue_places               published hotels with an accepted geo and no recent places task
--   v_queue_verification         never offers a `places` claim to a verifier (code cross-checks it)
--   v_queue_summary              re-triggers only on subway station claims among place claims
--   v_queue_reverify             + place_kind; a live `places` task also blocks it
--   content.v_published_places   the site reads places only here
--   content.v_public_provenance  + place_kind, place_name

ALTER TABLE core.nearby_places
  ADD COLUMN category_detail   text,                                      -- DOHMH cuisine (restaurants)
  ADD COLUMN inspection_grade  char(1) CHECK (inspection_grade IN ('A', 'B', 'C')),
  ADD COLUMN inspection_date   date;                                      -- date of that grade

-- The issuing agency's own record needs no second publisher once the place itself is confirmed
-- by two (architecture section 6, authority-of-record rule).
ALTER TABLE evidence.field_policies
  ADD COLUMN authority_of_record boolean NOT NULL DEFAULT false;

INSERT INTO evidence.field_policies
  (entity_type, attribute, owner_role, required, min_sources, confidence_threshold, ttl_days,
   description, authority_of_record) VALUES
  ('nearby_place', 'category_detail',  'places', false, 1, 0.85, 90,
   'DOHMH cuisine description of a restaurant', true),
  ('nearby_place', 'inspection_grade', 'places', false, 1, 0.85, 90,
   '{grade, date}: latest DOHMH letter grade of a restaurant; projects to inspection_grade and inspection_date', true);

-- 90 days for every nearby_place row (the subway station too); `lines` already was 90.
UPDATE evidence.field_policies SET ttl_days = 90
 WHERE entity_type = 'nearby_place' AND attribute = 'walk_minutes';

-- Claims by system-class roles (`system`, `places`) are verified only by system-class runs;
-- every other claim by a `verifier` run. The different-domain rule is unchanged.
CREATE OR REPLACE FUNCTION evidence.enforce_independent_verification() RETURNS trigger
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

  IF claim_role IN ('system', 'places') THEN
    IF v_role IS NULL OR v_role NOT IN ('system', 'places') THEN
      RAISE EXCEPTION 'system-class claim % must be verified by a system or places run (got %)', NEW.claim_id, v_role;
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

-- Published hotels with an accepted geo and no `places` task finished (succeeded or escalated)
-- in the last 90 days. Not part of v_queue_enrichment or v_queue_gate: places never delay
-- publishing and never change a hotel's status.
CREATE VIEW pipeline.v_queue_places AS
SELECT h.id AS hotel_id
  FROM core.hotels h
 WHERE h.status = 'published'
   AND EXISTS (
     SELECT 1 FROM evidence.claims c
      WHERE c.entity_type = 'hotel' AND c.entity_id = h.id AND c.attribute = 'geo'
        AND c.status = 'accepted')
   AND NOT EXISTS (
     SELECT 1 FROM pipeline.tasks t
      WHERE t.hotel_id = h.id AND t.agent_role = 'places'
        AND t.status IN ('succeeded', 'escalated')
        AND t.finished_at > now() - interval '90 days');

-- Claims awaiting a verifier: pending, authored by an agent run that is not system-class (code
-- cross-checks those itself; never a human), with no verification row and no escalated verifier
-- task after the claim.
CREATE OR REPLACE VIEW pipeline.v_queue_verification AS
SELECT c.hotel_id, array_agg(c.id ORDER BY c.created_at) AS claim_ids, min(c.created_at) AS oldest
  FROM evidence.claims c
  JOIN pipeline.agent_runs ar ON ar.id = c.agent_run_id
 WHERE c.status = 'pending'
   AND ar.agent_role NOT IN ('system', 'places')
   AND NOT EXISTS (SELECT 1 FROM evidence.verifications v WHERE v.claim_id = c.id)
   AND NOT EXISTS (
     SELECT 1 FROM pipeline.tasks t
      WHERE t.hotel_id = c.hotel_id AND t.agent_role = 'verifier'
        AND t.status = 'escalated' AND t.finished_at > c.created_at)
 GROUP BY c.hotel_id;

-- Summaries are re-made only when an accepted claim the summarizer uses changes (009's rule):
-- among place claims only the subway station's count; restaurants and the like never do.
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
)
SELECT h.id AS hotel_id
  FROM core.hotels h
  LEFT JOIN content.hotel_summaries s ON s.hotel_id = h.id AND s.status = 'published'
  LEFT JOIN used u ON u.hotel_id = h.id
 WHERE h.status = 'published'
   AND (s.id IS NULL OR s.created_at < u.changed)
   AND NOT COALESCE((
         SELECT ar.status = 'succeeded' AND ar.started_at > COALESCE(u.changed, '-infinity')
           FROM pipeline.agent_runs ar
          WHERE ar.hotel_id = h.id AND ar.agent_role = 'summarizer'
          ORDER BY ar.started_at DESC LIMIT 1), false);

-- 007's view with `place_kind` appended (NULL for hotel and room claims) so a refresh can route
-- a place claim to the places role; a live `places` task also blocks a hotel.
CREATE OR REPLACE VIEW pipeline.v_queue_reverify AS
SELECT c.hotel_id, c.id AS claim_id, c.entity_type, c.entity_id, c.attribute,
       fp.owner_role, c.expires_at, np.kind::text AS place_kind
  FROM evidence.claims c
  JOIN core.hotels h ON h.id = c.hotel_id AND h.status = 'published'
  JOIN evidence.field_policies fp ON fp.entity_type = c.entity_type AND fp.attribute = c.attribute
  LEFT JOIN core.nearby_places np ON c.entity_type = 'nearby_place' AND np.id = c.entity_id
 WHERE c.status = 'accepted'
   AND c.expires_at < now() + make_interval(days => coalesce(
         nullif(current_setting('nychotels.refresh_window_days', true), '')::int, 14))
   AND NOT EXISTS (
     SELECT 1 FROM pipeline.tasks t
      WHERE t.hotel_id = c.hotel_id AND t.status IN ('queued', 'running')
        AND t.agent_role IN ('verifier', 'explorer', 'details', 'system', 'places'))
   AND NOT EXISTS (
     SELECT 1 FROM pipeline.tasks t
      WHERE t.hotel_id = c.hotel_id AND t.payload ? 'refresh'
        AND t.status IN ('succeeded', 'escalated')
        AND t.finished_at > now() - interval '7 days');

-- Verified places of published hotels with a live accepted walk time (no excerpts, no ids of
-- third-party records). The site reads places only here.
CREATE VIEW content.v_published_places AS
SELECT p.hotel_id, p.id AS place_id, p.kind::text AS kind, p.name, p.category_detail,
       p.inspection_grade, p.inspection_date, p.walk_minutes
  FROM core.nearby_places p
  JOIN core.hotels h ON h.id = p.hotel_id AND h.status = 'published'
 WHERE p.kind <> 'subway_station'
   AND p.status = 'verified'
   AND EXISTS (
     SELECT 1 FROM evidence.claims c
      WHERE c.entity_type = 'nearby_place' AND c.entity_id = p.id
        AND c.attribute = 'walk_minutes' AND c.status = 'accepted'
        AND (c.expires_at IS NULL OR c.expires_at > now()));

-- Provenance for the public pages (published hotels only). Spec 15 adds `place_kind` and
-- `place_name` (NULL for hotel facts) so place claims are listed by place; a food, attraction
-- or grocery place has rows only while it is shown (in v_published_places). Never excerpts.
CREATE OR REPLACE VIEW content.v_public_provenance AS
WITH facts AS (
  SELECT c.*, rt.name AS room_type_name, np.kind::text AS place_kind, np.name AS place_name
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
       f.place_kind, f.place_name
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
       f.place_kind, f.place_name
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
       NULL, NULL
  FROM content.hotel_summaries hs
  JOIN core.hotels h ON h.id = hs.hotel_id AND h.status = 'published'
  JOIN content.summary_statements st ON st.summary_id = hs.id
  JOIN content.statement_citations sc ON sc.statement_id = st.id
  JOIN evidence.snapshots sn ON sn.id = sc.snapshot_id
  JOIN evidence.sources s    ON s.id = sn.source_id
 WHERE hs.status = 'published';

GRANT SELECT ON pipeline.v_queue_places TO app_pipeline;
GRANT SELECT ON content.v_published_places TO app_web;
GRANT SELECT ON content.v_public_provenance TO app_web;
