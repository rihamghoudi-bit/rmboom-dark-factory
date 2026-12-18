# Exposure stage 3

Pure Python 3.12 standard library; no dependencies. Files: `app.py` (service), `planner.py`
(daily plan: requirements-aware, exact rule 4), `versions.py` (ecosystem version orders),
`dashboard.py` (`GET /dashboard`).

    docker build -t exposure-s3 .
    docker run --rm -e PORT=8080 -p 8080:8080 -v exposure-data:/data exposure-s3

State is a write-ahead journal (fsync before every response) in `$DATA_DIR`
(default `/data`), replayed at startup, so it survives `kill -9`.
`POST /_test/import` accepts exports of stage 1, 2 and 3 services.
`POLICY=start` selects the spec's starting policy for measurement instead of the planner.

Without Docker: `PORT=8080 DATA_DIR=/tmp/exp python3 app.py`.
Checks: `python3 tests/test_versions.py`, `python3 tests/smoke_stage3.py`.
