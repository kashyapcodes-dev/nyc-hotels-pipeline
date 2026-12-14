# Smoke cassette

Recordings for `hotels harness smoke --replay`. One JSON file per request (key = sha256 of the request). No auth headers are stored.

Recorded live against `claude-sonnet-5-5` on 2026-11-28. Running `uv run hotels harness smoke` with a real key records a fresh set and replaces these only if the run succeeds. Commit the new files.
