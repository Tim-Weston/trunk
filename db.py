"""Trunk — database layer.

One SQLite file holds everything: profiles, items, progress, words, cards,
reviews, favourites, nudges, rewards. Shared scheduler: idea cards and Thai
words both write to `reviews`, distinguished by subject_kind.

Run directly to create/seed:  python3 db.py --seed
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
import unicodedata

HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("TRUNK_DB", os.path.join(HERE, "data", "trunk.db"))
# The household profile the UI opens on. Everything is per-profile, so this is just a name.
DEFAULT_PROFILE = os.environ.get("TRUNK_PROFILE", "me")
WORDS_JSON = os.path.join(HERE, "data", "dictionary.json")
SCHEMA_VERSION = 8  # 8: the card feed (score, marks, seen, versions)

# Review ladder. grade: 0 again, 1 hard, 2 good, 3 easy.
BASE_INTERVAL = {0: 60, 1: 360, 2: 3 * 86400, 3: 9 * 86400}
GROWTH = {0: 0.0, 1: 1.0, 2: 2.5, 3: 3.5}
MAX_INTERVAL = 240 * 86400
LABELS = {0: "under a minute", 1: "6 min", 2: "3 days", 3: "9 days"}

# Knowledge is not vocabulary: nothing comes back within a day, because an idea you
# just read is not something you need re-shown in six minutes.
CARD_INTERVAL = {0: 86400, 1: 4 * 86400, 2: 10 * 86400, 3: 30 * 86400}
CARD_LABELS = {0: "tomorrow", 1: "in 4 days", 2: "in 10 days", 3: "in a month"}

# IPA -> roman. One fixed mapping, longest symbol first. Tone digits and
# combining marks are dropped before mapping: tone is carried in `tones`
# (TLTK's per-syllable names/numbers), never inferred from the letters.
IPA_ROMAN = (
    ("tɕʰ", "ch"), ("tɕ", "ch"), ("pʰ", "ph"), ("tʰ", "th"), ("kʰ", "kh"),
    ("aː", "aa"), ("iː", "ii"), ("uː", "uu"), ("eː", "ee"), ("ɛː", "ae"),
    ("ɔː", "oo"), ("ɤː", "oe"), ("ɯː", "ue"), ("ɯa", "uea"),
    ("ia", "ia"), ("ua", "ua"), ("am", "am"), ("aj", "ai"), ("aw", "ao"),
    ("ŋ", "ng"), ("ɲ", "ny"), ("j", "y"), ("ʔ", ""), ("ɤ", "oe"), ("ɯ", "ue"),
    ("ɛ", "ae"), ("ɔ", "o"), ("ə", "oe"), ("ɐ", "a"), ("ᴐ", "o"),
    ("p", "p"), ("b", "b"), ("t", "t"), ("d", "d"), ("k", "k"), ("m", "m"),
    ("n", "n"), ("f", "f"), ("s", "s"), ("h", "h"), ("l", "l"), ("r", "r"),
    ("w", "w"), ("c", "ch"), ("v", "w"), ("z", "s"), ("g", "k"),
    ("a", "a"), ("i", "i"), ("u", "u"), ("e", "e"), ("o", "o"),
)


def romanise(ipa: str | None) -> str:
    """Romanise TLTK IPA with a fixed mapping.

    One left-to-right greedy pass over the longest symbols: sequential global
    replaces corrupt each other (`ng` -> `nk` once `g`->`k` runs). Anything
    unmapped is dropped, so a bad IPA produces a short string, never mojibake.
    """
    if not ipa:
        return ""
    s = unicodedata.normalize("NFD", str(ipa))
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = "".join(ch for ch in s if not ch.isdigit()).replace(".", "").replace(" ", "")
    keys = sorted(IPA_ROMAN, key=lambda kv: -len(kv[0]))
    out, i = [], 0
    while i < len(s):
        for a, b in keys:
            if s.startswith(a, i):
                out.append(b)
                i += len(a)
                break
        else:
            i += 1                      # unmapped symbol: skip, never guess
    return "".join(out)


def connect(path: str | None = None) -> sqlite3.Connection:
    # Thirty seconds, not fifteen: a nightly Whisper run and the app can both hold the
    # write lock for a moment, and a card insert must wait for it rather than fail.
    con = sqlite3.connect(path or DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("PRAGMA busy_timeout=30000")
    return con


def retry_locked(fn, tries: int = 2, delay: float = 5.0):
    """Run a write that may hit 'database is locked'; one retry after five seconds.

    Nothing here holds a transaction across a slow step, so the wait is short. The
    retry exists so a long night run never loses a batch of cards to a passing lock.
    """
    for n in range(tries):
        try:
            return fn()
        except sqlite3.OperationalError as e:
            if "locked" not in str(e).lower() or n == tries - 1:
                raise
            time.sleep(delay)


DDL = """
CREATE TABLE IF NOT EXISTS profiles (
  id         TEXT PRIMARY KEY,
  name       TEXT NOT NULL,
  is_kid     INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL
);

-- Per-profile study prefs. The direction and the daily caps belong to the
-- person, not the device: one reader's 5 new words a day must not follow another's phone.
CREATE TABLE IF NOT EXISTS prefs (
  profile_id     TEXT PRIMARY KEY REFERENCES profiles(id),
  dir            TEXT    NOT NULL DEFAULT 'th2en',   -- th2en|en2th
  new_per_day    INTEGER NOT NULL DEFAULT 10,
  review_per_day INTEGER NOT NULL DEFAULT 60,
  show_roman     INTEGER NOT NULL DEFAULT 1,
  updated_at     INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS items (
  id         INTEGER PRIMARY KEY,
  kind       TEXT NOT NULL,                      -- audiobook|video|pdf|epub|article
  title      TEXT NOT NULL,
  author     TEXT,
  path       TEXT UNIQUE,                        -- NULL for web-only items
  bytes      INTEGER,
  sha256     TEXT,
  pages      INTEGER,
  duration_s INTEGER,
  added_at   INTEGER NOT NULL,
  source     TEXT NOT NULL DEFAULT 'scan',       -- scan|url|manual
  status     TEXT NOT NULL DEFAULT 'new',        -- new|queued|distilled|ready|failed
  meta       TEXT
);
CREATE INDEX IF NOT EXISTS items_sha ON items(sha256);
CREATE INDEX IF NOT EXISTS items_kind ON items(kind, added_at DESC);

CREATE TABLE IF NOT EXISTS item_progress (
  profile_id   TEXT    NOT NULL REFERENCES profiles(id),
  item_id      INTEGER NOT NULL REFERENCES items(id),
  position     REAL    NOT NULL DEFAULT 0,       -- seconds or page
  pct          REAL    NOT NULL DEFAULT 0,       -- 0..1
  status       TEXT    NOT NULL DEFAULT 'started',  -- started|finished|shelved
  started_at   INTEGER,
  last_touched INTEGER,
  finishes     INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (profile_id, item_id)
);

CREATE TABLE IF NOT EXISTS shares (
  item_id    INTEGER NOT NULL REFERENCES items(id),
  profile_id TEXT    NOT NULL REFERENCES profiles(id),
  shared_by  TEXT    NOT NULL,
  shared_at  INTEGER NOT NULL,
  PRIMARY KEY (item_id, profile_id)
);

CREATE TABLE IF NOT EXISTS words (
  id       INTEGER PRIMARY KEY,
  th       TEXT NOT NULL UNIQUE,
  en       TEXT NOT NULL,
  ipa      TEXT,
  roman    TEXT,                                 -- derived from ipa by romanise()
  cat      TEXT,
  tones    TEXT,                                 -- JSON [{n,name,th}]
  tone_n   INTEGER,
  wav      TEXT,
  enwav    TEXT,
  img      TEXT,
  verified INTEGER NOT NULL DEFAULT 1,           -- 0 = model-drafted, unstarred
  pos      TEXT,                                 -- noun|verb|adj|num|pron|class|adv
  level    INTEGER NOT NULL DEFAULT 1,           -- 1 = core, 2 = next, 3 = later
  freq_rank INTEGER                              -- rank in the Thai frequency list
);
CREATE INDEX IF NOT EXISTS words_cat ON words(cat);
-- words_level is created by migrate(), after the columns are guaranteed to exist

CREATE VIRTUAL TABLE IF NOT EXISTS words_fts
  USING fts5(th, en, ipa, content='words', content_rowid='id');

CREATE TRIGGER IF NOT EXISTS words_ai AFTER INSERT ON words BEGIN
  INSERT INTO words_fts(rowid, th, en, ipa) VALUES (new.id, new.th, new.en, coalesce(new.ipa,''));
END;
CREATE TRIGGER IF NOT EXISTS words_ad AFTER DELETE ON words BEGIN
  INSERT INTO words_fts(words_fts, rowid, th, en, ipa) VALUES('delete', old.id, old.th, old.en, coalesce(old.ipa,''));
END;
CREATE TRIGGER IF NOT EXISTS words_au AFTER UPDATE ON words BEGIN
  INSERT INTO words_fts(words_fts, rowid, th, en, ipa) VALUES('delete', old.id, old.th, old.en, coalesce(old.ipa,''));
  INSERT INTO words_fts(rowid, th, en, ipa) VALUES (new.id, new.th, new.en, coalesce(new.ipa,''));
END;

CREATE TABLE IF NOT EXISTS cards (
  id                INTEGER PRIMARY KEY,
  item_id           INTEGER REFERENCES items(id),
  profile_id        TEXT REFERENCES profiles(id),   -- NULL = household
  claim             TEXT NOT NULL,
  why               TEXT,
  how               TEXT,
  quote             TEXT,
  locator           TEXT,
  kind              TEXT,                           -- audiobook|video|article|book
  confidence        REAL,
  weight            REAL NOT NULL DEFAULT 1.0,
  extractor_version TEXT,
  created_at        INTEGER NOT NULL,
  retired_at        INTEGER
);
CREATE INDEX IF NOT EXISTS cards_item ON cards(item_id);
CREATE INDEX IF NOT EXISTS cards_claim ON cards(claim);

CREATE TABLE IF NOT EXISTS reviews (
  id           INTEGER PRIMARY KEY,
  profile_id   TEXT    NOT NULL REFERENCES profiles(id),
  subject_kind TEXT    NOT NULL CHECK (subject_kind IN ('word','card')),
  subject_id   INTEGER NOT NULL,
  dir          TEXT,                                -- th2en|en2th|listen (words)
  grade        INTEGER NOT NULL,                    -- 0..3
  reviewed_at  INTEGER NOT NULL,
  next_due     INTEGER NOT NULL,
  interval_s   INTEGER NOT NULL,
  seen_count   INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS reviews_due ON reviews(profile_id, next_due);
CREATE INDEX IF NOT EXISTS reviews_subject ON reviews(profile_id, subject_kind, subject_id, reviewed_at DESC);

CREATE TABLE IF NOT EXISTS favourites (
  profile_id TEXT    NOT NULL REFERENCES profiles(id),
  k          TEXT    NOT NULL,                      -- word:น้ำ | item:7 | phrase:ครับ
  kind       TEXT    NOT NULL,
  title      TEXT    NOT NULL,
  sub        TEXT,
  ref        TEXT,
  created_at INTEGER NOT NULL,
  PRIMARY KEY (profile_id, k)
);

CREATE TABLE IF NOT EXISTS nudges (
  id         INTEGER PRIMARY KEY,
  profile_id TEXT NOT NULL REFERENCES profiles(id),
  item_id    INTEGER REFERENCES items(id),
  kind       TEXT NOT NULL,                         -- resume|review|streak
  payload    TEXT,
  created_at INTEGER NOT NULL,
  sent_at    INTEGER,
  action     TEXT                                   -- resume|snooze|shelve
);

CREATE TABLE IF NOT EXISTS rewards (
  id         INTEGER PRIMARY KEY,
  profile_id TEXT NOT NULL REFERENCES profiles(id),
  kind       TEXT NOT NULL,                         -- finish|streak|recap
  points     INTEGER NOT NULL,
  label      TEXT,
  earned_at  INTEGER NOT NULL,
  cashed_at  INTEGER
);
"""


def migrate(con: sqlite3.Connection) -> None:
    """Bring an older file up to the current schema. Safe to run repeatedly."""
    have = {r["name"] for r in con.execute("PRAGMA table_info(words)")}
    for col, ddl in (("pos", "TEXT"),
                     ("level", "INTEGER NOT NULL DEFAULT 1"),
                     ("freq_rank", "INTEGER"),
                     ("dropped", "INTEGER NOT NULL DEFAULT 0")):
        if col not in have:
            con.execute(f"ALTER TABLE words ADD COLUMN {col} {ddl}")
    con.execute("CREATE INDEX IF NOT EXISTS words_level ON words(level, freq_rank)")
    # Romanisation is derived, never authored: fill anything the seed left blank.
    for r in con.execute("SELECT id, ipa FROM words WHERE roman IS NULL OR roman=''"):
        con.execute("UPDATE words SET roman=? WHERE id=?", (romanise(r["ipa"]), r["id"]))
    # Schema v4: polite-particle needs the speaker's sex; it is profile data, not a guess.
    pcols = {r["name"] for r in con.execute("PRAGMA table_info(profiles)")}
    if "sex" not in pcols:
        con.execute("ALTER TABLE profiles ADD COLUMN sex TEXT")
    if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='card_seen'").fetchone() \
            and "opened" not in [r[1] for r in con.execute("PRAGMA table_info(card_seen)")]:
        con.execute("ALTER TABLE card_seen ADD COLUMN opened INTEGER NOT NULL DEFAULT 0")
    # sex stays NULL until the profile says so: the polite particle is not a guess.
    # Schema v5: where you stopped. Per profile, because two people share a book.
    # A video reports position_ms, a book reports position_pct + locator; both
    # coexist so switching format never erases the other's place.
    con.execute("""CREATE TABLE IF NOT EXISTS progress (
        item_id      INTEGER NOT NULL,
        profile_id   TEXT    NOT NULL,
        position_ms  INTEGER,
        position_pct REAL,
        locator      TEXT,
        updated_at   INTEGER NOT NULL,
        PRIMARY KEY (item_id, profile_id)
    )""")
    # Schema v6: push subscriptions. One row per browser that agreed to nudges;
    # the endpoint is the identity, so re-subscribing updates rather than duplicates.
    con.execute("""CREATE TABLE IF NOT EXISTS push_subscriptions (
        endpoint   TEXT PRIMARY KEY,
        profile_id TEXT NOT NULL REFERENCES profiles(id),
        p256dh     TEXT NOT NULL,
        auth       TEXT NOT NULL,
        ua         TEXT,
        created_at INTEGER NOT NULL,
        fails      INTEGER NOT NULL DEFAULT 0,
        last_ok    INTEGER
    )""")
    # Schema v3: creator sources, transcripts, article bodies, card review status.
    try:
        import sources as _sources          # local import: keeps db.py standalone
        _sources.ensure(con)
        _sources.seed_sources(con)
    except Exception as e:                  # never block the dictionary on the source layer
        print(f"warn: sources layer not initialised: {e}", file=sys.stderr)
    # Schema v7: the bin. Binning hides an item from every live list and nothing else;
    # the row, its cards and its progress survive until the bin is emptied, and the file
    # the row points at is never touched. binned_at is when, NULL means live.
    if con.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='items'").fetchone()[0]:
        icols = {r["name"] for r in con.execute("PRAGMA table_info(items)")}
        if "binned_at" not in icols:
            con.execute("ALTER TABLE items ADD COLUMN binned_at INTEGER")
        con.execute("CREATE INDEX IF NOT EXISTS items_binned ON items(binned_at)")
    # Schema v8: one card feed. The AI scores and merges cards at the end of its run; a
    # person only saves, hides or regenerates, and every one of those is optional — nothing
    # waits on a decision. `status` stays as the historical record and is not consulted.
    ccols = {r["name"] for r in con.execute("PRAGMA table_info(cards)")}
    for col, ddl in (("score", "INTEGER"),           # 0..10 from the model, NULL until scored
                     ("score_reason", "TEXT"),       # where the points came from, one line
                     ("dup_of", "INTEGER"),          # set when this card adds nothing to another
                     ("scored_at", "INTEGER")):
        if col not in ccols:
            con.execute(f"ALTER TABLE cards ADD COLUMN {col} {ddl}")
    con.execute("CREATE INDEX IF NOT EXISTS cards_score ON cards(score)")
    con.execute("""CREATE TABLE IF NOT EXISTS card_marks (
        profile_id TEXT    NOT NULL,
        card_id    INTEGER NOT NULL REFERENCES cards(id),
        mark       TEXT    NOT NULL,                 -- save|hide|love
        at         INTEGER NOT NULL,
        PRIMARY KEY (profile_id, card_id, mark)
    )""")
    # What the feed actually put on screen, and for how long — the only honest signal a
    # person gives by looking. A card not seen in 30 days is allowed to come round again.
    con.execute("""CREATE TABLE IF NOT EXISTS card_seen (
        profile_id TEXT    NOT NULL,
        card_id    INTEGER NOT NULL REFERENCES cards(id),
        seen_at    INTEGER NOT NULL,
        dwell_ms   INTEGER NOT NULL DEFAULT 0,
        opened     INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (profile_id, card_id)
    )""")
    con.execute("""CREATE TABLE IF NOT EXISTS card_versions (
        id      INTEGER PRIMARY KEY,
        card_id INTEGER NOT NULL REFERENCES cards(id),
        claim   TEXT NOT NULL,
        why     TEXT,
        how     TEXT,
        quote   TEXT,
        at      INTEGER NOT NULL,
        why_gone TEXT
    )""")
    con.execute("CREATE TABLE IF NOT EXISTS settings (k TEXT PRIMARY KEY, v TEXT)")
    con.execute("INSERT OR IGNORE INTO settings(k, v) VALUES('card_min_score', '6')")
    con.commit()


def get_setting(con: sqlite3.Connection, k: str, default=None):
    try:
        row = con.execute("SELECT v FROM settings WHERE k=?", (k,)).fetchone()
    except sqlite3.OperationalError:
        return default
    return row[0] if row else default


def set_setting(con: sqlite3.Connection, k: str, v) -> None:
    con.execute("INSERT INTO settings(k, v) VALUES(?,?) "
                "ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))


def card_min_score(con: sqlite3.Connection) -> int:
    try:
        return max(0, min(10, int(get_setting(con, "card_min_score", 6))))
    except (TypeError, ValueError):
        return 6


def init(path: str | None = None) -> sqlite3.Connection:
    """Open (or create) the database, and make it usable: schema, one profile, the words."""
    con = connect(path)
    con.executescript(DDL)
    migrate(con)
    con.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
    seed_profiles(con)
    if not con.execute("SELECT 1 FROM words LIMIT 1").fetchone():
        seed_words(con)
    con.commit()
    return con


def seed_profiles(con: sqlite3.Connection) -> None:
    now = int(time.time())
    # One profile to start with; the page can add more. Nothing here assumes a household.
    rows = [
        (DEFAULT_PROFILE, os.environ.get("TRUNK_PROFILE_NAME", "Me"), 0),
    ]
    con.executemany(
        "INSERT OR IGNORE INTO profiles(id,name,is_kid,created_at) VALUES(?,?,?,?)",
        [(i, n, k, now) for i, n, k in rows],
    )
    con.commit()


def seed_words(con: sqlite3.Connection, path: str = WORDS_JSON) -> int:
    with open(path, encoding="utf-8") as fh:
        rows = json.load(fh)
    added = 0
    for r in rows:
        tones = r.get("tones") or []
        if isinstance(tones, str):          # data files may carry tones as JSON text
            try:
                tones = json.loads(tones)
            except ValueError:
                tones = []
        tone_n = tones[0]["n"] if tones else None
        cur = con.execute(
            """INSERT INTO words(id,th,en,ipa,roman,cat,tones,tone_n,wav,enwav,img,verified,
                                 pos,level,freq_rank)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,1,?,?,?)
               ON CONFLICT(th) DO UPDATE SET
                 en=excluded.en, ipa=excluded.ipa,
                 roman=coalesce(nullif(excluded.roman,''), words.roman),
                 cat=excluded.cat, tones=excluded.tones, tone_n=excluded.tone_n,
                 wav=excluded.wav, enwav=excluded.enwav, img=excluded.img,
                 pos=coalesce(excluded.pos, words.pos),
                 level=excluded.level, freq_rank=excluded.freq_rank""",
            (
                r.get("id"),
                r["th"],
                r["en"],
                r.get("ipa"),
                r.get("roman") or romanise(r.get("ipa")),
                r.get("cat"),
                json.dumps(tones, ensure_ascii=False),
                tone_n,
                r.get("wav"),
                r.get("enwav"),
                r.get("img"),
                r.get("pos"),
                int(r.get("level") or 1),
                r.get("freq_rank"),
            ),
        )
        added += cur.rowcount if cur.rowcount > 0 else 0
    con.commit()
    return added


def word_row(row: sqlite3.Row) -> dict:
    d = {k: row[k] for k in row.keys()}
    d["tones"] = json.loads(d.get("tones") or "[]")
    d.pop("verified", None)
    return d


def search_words(con: sqlite3.Connection, q: str = "", cat: str = "",
                 pending: bool = False) -> list[dict]:
    sql, args = "SELECT w.* FROM words w", []
    where = ["w.dropped=0"]
    if pending:
        where.append("w.verified=0")
    if q.strip():
        # prefix-match FTS; fall back to LIKE for substrings FTS won't find
        where.append("(w.id IN (SELECT rowid FROM words_fts WHERE words_fts MATCH ?) "
                     "OR w.th LIKE ? OR w.en LIKE ? OR coalesce(w.ipa,'') LIKE ? "
                     "OR coalesce(w.roman,'') LIKE ?)")
        term = " ".join(f'"{t}"*' for t in q.split())
        args += [term, f"%{q}%", f"%{q}%", f"%{q}%", f"%{q}%"]
    if cat and cat != "all":
        where.append("w.cat = ?")
        args.append(cat)
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY w.id"
    return [word_row(r) for r in con.execute(sql, args)]


def favourites(con: sqlite3.Connection, profile: str) -> list[dict]:
    rows = con.execute(
        "SELECT k,kind,title,sub,ref,created_at AS at FROM favourites "
        "WHERE profile_id=? ORDER BY created_at DESC, k",
        (profile,),
    )
    return [dict(r) for r in rows]


PREFS_DEFAULT = {"dir": "th2en", "new_per_day": 10, "review_per_day": 60, "show_roman": 1}


def get_prefs(con: sqlite3.Connection, profile: str) -> dict:
    row = con.execute("SELECT * FROM prefs WHERE profile_id=?", (profile,)).fetchone()
    if row:
        return {k: row[k] for k in ("dir", "new_per_day", "review_per_day", "show_roman")}
    set_prefs(con, profile, **PREFS_DEFAULT)
    return dict(PREFS_DEFAULT)


def set_prefs(con: sqlite3.Connection, profile: str, **kw) -> dict:
    cur = {**PREFS_DEFAULT}
    row = con.execute("SELECT * FROM prefs WHERE profile_id=?", (profile,)).fetchone()
    if row:
        cur = {k: row[k] for k in ("dir", "new_per_day", "review_per_day", "show_roman")}
    for k in ("dir", "new_per_day", "review_per_day", "show_roman"):
        if kw.get(k) is not None:
            cur[k] = kw[k]
    if cur["dir"] not in ("th2en", "en2th"):
        cur["dir"] = "th2en"
    cur["new_per_day"] = max(0, min(200, int(cur["new_per_day"])))
    cur["review_per_day"] = max(0, min(500, int(cur["review_per_day"])))
    cur["show_roman"] = 1 if int(cur["show_roman"]) else 0
    con.execute(
        "INSERT INTO prefs(profile_id,dir,new_per_day,review_per_day,show_roman,updated_at) "
        "VALUES(?,?,?,?,?,?) ON CONFLICT(profile_id) DO UPDATE SET "
        "dir=excluded.dir, new_per_day=excluded.new_per_day, "
        "review_per_day=excluded.review_per_day, show_roman=excluded.show_roman, "
        "updated_at=excluded.updated_at",
        (profile, cur["dir"], cur["new_per_day"], cur["review_per_day"],
         cur["show_roman"], int(time.time())),
    )
    con.commit()
    return cur


def day_start(ts: int | None = None) -> int:
    """Midnight in the machine's local timezone, not UTC — 'today' means today."""
    t = time.localtime(ts if ts is not None else time.time())
    return int(time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1)))


def word_state(con: sqlite3.Connection, profile: str) -> dict[int, dict]:
    """The latest review for every word this profile has touched."""
    rows = con.execute(
        "SELECT r.subject_id AS id, r.next_due, r.interval_s, r.seen_count, r.reviewed_at "
        "FROM reviews r JOIN (SELECT subject_id, MAX(id) AS mid FROM reviews "
        "  WHERE profile_id=? AND subject_kind='word' GROUP BY subject_id) l ON l.mid=r.id",
        (profile,),
    )
    return {r["id"]: dict(r) for r in rows}


def srs_stats(con: sqlite3.Connection, profile: str) -> dict:
    now = int(time.time())
    d0 = day_start(now)
    total = con.execute("SELECT COUNT(*) FROM words WHERE dropped=0").fetchone()[0]
    verified = con.execute("SELECT COUNT(*) FROM words WHERE verified=1 AND dropped=0").fetchone()[0]
    state = word_state(con, profile)
    due = sum(1 for s in state.values() if s["next_due"] <= now)
    upcoming = [s["next_due"] for s in state.values() if s["next_due"] > now]
    reviews_today = con.execute(
        "SELECT COUNT(*) FROM reviews WHERE profile_id=? AND subject_kind='word' AND reviewed_at>=?",
        (profile, d0),
    ).fetchone()[0]
    new_today = con.execute(
        "SELECT COUNT(*) FROM (SELECT subject_id, MIN(reviewed_at) AS first FROM reviews "
        "WHERE profile_id=? AND subject_kind='word' GROUP BY subject_id HAVING first>=?)",
        (profile, d0),
    ).fetchone()[0]
    graded = con.execute(
        "SELECT COUNT(*) AS n, SUM(grade>=2) AS good FROM reviews "
        "WHERE profile_id=? AND subject_kind='word' AND reviewed_at>=?",
        (profile, now - 7 * 86400),
    ).fetchone()
    days = {r[0] for r in con.execute(
        "SELECT DISTINCT date(reviewed_at,'unixepoch','localtime') FROM reviews "
        "WHERE profile_id=? AND subject_kind='word'", (profile,))}
    streak, cur = 0, d0
    if time.strftime("%Y-%m-%d", time.localtime(cur)) not in days:
        cur -= 86400                      # a streak survives until you miss a whole day
    while time.strftime("%Y-%m-%d", time.localtime(cur)) in days:
        streak += 1
        cur -= 86400
    return {
        "words": total,
        "verified": verified,
        "pending": total - verified,
        "seen": len(state),
        "due": due,
        "new_available": max(0, verified - len(state)),
        "reviews_today": reviews_today,
        "new_today": new_today,
        "next_due": min(upcoming) if upcoming else None,
        "streak": streak,
        "accuracy_7d": round((graded["good"] or 0) / graded["n"], 2) if graded["n"] else None,
    }


def build_queue(con: sqlite3.Connection, profile: str, new: int | None = None,
                review: int | None = None) -> dict:
    """Due reviews first (oldest due date first), then unseen words by level.

    Daily caps are per profile and leave room for what was already studied
    today, so a second visit at lunchtime does not restart the allowance.
    """
    now = int(time.time())
    prefs = get_prefs(con, profile)
    stats = srs_stats(con, profile)
    state = word_state(con, profile)

    review_cap = review if review is not None else max(0, prefs["review_per_day"] - stats["reviews_today"])
    new_cap = new if new is not None else max(0, prefs["new_per_day"] - stats["new_today"])

    due_ids = [i for i, s in sorted(state.items(), key=lambda kv: kv[1]["next_due"])
               if s["next_due"] <= now][:review_cap]
    new_ids = [r[0] for r in con.execute(
        "SELECT id FROM words WHERE verified=1 AND dropped=0 AND id NOT IN "
        "(SELECT subject_id FROM reviews WHERE profile_id=? AND subject_kind='word') "
        "ORDER BY level, CASE WHEN freq_rank IS NULL THEN 1 ELSE 0 END, freq_rank, id LIMIT ?",
        (profile, new_cap),
    )]

    ids = due_ids + new_ids
    if ids:
        placeholders = ",".join("?" * len(ids))
        rows = {r["id"]: word_row(r) for r in con.execute(
            f"SELECT * FROM words WHERE id IN ({placeholders})", ids)}
        queue = [rows[i] for i in ids if i in rows]
    else:
        queue = []
    for w in queue:
        w["state"] = "due" if w["id"] in set(due_ids) else "new"
    return {"queue": queue, "due": len(due_ids), "new": len(new_ids),
            "counts": stats, "prefs": prefs}



def card_queue(con: sqlite3.Connection, profile: str = DEFAULT_PROFILE, limit: int = 12) -> dict:
    """Kept cards to read now: due ones first, then ones never read.

    A card becomes readable when a human keeps it; this is the same ladder as the
    Thai words, one scheduler for both kinds.
    """
    now = int(time.time())
    latest = ("LEFT JOIN (SELECT subject_id, next_due, interval_s, MAX(reviewed_at) AS t "
              "FROM reviews WHERE profile_id=? AND subject_kind='card' "
              "GROUP BY subject_id) r ON r.subject_id = c.id")
    cols = ("c.id, c.claim, c.why, c.how, c.quote, c.locator, c.item_id, "
            "i.title AS item_title, i.source AS item_source, i.kind AS item_kind, "
            "r.next_due, r.interval_s")
    due = con.execute(
        f"SELECT {cols} FROM cards c JOIN items i ON i.id=c.item_id {latest} "
        "WHERE c.status='active' AND i.binned_at IS NULL "
        "AND r.next_due IS NOT NULL AND r.next_due <= ? "
        "ORDER BY r.next_due LIMIT ?", (profile, now, limit)).fetchall()
    fresh = con.execute(
        f"SELECT {cols} FROM cards c JOIN items i ON i.id=c.item_id {latest} "
        "WHERE c.status='active' AND i.binned_at IS NULL AND r.subject_id IS NULL "
        "ORDER BY c.weight DESC, c.id DESC LIMIT ?",
        (profile, max(0, limit - len(due)))).fetchall()
    queue = []
    for row, state in [(r, "due") for r in due] + [(r, "new") for r in fresh]:
        d = dict(row)
        d["state"] = state
        queue.append(d)
    kept = con.execute(
        "SELECT COUNT(*) FROM cards c JOIN items i ON i.id=c.item_id "
        "WHERE c.status='active' AND i.binned_at IS NULL AND c.retired_at IS NULL").fetchone()[0]
    return {"queue": queue, "due": len(due), "new": len(fresh), "kept": kept,
            "scheduled": kept - len(fresh)}


def srs_next(prev_interval: int | None, grade: int, kind: str = "word") -> int:
    """Seconds until the next review, from the ladder for this kind."""
    base = (CARD_INTERVAL if kind == "card" else BASE_INTERVAL)[grade]
    if not prev_interval or grade == 0:
        return base
    grown = int(prev_interval * GROWTH[grade])
    return min(MAX_INTERVAL, max(base, grown))


def record_review(con: sqlite3.Connection, profile: str, kind: str, subject_id: int,
                  grade: int, direction: str | None) -> dict:
    now = int(time.time())
    prev = con.execute(
        "SELECT interval_s, seen_count FROM reviews WHERE profile_id=? AND subject_kind=? "
        "AND subject_id=? ORDER BY reviewed_at DESC, id DESC LIMIT 1",
        (profile, kind, subject_id),
    ).fetchone()
    interval = srs_next(prev["interval_s"] if prev else None, grade, kind)
    seen = (prev["seen_count"] + 1) if prev else 1
    con.execute(
        "INSERT INTO reviews(profile_id,subject_kind,subject_id,dir,grade,reviewed_at,next_due,interval_s,seen_count) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (profile, kind, subject_id, direction, grade, now, now + interval, interval, seen),
    )
    con.commit()
    due = con.execute(
        "SELECT COUNT(*) FROM (SELECT subject_id, MAX(reviewed_at) AS t, next_due FROM reviews "
        "WHERE profile_id=? AND subject_kind=? GROUP BY subject_id) WHERE next_due <= ?",
        (profile, kind, now),
    ).fetchone()[0]
    return {
        "interval_s": interval,
        "next_due": now + interval,
        "seen_count": seen,
        "due_now": due,
        "label": (CARD_LABELS if kind == "card" else LABELS)[grade],
    }


def main(argv: list[str]) -> int:
    if "--seed" in argv:
        con = init()
        seed_profiles(con)
        n = seed_words(con)
        total = con.execute("SELECT COUNT(*) FROM words").fetchone()[0]
        print(f"{DB_PATH}: {n} rows touched, {total} words total")
        return 0
    init()
    print(f"created {DB_PATH} (schema v{SCHEMA_VERSION})")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
