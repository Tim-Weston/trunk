#!/usr/bin/env python3
"""Import an EPUB into Trunk: register the item, store the file path and the text.

  python3 tools/import_epub.py media/books/foo.epub
  python3 tools/import_epub.py ~/Downloads/bar.epub --title "Bar" --author "Someone"

The EPUB is left exactly where it is inside the Trunk folder (never moved or
rewritten; Scan-Never-Move). Its spine-ordered text goes into items.body so the
verbatim gate can check quotes, and items.path points at the file so the reader
can open it later.
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
import sys
import time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "tools"))

import epub_text  # noqa: E402
import db  # noqa: E402
import sources  # noqa: E402

DB = db.DB_PATH
BOOKS = os.path.join(HERE, "media", "books")


def local_source(con: sqlite3.Connection) -> int:
    sources.ensure_source_kinds(con)
    row = con.execute("SELECT id FROM sources WHERE slug='local-books'").fetchone()
    if row:
        return row["id"] if not isinstance(row, tuple) else row[0]
    cur = con.execute(
        """INSERT INTO sources (slug,name,kind,url,lang,share,enabled,max_backlog,notes,created_at)
           VALUES ('local-books','Local library — books','book','file://media/books','en',0,1,0,
                   'EPUBs copied into media/books',?)""", (int(time.time()),))
    con.commit()
    return int(cur.lastrowid)


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        return print(__doc__) or 2
    src = os.path.abspath(os.path.expanduser(argv[1]))
    if not os.path.isfile(src):
        print(f"no such file: {src}")
        return 1
    title = author = None
    in_place = "--in-place" in argv
    if "--title" in argv:
        title = argv[argv.index("--title") + 1]
    if "--author" in argv:
        author = argv[argv.index("--author") + 1]

    book = epub_text.read(src)
    if not book["chapters"]:
        print("no readable chapters — not an EPUB we can use")
        return 1

    dest = src
    if not in_place and os.path.realpath(os.path.dirname(src)) != os.path.realpath(BOOKS):
        os.makedirs(BOOKS, exist_ok=True)
        dest = os.path.join(BOOKS, os.path.basename(src))
        if not os.path.exists(dest):
            import shutil
            shutil.copy2(src, dest)
    rel = os.path.relpath(dest, HERE)

    blob = open(dest, "rb").read()
    body = epub_text.body_of(book)
    con = db.connect(DB)          # 30-second lock wait, same as the app
    sid = local_source(con)
    item_id, created = sources.upsert_item(
        con, sid, ext_id=hashlib.sha256(blob).hexdigest()[:16],
        title=title or book["title"], kind="epub",
        author=author or book["author"],
        path=rel, bytes=len(blob), words=book["words"], body=body,
        transcript_state="fetched", distill_state="idle")
    if created:
        con.execute("UPDATE items SET sha256=? WHERE id=?",
                    (hashlib.sha256(blob).hexdigest(), item_id))
    con.commit()
    row = con.execute("SELECT id,title,words,distill_state FROM items WHERE id=?", (item_id,)).fetchone()
    print(f"{'added' if created else 'refreshed'} item {row['id']}: {row['title']}")
    print(f"  {len(book['chapters'])} chapters, {row['words']:,} words, {len(blob) / 1e6:.1f} MB")
    print(f"  path: {rel}")
    print(f"  distill: {row['distill_state']}  (run: python3 tools/distill.py --item {item_id} --backend local)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
