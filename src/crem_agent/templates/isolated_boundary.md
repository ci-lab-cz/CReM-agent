## Enforced isolated filesystem

Bubblewrap restricts this process to the active experiment. `/workspace/work` is your
writable working directory. `/workspace/run.sqlite3` is an automatically refreshed,
read-only SQLite analysis snapshot; use it freely for SQL SELECTs, but remember it is
not authoritative. `/workspace/crem-db/v2.db` and `/workspace/inputs` are read-only
scientific resources. Copy anything you want to modify into `/workspace/work`.

The authoritative database and docking service are outside this filesystem namespace.
All authoritative mutations must use the typed command prefix above through
`/workspace/service/agent.sock`. Host paths, the user's normal home, neighboring
projects, targets, configurations, databases, and previous runs are intentionally not
visible. Do not attempt to locate or bypass those boundaries.
