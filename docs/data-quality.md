# Data quality across the seed batches

Status: pending. Written by the implementer after b1..b4 have run (runbook: `docs/runbook-batches.md`) and reviewed by the owner, who owns the narrative. Aggregate numbers only; each table row ends with a source column naming the view or command that produced it. KPI values are reported, not gated.

## Trend

| batch | hotels | published | human claims per published | first-pass rate | cost (USD) | cost per published (USD) | source |
|---|---|---|---|---|---|---|---|

## Applied retro findings

| finding id | category | what changed | commit | source |
|---|---|---|---|---|

## Dismissed retro findings

| finding id | reason | source |
|---|---|---|

## What did not improve

(narrative)

## Total cost against the cap

(total from `ops.v_batch_spend` over b1..b4 against `[batches] total_usd = 220`)
