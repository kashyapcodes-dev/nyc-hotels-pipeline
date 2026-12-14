-- Spec 19: chat backend.
--   chat                     new schema: conversations, messages, message_citations, shortlist_items
--   chat.message_role        user | assistant
--   content.v_chat_search    published summary bodies and aspect rows ("theme stance") for
--                            Postgres full-text search (tsvector computed in the query)
--   app_chat                 role of the chat API: SELECT on six published content views,
--                            SELECT/INSERT (+ UPDATE on conversations) on chat.*; nothing else

CREATE SCHEMA chat;

CREATE TYPE chat.message_role AS ENUM ('user', 'assistant');

CREATE TABLE chat.conversations (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  created_at  timestamptz NOT NULL DEFAULT now(),
  updated_at  timestamptz NOT NULL DEFAULT now(),
  client_hash text,                     -- HMAC-SHA256(CHAT_IP_SALT, client ip); never the raw IP
  token_hash  char(64) NOT NULL         -- SHA-256 hex of the per-conversation token
);
CREATE INDEX conversations_updated_at_idx ON chat.conversations (updated_at);

CREATE TABLE chat.messages (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  conversation_id uuid NOT NULL REFERENCES chat.conversations(id) ON DELETE CASCADE,
  seq             int NOT NULL,
  role            chat.message_role NOT NULL,
  content         text NOT NULL,        -- user text as received; assistant: reply.text or the fixed error text
  reply           jsonb,                -- the validated ChatReply (ids, fact keys, prose; never rendered numbers)
  input_tokens    int,
  output_tokens   int,
  cost_usd        numeric(12,6),
  trace_id        char(32),
  created_at      timestamptz NOT NULL DEFAULT now(),
  UNIQUE (conversation_id, seq),
  CHECK (reply IS NULL OR role = 'assistant')
);

CREATE TABLE chat.message_citations (
  message_id uuid NOT NULL REFERENCES chat.messages(id) ON DELETE CASCADE,
  hotel_id   uuid NOT NULL REFERENCES core.hotels(id),
  fact_key   text NOT NULL,
  PRIMARY KEY (message_id, hotel_id, fact_key)
);

CREATE TABLE chat.shortlist_items (
  message_id      uuid NOT NULL REFERENCES chat.messages(id) ON DELETE CASCADE,
  conversation_id uuid NOT NULL REFERENCES chat.conversations(id) ON DELETE CASCADE,
  hotel_id        uuid NOT NULL REFERENCES core.hotels(id),
  position        smallint NOT NULL CHECK (position BETWEEN 1 AND 5),
  is_final_pick   boolean NOT NULL DEFAULT false,
  PRIMARY KEY (message_id, hotel_id)
);
CREATE INDEX shortlist_items_conversation_idx ON chat.shortlist_items (conversation_id);

-- Full-text corpus of published hotels: the published summary body, and one row per shown
-- aspect rendered "theme stance" (stance: `mixed` if contested, else the strictly highest count,
-- `mixed` on a tie). No excerpts, no paraphrases.
CREATE VIEW content.v_chat_search AS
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

-- Role of the chat API. Explicit per-object grants (no ALL TABLES); no DELETE anywhere.
DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_chat') THEN CREATE ROLE app_chat NOLOGIN; END IF;
END $$;

GRANT USAGE ON SCHEMA content, chat TO app_chat;
GRANT SELECT ON content.v_published_hotels, content.v_published_room_types,
                content.v_published_places, content.v_hotel_airport_access,
                content.v_published_review_aspects, content.v_chat_search
  TO app_chat;
GRANT SELECT, INSERT, UPDATE ON chat.conversations TO app_chat;
GRANT SELECT, INSERT ON chat.messages, chat.message_citations, chat.shortlist_items TO app_chat;
