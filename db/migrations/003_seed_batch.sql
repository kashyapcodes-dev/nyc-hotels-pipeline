-- Spec 11: which seed load inserted a hotel (`hotels seed load FILE --batch bN`).
-- Set on insert only; a later load never changes an existing hotel. The 20 hand-seeded
-- hotels are `seed20`. Bookkeeping only: never projected, never public.
ALTER TABLE core.hotels ADD COLUMN seed_batch text;
UPDATE core.hotels SET seed_batch = 'seed20' WHERE seed_batch IS NULL;
