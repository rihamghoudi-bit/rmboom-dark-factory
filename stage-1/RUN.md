# Exposure stage 1

Pure Python 3.12 standard library; no dependencies.

    docker build -t exposure-s1 .
    docker run --rm -e PORT=8080 -p 8080:8080 -v exposure-data:/data exposure-s1

State is a write-ahead journal (fsync before every response) in `$DATA_DIR`
(default `/data`), replayed at startup, so it survives `kill -9`.
`POLICY=start` selects the plain starting policy (spec §14) for measurement
instead of the weighted planner.

Without Docker: `PORT=8080 DATA_DIR=/tmp/exp python3 app.py`.
