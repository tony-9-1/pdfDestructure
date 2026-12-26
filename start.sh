#!/bin/sh
set -eu
umask 077
install -d -o pdf -g pdf -m 700 /data/uploads /data/state
exec gosu pdf:pdf python -m uvicorn web:app --host 0.0.0.0 --port "${PORT:-10000}" --workers 1 --no-access-log
