-- Review reason for an optional field nobody has a claim for yet (the official website).
-- The gate opens such an item while a hotel waits for review: accepting a hotel's official_url
-- promotes its own domain to tier 1 (architecture §6). Bookkeeping only: nothing is projected.
ALTER TYPE pipeline.review_reason ADD VALUE IF NOT EXISTS 'missing';
