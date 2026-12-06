#!/bin/bash
# Retry Trunk caption fetches that YouTube rate-limited earlier.
# Prints one summary line; silence means the queue is already empty.
cd "$(dirname "$0")/.." || exit 1

QUEUED=$(python3 -c "
import sqlite3
c = sqlite3.connect('data/trunk.db')
print(c.execute(\"select count(*) from items where kind='video' and transcript_state in ('none','failed')\").fetchone()[0])")

if [ "$QUEUED" -eq 0 ]; then
  exit 0                      # nothing to do, send nothing
fi

echo "Trunk captions: $QUEUED video(s) queued, retrying"
timeout 540 python3 tools/sync_sources.py --transcripts --limit 8 2>&1 | grep -E "THROTTLED|FAILED|auto |manual |-> transcripts" | tail -12

python3 -c "
import sqlite3
c = sqlite3.connect('data/trunk.db')
g = lambda q: c.execute(q).fetchone()[0]
print('now: fetched %d, queued %d, failed %d, %d caption lines' % (
    g(\"select count(*) from items where kind='video' and transcript_state='fetched'\"),
    g(\"select count(*) from items where kind='video' and transcript_state='none'\"),
    g(\"select count(*) from items where kind='video' and transcript_state='failed'\"),
    g('select count(*) from transcripts')))"
