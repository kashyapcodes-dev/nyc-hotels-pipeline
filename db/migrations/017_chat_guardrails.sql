-- Spec 20: chat guardrails.
--   chat.guardrail_events     one row per guardrail activation (layer, action, small structured
--                             detail; never raw user, reply or page text)
--   chat.rate_limit_windows   UNLOGGED fixed-window counters per IP hash (old windows deleted by
--                             the incrementing query)
-- app_chat gets read/write on both; app_web none.

CREATE TABLE chat.guardrail_events (
  id              bigserial PRIMARY KEY,
  conversation_id uuid REFERENCES chat.conversations(id) ON DELETE CASCADE,
  message_id      uuid REFERENCES chat.messages(id) ON DELETE CASCADE,
  layer           text NOT NULL CHECK (layer IN ('budget','rate_limit','turn_cap','cost_cap','hygiene','pii','schema','entity','number','leak','kill_switch','turnstile')),
  action          text NOT NULL CHECK (action IN ('blocked','redacted','regenerated','fallback')),
  detail          jsonb NOT NULL DEFAULT '{}',
  trace_id        text,
  created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX guardrail_events_layer_created_idx ON chat.guardrail_events (layer, created_at);

CREATE UNLOGGED TABLE chat.rate_limit_windows (
  ip_hash      text NOT NULL,
  window_start timestamptz NOT NULL,
  count        int NOT NULL,
  PRIMARY KEY (ip_hash, window_start)
);

GRANT SELECT, INSERT ON chat.guardrail_events TO app_chat;
GRANT USAGE ON SEQUENCE chat.guardrail_events_id_seq TO app_chat;
GRANT SELECT, INSERT, UPDATE, DELETE ON chat.rate_limit_windows TO app_chat;
