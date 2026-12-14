"""Agent harness (spec 02): LLM client, agent loop, tools, tracing, cost, retries, cassette.

Read in this order: llm.py -> agent.py -> tools.py -> untrusted.py; the rest are helpers.
Imports domain and settings only (never store: RunLog is a protocol store implements).
"""
