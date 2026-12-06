#!/usr/bin/env python3
"""Strip non-speech caption markup from transcripts and the cards built from them.

YouTube captions carry sound annotations (`[music]`, `[applause]`) and speaker-change
arrows (`>>`) inline. They are not speech, so a "verbatim" quote that contains them
reads like a machine dump on a card. This removes only that markup — never words —
from `transcripts.text` and from `cards.quote`, then recomputes `quote_hash` so the
UNIQUE index stays consistent with the cleaned text.

Quotes that become identical after cleaning are true duplicates of one sentence that
appeared in two videos; the later card is removed (the same rule the extractor applies).

    python3 tools/clean_caption_markers.py --dry-run
    python3 tools/clean_caption_markers.py --apply
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import shutil
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import db        # noqa: E402
import sources   # noqa: E402

# brackets that mark sound, not speech. `[ __ ]` is the captioner's censoring of a
# swear word: that IS speech (just redacted), so it is deliberately left alone.
MARKUP = re.compile(r">>|\[(?:music|applause|laughter|silence|sound|noise|inaudible|"
                    r"chuckles|sighs|cheering|crosstalk)\]", re.I)


def clean(text: str) -> str:
    return re.sub(r"\s{2,}", " ", MARKUP.sub(" ", text or "")).strip()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    if not (a.apply or a.dry_run):
        ap.error("pick --dry-run or --apply")

    con = db.connect()
    db.migrate(con)

    t_rows = [(r[0], r[1]) for r in con.execute("SELECT id, text FROM transcripts")]
    t_hits = [{"i": rid, "t": clean(txt)} for rid, txt in t_rows if clean(txt) != txt]

    c_rows = [(r[0], r[1]) for r in con.execute(
        "SELECT id, quote FROM cards WHERE quote_hash IS NOT NULL")]
    c_hits = [(cid, clean(q)) for cid, q in c_rows if clean(q) != q]

    print(f"transcript lines to clean: {len(t_hits):,} of {len(t_rows):,}")
    print(f"card quotes to clean:      {len(c_hits):,} of {len(c_rows):,}")
    for cid, q in c_hits[:3]:
        old = dict(c_rows)[cid]
        print(f"  before: {old[:95]}")
        print(f"  after : {q[:95]}")

    if a.dry_run:
        print("\ndry run only; re-run with --apply")
        return 0

    bak = "data/trunk.db.bak-markup"
    if not os.path.exists(bak):
        shutil.copy2("data/trunk.db", bak)
        print(f"backup: {bak}")

    with con:
        # named params: a positional mismatch here silently updates nothing
        con.executemany("UPDATE transcripts SET text=:t WHERE id=:i", t_hits)
        dropped = 0
        for cid, q in c_hits:
            h = hashlib.sha1(sources._norm(q).encode()).hexdigest()
            try:
                con.execute("UPDATE cards SET quote=?, quote_hash=? WHERE id=?", (q, h, cid))
            except sqlite3.IntegrityError:
                con.execute("DELETE FROM cards WHERE id=?", (cid,))
                dropped += 1
    print(f"cleaned {len(t_hits):,} transcript lines, {len(c_hits):,} quotes; "
          f"{dropped} duplicate card(s) removed")

    left_t = con.execute("SELECT COUNT(*) FROM transcripts WHERE text LIKE '%>>%' "
                         "OR text LIKE '%[music]%'").fetchone()[0]
    left_c = con.execute("SELECT COUNT(*) FROM cards WHERE quote LIKE '%>>%' "
                         "OR quote LIKE '%[music]%'").fetchone()[0]
    print(f"remaining: {left_t} transcript lines, {left_c} quotes · "
          f"cards now {con.execute('SELECT COUNT(*) FROM cards').fetchone()[0]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
