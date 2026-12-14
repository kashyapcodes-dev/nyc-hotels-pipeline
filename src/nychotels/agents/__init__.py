"""LLM agents. Each role is a scout (search + fetch) and a tool-less extractor (architecture §8).

Agents return findings; they never import `evidence` or `store` and write nothing but their
run rows (and, through `fetch_page`, snapshots, which are provenance)."""
