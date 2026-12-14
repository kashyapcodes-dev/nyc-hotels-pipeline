-- Spec 16: estimated transit and car times from JFK, LGA and EWR to each published hotel.
-- Derived values computed by pipeline/airports.py from the hotel's accepted geo: no claims, no
-- verifier, no gate. The table never writes a projected column or a status.
--   core.airport, core.access_mode        enums
--   core.hotel_airport_access             one row per (hotel, airport, mode)
--   content.v_hotel_airport_access        published hotels only; the site reads it here

CREATE TYPE core.airport     AS ENUM ('jfk', 'lga', 'ewr');
CREATE TYPE core.access_mode AS ENUM ('transit', 'car');

CREATE TABLE core.hotel_airport_access (
  hotel_id            uuid NOT NULL REFERENCES core.hotels(id) ON DELETE CASCADE,
  airport             core.airport NOT NULL,
  mode                core.access_mode NOT NULL,
  minutes             int CHECK (minutes IS NULL OR minutes > 0),
  transfers           int CHECK (transfers IS NULL OR transfers >= 0),
  route_summary       text,
  geo_lat             numeric NOT NULL,            -- accepted coordinates used (staleness, provenance)
  geo_lng             numeric NOT NULL,
  computed_at         timestamptz NOT NULL,
  method_version      text NOT NULL,
  feed_versions       jsonb NOT NULL,
  reference_departure timestamptz NOT NULL,
  PRIMARY KEY (hotel_id, airport, mode),
  -- only the EWR transit row is text-only
  CONSTRAINT airport_access_minutes_rule CHECK (
    (airport = 'ewr' AND mode = 'transit' AND minutes IS NULL)
    OR ((airport <> 'ewr' OR mode <> 'transit') AND minutes IS NOT NULL))
);

CREATE VIEW content.v_hotel_airport_access AS
SELECT a.hotel_id, a.airport::text AS airport, a.mode::text AS mode, a.minutes, a.transfers,
       a.route_summary, a.computed_at, a.method_version, a.feed_versions,
       a.reference_departure, a.geo_lat, a.geo_lng
  FROM core.hotel_airport_access a
  JOIN core.hotels h ON h.id = a.hotel_id AND h.status = 'published';

GRANT SELECT, INSERT, UPDATE, DELETE ON core.hotel_airport_access TO app_pipeline;
GRANT SELECT ON content.v_hotel_airport_access TO app_pipeline;
GRANT SELECT ON content.v_hotel_airport_access TO app_web;
