-- Spec 15: the `places` role (deterministic code, no LLM) and five new place kinds.
-- An enum value must be committed before any statement uses it, so these have their own file;
-- 011 holds everything that uses them.
ALTER TYPE pipeline.agent_role ADD VALUE IF NOT EXISTS 'places';
ALTER TYPE core.place_kind ADD VALUE IF NOT EXISTS 'restaurant';
ALTER TYPE core.place_kind ADD VALUE IF NOT EXISTS 'cafe';
ALTER TYPE core.place_kind ADD VALUE IF NOT EXISTS 'bar';
ALTER TYPE core.place_kind ADD VALUE IF NOT EXISTS 'attraction';
ALTER TYPE core.place_kind ADD VALUE IF NOT EXISTS 'grocery';
