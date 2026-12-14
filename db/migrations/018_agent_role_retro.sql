-- Spec 22: the `retro` role (the learning-loop agent: signals -> improvement findings). An enum
-- value must be committed before any statement uses it, so it has its own file.
ALTER TYPE pipeline.agent_role ADD VALUE IF NOT EXISTS 'retro';
