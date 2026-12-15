-- Read access for the website's chat API (the chat tables live in the website repo).
--   content.v_chat_search    published summary bodies and aspect rows ("theme stance") for
--                            Postgres full-text search (tsvector computed in the query)
--   app_chat                 NOLOGIN role of the chat API: SELECT on six published content views.
--                            The website repo's own schema grants it the chat.* tables.
-- Idempotent: this file was renamed from 016_chat.sql, so a database that applied the old name
-- runs it again once.

-- Full-text corpus of published hotels: the published summary body, and one row per shown
-- aspect rendered "theme stance" (stance: `mixed` if contested, else the strictly highest count,
-- `mixed` on a tie). No excerpts, no paraphrases.
CREATE OR REPLACE VIEW content.v_chat_search AS
SELECT h.id AS hotel_id, 'summary'::text AS kind, s.body_md AS text
  FROM core.hotels h
  JOIN content.hotel_summaries s ON s.hotel_id = h.id AND s.status = 'published'
 WHERE h.status = 'published'
UNION ALL
SELECT a.hotel_id, 'aspect'::text AS kind,
       replace(a.theme, '_', ' ') || ' ' || CASE
         WHEN a.contested THEN 'mixed'
         WHEN a.positive > greatest(a.negative, a.neutral) THEN 'positive'
         WHEN a.negative > greatest(a.positive, a.neutral) THEN 'negative'
         WHEN a.neutral > greatest(a.positive, a.negative) THEN 'neutral'
         ELSE 'mixed' END AS text
  FROM content.v_published_review_aspects a;

-- Explicit per-object grants (no ALL TABLES).
DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_chat') THEN CREATE ROLE app_chat NOLOGIN; END IF;
END $$;

GRANT USAGE ON SCHEMA content TO app_chat;
GRANT SELECT ON content.v_published_hotels, content.v_published_room_types,
                content.v_published_places, content.v_hotel_airport_access,
                content.v_published_review_aspects, content.v_chat_search
  TO app_chat;
