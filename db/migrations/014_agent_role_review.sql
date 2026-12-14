-- Spec 18: the `review` role (editorial pages -> private observations; no claims, no LLM claims
-- of any kind). An enum value must be committed before any statement uses it, so it has its own
-- file; 015 holds everything that uses it.
ALTER TYPE pipeline.agent_role ADD VALUE IF NOT EXISTS 'review';
