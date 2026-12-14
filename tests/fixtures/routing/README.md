# Engine responses for the spec 16 tests

`otp_*_<hotel>.json` and `osrm_*_<hotel>.json` are **recorded** from the real local engines
(OpenTripPlanner 2.10.0 GTFS GraphQL `plan`, OSRM v6.0.0) for three fictional hotel points in
`index.json`, by `scripts/record_routing_fixtures.py` against the 2026-12-02 graph build
(departure 10:00 on the reference date). Exception: `otp_lga_lantern.json` is an authored empty
plan (a real served point always has a route).

`authored_*`, `otp_walk_only`, `osrm_no_route`, `osrm_malformed` are hand-authored edge cases for
the parser unit tests (two itineraries, a walk-only plan, `NoRoute`, a malformed body).
