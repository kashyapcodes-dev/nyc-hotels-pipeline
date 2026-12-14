-- Spec 14: the `room` gatherer role, the `room_type` entity type and the bed enum.
-- An enum value must be committed before any statement uses it, so these have their own file;
-- 009 holds everything that uses them.
ALTER TYPE pipeline.agent_role ADD VALUE IF NOT EXISTS 'room';
ALTER TYPE evidence.entity_type ADD VALUE IF NOT EXISTS 'room_type';
CREATE TYPE core.bed_config AS ENUM
  ('king', 'queen', 'two_queens', 'double', 'two_doubles', 'twin', 'two_twins', 'bunk', 'other');
