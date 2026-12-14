-- Spec 13: the `details` gatherer role (brand, room count, check-in/out times, pet policy).
-- An enum value must be committed before any statement uses it, so it has its own file.
ALTER TYPE pipeline.agent_role ADD VALUE IF NOT EXISTS 'details';
