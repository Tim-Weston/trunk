#!/usr/bin/env python3
"""Build a small Trunk library from public-domain and Creative Commons sources only.

    python3 tools/seed_demo.py            # The Art of War: three parts, plus the EPUB
    python3 tools/seed_demo.py --all      # also Kafka's The Metamorphosis
    python3 tools/seed_demo.py --check    # only prove the URLs still answer
    python3 tools/seed_demo.py --force    # rebuild over an existing database

Everything lands in media/demo/ and is registered through tools/import_media.py, so the
demo behaves like a real library: shelves come from folders, the book sits beside its
audio as a companion, playback resumes, and cards appear once a transcript exists.

Everything below is public domain or openly licensed:
  * LibriVox recordings (public domain)        https://librivox.org
  * Project Gutenberg ebook #132 (public domain) https://www.gutenberg.org/ebooks/132
  * "Big Buck Bunny", Blender Foundation, CC BY 3.0
"""
import argparse
import hashlib
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "tools"))

import db                     # noqa: E402
import sources                # noqa: E402

MEDIA = os.path.join(HERE, "media", "demo")
UA = {"User-Agent": "trunk-seed/1.0 (+https://github.com/)"}

# Archive.org identifiers verified to answer; the file names are the project's own.
ART_OF_WAR = "https://archive.org/download/art_of_war_librivox/"
METAMORPHOSIS = "https://archive.org/download/metamorphosis_librivox/"

WORKS = [
    {
        "shelf": "The Art of War",
        "author": "Sun Tzu",
        "book": ("https://www.gutenberg.org/ebooks/132.epub.noimages", "The Art of War - Sun Tzu.epub"),
        "parts": [(ART_OF_WAR + "art_of_war_01-02_sun_tzu_64kb.mp3", "01 Parts 1-2.mp3"),
                  (ART_OF_WAR + "art_of_war_03-04_sun_tzu_64kb.mp3", "02 Parts 3-4.mp3"),
                  (ART_OF_WAR + "art_of_war_05-06_sun_tzu_64kb.mp3", "03 Parts 5-6.mp3")],
        "optional": False,
    },
    {
        "shelf": "The Metamorphosis",
        "author": "Franz Kafka",
        "book": ("https://www.gutenberg.org/ebooks/5200.epub.noimages", "The Metamorphosis - Franz Kafka.epub"),
        "parts": [(METAMORPHOSIS + "metamorphosis_1_kafka_64kb.mp3", "01 Part 1.mp3")],
        "optional": True,
    },
]

VIDEO = {
    "slug": "demo-big-buck-bunny",
    "name": "Big Buck Bunny — Blender Foundation (CC BY 3.0)",
    "ext_id": "aqz-KE-bpKQ",
    "title": "Big Buck Bunny",
    "url": "https://www.youtube.com/watch?v=aqz-KE-bpKQ",
    "author": "Blender Foundation",
    "duration_s": 596,
}


def wanted(all_works):
    return [w for w in WORKS if all_works or not w["optional"]]


def check(all_works):
    """Prove every URL answers before anything is written."""
    bad = 0
    urls = [u for w in wanted(all_works) for u in [w["book"][0]] + [p[0] for p in w["parts"]]]
    for u in urls:
        req = urllib.request.Request(u, method="HEAD", headers=UA)
        try:
            r = urllib.request.urlopen(req, timeout=30)
            print("%-4s %8s  %s" % (r.status, r.headers.get("Content-Length") or "?", u))
        except Exception as exc:                       # noqa: BLE001 — report, do not raise
            bad += 1
            print("FAIL %s  %s" % (exc, u))
    print("\n%d url(s), %d failed" % (len(urls), bad))
    return 1 if bad else 0


def fetch(url, dest):
    """Download once, retrying transient failures. A file already on disk is left alone,
    so re-runs after a failure cost nothing."""
    if os.path.exists(dest) and os.path.getsize(dest) > 1024:
        print("  have   %s" % os.path.basename(dest))
        return
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    tmp = dest + ".part"
    last = None
    for attempt in range(1, 5):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=180) as r, \
                    open(tmp, "wb") as fh:
                shutil.copyfileobj(r, fh, 1 << 20)
            os.replace(tmp, dest)
            print("  got    %-40s %6.1f MB" % (os.path.basename(dest), os.path.getsize(dest) / 1e6))
            return
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError) as e:
            # archive.org answers 503/504 when it is busy; these are the ones worth another go.
            last = e
            code = getattr(e, "code", None)
            if isinstance(e, urllib.error.HTTPError) and code and code < 500 and code != 429:
                raise
            wait = 5 * attempt
            print("  retry  %s in %ds (%s)" % (os.path.basename(dest), wait, e))
            if os.path.exists(tmp):
                os.remove(tmp)
            time.sleep(wait)
    raise SystemExit("could not download %s: %s" % (url, last))


def add_video(con):
    """One openly licensed web video, so the YouTube shelf is not empty."""
    row = con.execute("SELECT id FROM sources WHERE slug=?", (VIDEO["slug"],)).fetchone()
    if row:
        sid = row["id"]
    else:
        cur = con.execute(
            """INSERT INTO sources (slug,name,kind,url,lang,share,enabled,max_backlog,notes,created_at)
               VALUES (?,?,?,?,?,?,?,?,?,strftime('%s','now'))""",
            (VIDEO["slug"], VIDEO["name"], "youtube_channel", VIDEO["url"], "en", 1, 0, 0,
             "Demo row: a single CC BY 3.0 film, nothing is synced from it"))
        sid = cur.lastrowid
    sources.upsert_item(con, sid, VIDEO["ext_id"], VIDEO["title"], kind="video",
                        url=VIDEO["url"], author=VIDEO["author"],
                        duration_s=VIDEO["duration_s"], thumb=None)


DEMO_CARDS = [
    ("Hence to fight and conquer in all your battles is not supreme excellence; "
     "supreme excellence consists in breaking the enemy’s resistance without fighting.",
     "Skill is measured by the fights you never have",
     "A won battle costs men, money and time; a won position costs none of them.",
     "Before committing, ask what would make the fight unnecessary.", "principle", 9),
    ("All warfare is based on deception.",
     "What you show is read as information",
     "The opponent plans against what they can see, so the visible part is a lever, not a truth.",
     "Decide what your activity signals before someone else decides for you.", "tactic", 8),
    ("Hence the saying: If you know the enemy and know yourself, you need not fear the result "
     "of a hundred battles. If you know yourself but not the enemy, for every victory gained "
     "you will also suffer a defeat.",
     "Half the odds are yours, half are theirs",
     "Certainty comes from both sides of the comparison; one side alone only buys coin-flips.",
     "Write down what you know about them next to what you know about yourself.", "principle", 9),
    ("Attack him where he is unprepared, appear where you are not expected.",
     "Choose the place and the moment",
     "Effort spent where the defence is ready is effort discounted; surprise is free leverage.",
     "Look for the undefended gap before adding resources to the obvious one.", "tactic", 8),
]


def add_cards(con):
    """A handful of cards from the seeded book, so the feed is not empty on a fresh clone.

    The quotes are copied out of the text that was just imported, and each one is
    checked against that text before it is written — a demo card that misquotes its
    own book would teach the wrong lesson about this app.
    """
    row = con.execute("SELECT id, body FROM items WHERE kind='epub' ORDER BY id LIMIT 1").fetchone()
    if not row:
        return 0
    body = re.sub(r"\s+", " ", row["body"] or "")
    made = 0
    for quote, claim, why, how, kind, score in DEMO_CARDS:
        if quote not in body:
            print(" ! quote not found in %s, skipped: %s" % (row["id"], quote[:40]))
            continue
        cur = con.execute(
            """INSERT OR IGNORE INTO cards (item_id, profile_id, claim, why, how, quote, locator,
                                           kind, confidence, weight, extractor_version, created_at,
                                           status, quote_hash, score, score_reason, scored_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,strftime('%s','now'),?,?,?,?,strftime('%s','now'))""",
            (row["id"], db.DEFAULT_PROFILE, claim, why, how, quote, "book text",
             "article", 0.9, 1.0, "seed-demo",
             "accepted", hashlib.sha1(sources._norm(quote).encode()).hexdigest(),
             score, "seed: demo card"))
        made += cur.rowcount
    return made


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--all", action="store_true", help="include the optional second book")
    ap.add_argument("--check", action="store_true", help="only verify the source URLs")
    ap.add_argument("--force", action="store_true", help="seed over an existing database")
    a = ap.parse_args(argv)

    if a.check:
        return check(a.all)

    db.init(db.DB_PATH)        # schema, the first profile, and the word list

    if os.path.exists(db.DB_PATH) and not a.force:
        n = 0
        try:
            con = db.connect(db.DB_PATH)
            n = con.execute("SELECT COUNT(*) FROM items").fetchone()[0]
        except Exception:                             # noqa: BLE001 — an unreadable file is not a stop
            pass
        if n:
            print("data/trunk.db already holds %d item(s). Move it aside, or pass --force." % n)
            return 1

    print("Downloading public-domain media into media/demo/")
    for w in wanted(a.all):
        print(" %s — %s" % (w["shelf"], w["author"]))
        folder = os.path.join(MEDIA, w["shelf"])
        for url, name in w["parts"]:
            fetch(url, os.path.join(folder, name))
        fetch(w["book"][0], os.path.join(folder, w["book"][1]))

    print("\nRegistering files")
    import import_epub, import_media                  # noqa: PLC0415 — needs sys.path first
    import_media.main([MEDIA])
    for w in wanted(a.all):
        book = os.path.join(MEDIA, w["shelf"], w["book"][1])
        if os.path.exists(book):
            import_epub.main(["import_epub", book, "--in-place", "--title", w["shelf"],
                              "--author", w["author"]])

    con = db.connect(db.DB_PATH)
    add_video(con)
    cards = add_cards(con)
    con.commit()

    items = con.execute("SELECT kind, COUNT(*) n FROM items GROUP BY kind ORDER BY kind").fetchall()
    words = con.execute("SELECT COUNT(*) FROM words").fetchone()[0]
    print("\nLibrary: " + ", ".join("%d %s" % (r["n"], r["kind"]) for r in items))
    print("Words:   %d" % words)
    print("Cards:   %d demo cards quoted from the book" % cards)
    print("\nRun the app:  python3 app.py      (then open http://localhost:8790)")
    print("More cards come from transcripts:  python3 tools/transcribe.py --queue")
    return 0


if __name__ == "__main__":
    sys.exit(main())
