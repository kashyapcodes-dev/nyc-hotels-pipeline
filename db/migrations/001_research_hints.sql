-- Spec 07: a reviewer's note and links on where to look (architecture §6, "Reviewer guidance").
-- Never a value and never trust: the orchestrator attaches a hotel's active hints to every
-- explorer and verifier task payload. `attribute` NULL = the whole hotel.
CREATE TABLE pipeline.research_hints (
  id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  hotel_id    uuid NOT NULL REFERENCES core.hotels(id) ON DELETE CASCADE,
  attribute   text,
  note        text NOT NULL CHECK (btrim(note) <> ''),
  urls        text[] NOT NULL DEFAULT '{}' CHECK (cardinality(urls) <= 3),
  created_by  text NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now(),
  active      boolean NOT NULL DEFAULT true
);
CREATE INDEX research_hints_active_idx ON pipeline.research_hints (hotel_id) WHERE active;

GRANT SELECT, INSERT, UPDATE ON pipeline.research_hints TO app_pipeline;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA pipeline TO app_pipeline;
-- rejecting a hotel drops its queued tasks
GRANT DELETE ON pipeline.tasks TO app_pipeline;
