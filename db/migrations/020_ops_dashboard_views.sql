-- Spec 23: batch spend ledger and the aggregate views behind the local /dashboard.
-- Aggregate only: no hotel id, slug, name, claim value or text column. Read as app_pipeline
-- (explicit GRANT below: views created after 005 are not covered by its ALL TABLES grant);
-- app_web gets nothing on ops (spec 12).

-- Ledger: agent_runs cost per seed batch (all roles, retries and cancelled runs included).
-- Retro runs have no hotel, so they stay outside it.
CREATE VIEW ops.v_batch_spend AS
SELECT h.seed_batch, coalesce(sum(r.cost_usd), 0)::numeric(12,6) AS cost_usd
FROM core.hotels h JOIN pipeline.agent_runs r ON r.hotel_id = h.id
WHERE h.seed_batch IS NOT NULL
GROUP BY h.seed_batch;

CREATE VIEW ops.v_dash_funnel AS
SELECT seed_batch,
       count(*)                                                      AS loaded,
       count(*) FILTER (WHERE status = 'published')                  AS published,
       count(*) FILTER (WHERE status = 'needs_review')               AS needs_review,
       count(*) FILTER (WHERE status = 'rejected')                   AS rejected,
       count(*) FILTER (WHERE status NOT IN ('published', 'needs_review', 'rejected')) AS other
FROM core.hotels WHERE seed_batch IS NOT NULL
GROUP BY seed_batch;

CREATE VIEW ops.v_dash_batch_kpis AS
SELECT seed_batch, published, human_claims, human_claims_per_published, first_pass_publish_rate
FROM ops.v_batch_kpis WHERE seed_batch IS NOT NULL;

CREATE VIEW ops.v_dash_verification_rates AS
SELECT c.attribute,
       count(*) FILTER (WHERE v.verdict = 'supports')     AS supports,
       count(*) FILTER (WHERE v.verdict = 'contradicts')  AS contradicts,
       count(*) FILTER (WHERE v.verdict = 'insufficient') AS inconclusive,
       count(*)                                           AS total
FROM evidence.verifications v
JOIN evidence.claims c ON c.id = v.claim_id
JOIN core.hotels h ON h.id = c.hotel_id
WHERE h.seed_batch IS NOT NULL
GROUP BY c.attribute;

CREATE VIEW ops.v_dash_cost AS
SELECT f.seed_batch, f.published,
       coalesce(s.cost_usd, 0)::numeric(12,6) AS cost_usd,
       round(coalesce(s.cost_usd, 0) / nullif(f.published, 0), 4) AS cost_per_published_usd
FROM ops.v_dash_funnel f LEFT JOIN ops.v_batch_spend s ON s.seed_batch = f.seed_batch;

CREATE VIEW ops.v_dash_latency AS
SELECT agent_role::text AS role, count(*) AS runs,
       percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms) AS p95_latency_ms
FROM pipeline.agent_runs WHERE latency_ms IS NOT NULL
GROUP BY agent_role;

GRANT SELECT ON ops.v_batch_spend, ops.v_dash_funnel, ops.v_dash_batch_kpis,
  ops.v_dash_verification_rates, ops.v_dash_cost, ops.v_dash_latency TO app_pipeline;
