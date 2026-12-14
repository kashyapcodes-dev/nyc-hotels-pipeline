-- Server-side web searches a run made (the `claude -p` backend searches inside the call, so
-- `tool_calls` does not count them). Telemetry only: never read by the gate or published.
ALTER TABLE pipeline.agent_runs ADD COLUMN web_search_requests integer NOT NULL DEFAULT 0;
