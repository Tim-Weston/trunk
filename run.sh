#!/bin/bash
# Trunk — start the app. Everything (code, DB, media) lives in this folder;
# the DB defaults to data/trunk.db (override with TRUNK_DB).
set -e
cd "$(dirname "$0")"
exec python3 app.py --port "${PORT:-8790}" --host "${HOST:-0.0.0.0}"
