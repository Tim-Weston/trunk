"""Trunk — sources layer: creators, their items, transcripts, article bodies.

Design notes:
  * A YouTube video, an article and a PDF are all rows in `items`; what differs is
    `kind` and the locator a card carries (t= seconds vs #para-N).
  * `sources` is data, seeded from tools/sources.json. Adding a creator is one line.
  * Text is always the published text. Nothing here invents prose; `quote_span()`
    is the gate that later proves a card's quote really was said.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import sqlite3
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SOURCES_JSON = os.path.join(HERE, "tools", "sources.json")

DDL = """
CREATE TABLE IF NOT EXISTS sources (
  id          INTEGER PRIMARY KEY,
  slug        TEXT NOT NULL UNIQUE,
  name        TEXT NOT NULL,
  kind        TEXT NOT NULL CHECK (kind IN ('youtube_channel','youtube_playlist','feed','site','pdf','book','media')),
  url         TEXT NOT NULL,
  lang        TEXT NOT NULL DEFAULT 'en',
  share       INTEGER NOT NULL DEFAULT 0,      -- 0 = never visible to kids
  enabled     INTEGER NOT NULL DEFAULT 1,
  max_backlog INTEGER NOT NULL DEFAULT 30,
  last_synced INTEGER,
  notes       TEXT,
  created_at  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS transcripts (
  id       INTEGER PRIMARY KEY,
  item_id  INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
  start_ms INTEGER NOT NULL,
  text     TEXT    NOT NULL,
  lang     TEXT    NOT NULL DEFAULT 'en',
  kind     TEXT    NOT NULL DEFAULT 'auto'     -- manual | auto
);
CREATE UNIQUE INDEX IF NOT EXISTS transcripts_item_start ON transcripts(item_id, start_ms);
CREATE INDEX IF NOT EXISTS transcripts_item ON transcripts(item_id, start_ms);

CREATE VIRTUAL TABLE IF NOT EXISTS transcripts_fts
  USING fts5(text, content='transcripts', content_rowid='id');
CREATE TRIGGER IF NOT EXISTS tr_ai AFTER INSERT ON transcripts BEGIN
  INSERT INTO transcripts_fts(rowid, text) VALUES (new.id, new.text);
END;
CREATE TRIGGER IF NOT EXISTS tr_ad AFTER DELETE ON transcripts BEGIN
  INSERT INTO transcripts_fts(transcripts_fts, rowid, text) VALUES('delete', old.id, old.text);
END;
CREATE TRIGGER IF NOT EXISTS tr_au AFTER UPDATE ON transcripts BEGIN
  INSERT INTO transcripts_fts(transcripts_fts, rowid, text) VALUES('delete', old.id, old.text);
  INSERT INTO transcripts_fts(rowid, text) VALUES (new.id, new.text);
END;

CREATE VIRTUAL TABLE IF NOT EXISTS articles_fts
  USING fts5(title, body, content='items', content_rowid='id');
CREATE TRIGGER IF NOT EXISTS it_ai AFTER INSERT ON items WHEN new.kind IN ('article','pdf') BEGIN
  INSERT INTO articles_fts(rowid, title, body) VALUES (new.id, new.title, coalesce(new.body,''));
END;
CREATE TRIGGER IF NOT EXISTS it_ad AFTER DELETE ON items BEGIN
  INSERT INTO articles_fts(articles_fts, rowid, title, body) VALUES('delete', old.id, old.title, coalesce(old.body,''));
END;
CREATE TRIGGER IF NOT EXISTS it_au AFTER UPDATE OF title, body ON items BEGIN
  INSERT INTO articles_fts(articles_fts, rowid, title, body) VALUES('delete', old.id, old.title, coalesce(old.body,''));
  INSERT INTO articles_fts(rowid, title, body) VALUES (new.id, new.title, coalesce(new.body,''));
END;
"""

ITEM_COLS = (
    ("source_id", "INTEGER REFERENCES sources(id)"),
    ("ext_id", "TEXT"),                 # yt id, or canonical url
    ("url", "TEXT"),
    ("published", "INTEGER"),
    ("words", "INTEGER"),
    ("body", "TEXT"),                   # article/pdf text; NULL for video
    ("thumb", "TEXT"),
    ("caption_kind", "TEXT"),           # manual|auto|none
    ("transcript_state", "TEXT NOT NULL DEFAULT 'none'"),   # none|fetched|failed
    ("distill_state", "TEXT NOT NULL DEFAULT 'idle'"),      # idle|queued|running|done|failed
    ("cards_made", "INTEGER NOT NULL DEFAULT 0"),
)

CARD_COLS = (
    ("status", "TEXT NOT NULL DEFAULT 'accepted'"),  # proposed|accepted|rejected
    ("quote_hash", "TEXT"),
    ("t_start_ms", "INTEGER"),
    ("reason", "TEXT"),                              # why a card was rejected
)


def ensure(con: sqlite3.Connection) -> None:
    """Create/extend the source-side schema. Idempotent; safe on every start."""
    con.executescript(DDL)
    have = {r["name"] for r in con.execute("PRAGMA table_info(items)")}
    for col, ddl in ITEM_COLS:
        if col not in have:
            con.execute(f"ALTER TABLE items ADD COLUMN {col} {ddl}")
    have = {r["name"] for r in con.execute("PRAGMA table_info(cards)")}
    for col, ddl in CARD_COLS:
        if col not in have:
            con.execute(f"ALTER TABLE cards ADD COLUMN {col} {ddl}")
    con.execute("CREATE INDEX IF NOT EXISTS items_source ON items(source_id, published DESC)")
    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS items_ext ON items(source_id, ext_id) "
                "WHERE ext_id IS NOT NULL")
    con.execute("CREATE INDEX IF NOT EXISTS cards_status ON cards(status)")
    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS cards_quote ON cards(quote_hash) "
                "WHERE quote_hash IS NOT NULL")
    con.execute("PRAGMA user_version=3")
    con.commit()


# ---------------------------------------------------------------- sources

def ensure_source_kinds(con: sqlite3.Connection) -> bool:
    """Make sure every kind we register fits the sources.kind CHECK.

    SQLite cannot alter a CHECK, so the table is rebuilt with ids preserved.
    Returns True when a rebuild happened.
    """
    need = {"youtube_channel", "youtube_playlist", "feed", "site", "pdf", "book", "media"}
    row = con.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='sources'").fetchone()
    if not row:
        return False
    have = {k for k in need if f"'{k}'" in (row[0] or "")}
    if have == need:
        return False
    cols = "id,slug,name,kind,url,lang,share,enabled,max_backlog,last_synced,notes,created_at"
    con.execute("PRAGMA foreign_keys=OFF")
    con.execute("BEGIN")
    con.execute(f"CREATE TABLE sources_new ({DDL.split('CREATE TABLE IF NOT EXISTS sources (', 1)[1].split(');', 1)[0]});")
    con.execute(f"INSERT INTO sources_new ({cols}) SELECT {cols} FROM sources")
    con.execute("DROP TABLE sources")
    con.execute("ALTER TABLE sources_new RENAME TO sources")
    con.execute("COMMIT")
    con.execute("PRAGMA foreign_keys=ON")
    return True


def seed_sources(con: sqlite3.Connection, path: str = SOURCES_JSON) -> int:
    """Upsert tools/sources.json. Never deletes: disabling is the way to retire."""
    if not os.path.exists(path):
        return 0
    data = json.load(open(path, encoding="utf-8"))
    n = 0
    for s in data.get("sources", []):
        con.execute(
            """INSERT INTO sources (slug,name,kind,url,lang,share,enabled,max_backlog,notes,created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(slug) DO UPDATE SET
                 name=excluded.name, kind=excluded.kind, url=excluded.url,
                 lang=excluded.lang, enabled=excluded.enabled,
                 max_backlog=excluded.max_backlog, notes=excluded.notes""",
            (s["slug"], s["name"], s["kind"], s["url"], s.get("lang", "en"),
             int(s.get("share", 0)), int(s.get("enabled", 1)),
             int(s.get("max_backlog", 30)), s.get("notes"), int(time.time())))
        n += 1
    con.commit()
    return n


def source_rows(con: sqlite3.Connection, enabled_only: bool = True) -> list[sqlite3.Row]:
    q = "SELECT * FROM sources" + (" WHERE enabled=1" if enabled_only else "") + " ORDER BY name"
    return list(con.execute(q))


def mark_synced(con: sqlite3.Connection, source_id: int) -> None:
    con.execute("UPDATE sources SET last_synced=? WHERE id=?", (int(time.time()), source_id))
    con.commit()


# ---------------------------------------------------------------- items

def upsert_item(con: sqlite3.Connection, source_id: int, ext_id: str, title: str,
                kind: str = "video", **kw) -> tuple[int, bool]:
    """Insert or refresh one item. Returns (item_id, created)."""
    row = con.execute("SELECT id FROM items WHERE source_id=? AND ext_id=?",
                      (source_id, ext_id)).fetchone()
    now = int(time.time())
    if row:
        sets, vals = [], []
        for k, v in kw.items():
            if k in {"url", "published", "words", "body", "thumb", "duration_s",
                     "caption_kind", "transcript_state", "distill_state", "cards_made",
                     "author", "pages", "path", "bytes"}:
                sets.append(f"{k}=?")
                vals.append(v)
        if title:
            sets.append("title=?")
            vals.append(title)
        if sets:
            con.execute(f"UPDATE items SET {', '.join(sets)} WHERE id=?", (*vals, row["id"]))
        return row["id"], False
    cur = con.execute(
        """INSERT INTO items (kind,title,author,path,bytes,pages,duration_s,added_at,source,
                              status,meta,source_id,ext_id,url,published,words,body,thumb,
                              caption_kind,transcript_state,distill_state,cards_made)
           VALUES (?,?,?,?,?,?,?,?,'url','new',NULL,?,?,?,?,?,?,?,?,?,?,0)""",
        (kind, title, kw.get("author"), kw.get("path"), kw.get("bytes"),
         kw.get("pages"), kw.get("duration_s"), now,
         source_id, ext_id, kw.get("url"), kw.get("published"), kw.get("words"),
         kw.get("body"), kw.get("thumb"), kw.get("caption_kind"),
         kw.get("transcript_state", "none"), kw.get("distill_state", "idle")))
    return int(cur.lastrowid or 0), True


def item_row(con: sqlite3.Connection, item_id: int) -> sqlite3.Row | None:
    return con.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()


# ---------------------------------------------------------------- transcripts

def collapse_rolling(lines: list[tuple[int, str]]) -> list[tuple[int, str]]:
    """YouTube auto-captions repeat the previous line as they scroll; drop repeats."""
    out: list[tuple[int, str]] = []
    seen_tail = ""
    for t, txt in lines:
        t2 = re.sub(r"\s+", " ", txt).strip()
        if not t2 or t2 == seen_tail or re.fullmatch(r"\[[^\]]{1,20}\]", t2):
            continue
        if seen_tail and t2.startswith(seen_tail) and len(t2) - len(seen_tail) < 40:
            out[-1] = (out[-1][0], t2)          # growing line, keep the longer version
            seen_tail = t2
            continue
        out.append((t, t2))
        seen_tail = t2
    return out


def add_lines(con: sqlite3.Connection, item_id: int, lines: list[tuple[int, str]],
              lang: str = "en", kind: str = "auto") -> int:
    lines = collapse_rolling(lines)
    cur = 0
    for t, txt in lines:
        cur += con.execute(
            "INSERT OR IGNORE INTO transcripts (item_id,start_ms,text,lang,kind) VALUES (?,?,?,?,?)",
            (item_id, int(t), txt, lang, kind)).rowcount
    con.execute("UPDATE items SET transcript_state='fetched' WHERE id=?", (item_id,))
    con.commit()
    return cur


def transcript_text(con: sqlite3.Connection, item_id: int) -> str:
    return " ".join(r["text"] for r in con.execute(
        "SELECT text FROM transcripts WHERE item_id=? ORDER BY start_ms", (item_id,)))


def _norm(s: str) -> str:
    s = s.replace("\u2019", "'").replace("\u2018", "'").replace("\u201c", '"').replace("\u201d", '"')
    s = re.sub(r"[^a-z0-9' ]+", " ", s.lower())
    return re.sub(r"\s+", " ", s).strip()


def quote_span(con: sqlite3.Connection, item_id: int, quote: str,
               min_ratio: float = 0.92, max_lines: int = 12) -> dict | None:
    """Prove a quote exists in the transcript. Returns the best span or None.

    Captions arrive as fragments, so a quote almost always straddles line breaks and
    covers only part of the first and last line. Scoring whole caption lines therefore
    fails exact quotes (a 10-word quote against two 21-word lines scores 0.64). So:
    locate a 6-word probe with str.find, then align the quote to the best-matching
    same-length substring of the surrounding text and score that.

    Brute-force difflib over every window is unusable: a 2-hour video took 33 s to
    reject one fabricated quote. Probing first keeps rejections under a millisecond.
    """
    rows = list(con.execute(
        "SELECT start_ms, text FROM transcripts WHERE item_id=? ORDER BY start_ms", (item_id,)))
    if not rows:
        return None
    q = _norm(quote)
    qt = q.split()
    if len(qt) < 6:
        return None
    norm_lines = [_norm(r["text"]) for r in rows]
    joined, offsets = "", []
    for nl in norm_lines:
        offsets.append(len(joined))
        joined += nl + " "
    n = len(q)

    def best_ratio(cand: str) -> float:
        """Ratio of the quote against its best-fitting substring of cand."""
        if not cand:
            return 0.0
        if len(cand) <= n + 4:
            return difflib.SequenceMatcher(None, q, cand, autojunk=False).ratio()
        sm = difflib.SequenceMatcher(None, q, cand, autojunk=False)
        m = sm.find_longest_match(0, n, 0, len(cand))
        a = max(0, min(m.b - m.a, len(cand) - n))
        return difflib.SequenceMatcher(None, q, cand[a:a + n], autojunk=False).ratio()

    import bisect

    def made(pos: int, r: float) -> dict:
        i = bisect.bisect_right(offsets, max(0, pos)) - 1
        j = bisect.bisect_right(offsets, pos + n) - 1
        i = max(0, min(i, len(rows) - 1))
        j = max(i, min(j, len(rows) - 1))
        return {"ratio": round(r, 4), "start_ms": rows[i]["start_ms"],
                "text": " ".join(x["text"] for x in rows[i:j + 1]), "lines": j - i + 1}

    best = {"ratio": 0.0}
    spans = [(0, min(6, len(qt))), (max(0, len(qt) // 2 - 3), len(qt) // 2 + 3),
             (max(0, len(qt) - 6), len(qt))]
    hits: list[int] = []
    for a, b in spans:
        probe = " ".join(qt[a:b])
        if len(probe) < 12:
            continue
        pos = joined.find(probe)
        while pos >= 0 and len(hits) < 16:
            hits.append(pos)
            pos = joined.find(probe, pos + 1)
    for pos in hits:
        for pad in (40, 160):
            lo = max(0, pos - pad)
            cand = joined[lo:min(len(joined), pos + n + pad)]
            r = best_ratio(cand)
            if r > best["ratio"]:
                best = made(pos, r)
            if best["ratio"] >= 0.995:
                return best if best["ratio"] >= min_ratio else None
    if best["ratio"] >= min_ratio:
        return best

    # No probe hit: rank line windows by bigram overlap, verify only the plausible few.
    qb = set(zip(qt, qt[1:]))
    cands = []
    for i in range(len(rows)):
        acc: list[str] = []
        for w in range(1, max_lines + 1):
            if i + w > len(rows):
                break
            acc.extend(norm_lines[i + w - 1].split())
            if len(acc) < len(qt) * 0.5:
                continue
            ov = len(qb & set(zip(acc, acc[1:]))) / len(qb)
            if ov >= 0.5:
                cands.append((ov, i, w))
            if len(acc) > len(qt) * 1.6:
                break
    for _, i, w in sorted(cands, reverse=True)[:12]:
        r = best_ratio(" ".join(norm_lines[i:i + w]))
        if r > best["ratio"]:
            best = made(offsets[i], r)
    return best if best["ratio"] >= min_ratio else None


def quote_hash(quote: str) -> str:
    return hashlib.sha256(_norm(quote).encode()).hexdigest()[:16]


# ---------------------------------------------------------------- articles

def store_article(con: sqlite3.Connection, source_id: int, url: str, title: str,
                  body: str, words: int, published: int | None = None,
                  kind: str = "article", path: str | None = None,
                  min_words: int = 400) -> tuple[int, bool] | None:
    """Store article/pdf text if it is substantive enough to distil."""
    if words < min_words:
        return None
    row = con.execute("SELECT id FROM items WHERE source_id=? AND ext_id=?",
                      (source_id, url)).fetchone()
    if row:
        con.execute("UPDATE items SET title=?, body=?, words=?, published=coalesce(?,published) "
                    "WHERE id=?", (title, body, words, published, row["id"]))
        con.commit()
        return row["id"], False
    item_id, created = upsert_item(
        con, source_id, url, title, kind="article" if kind == "article" else kind,
        url=url, body=body, words=words, published=published, path=path)
    con.commit()
    return item_id, created


def article_row(con: sqlite3.Connection, item_id: int) -> dict | None:
    """Return body split into paragraph anchors (#para-N) for card locators."""
    r = item_row(con, item_id)
    if not r or not r["body"]:
        return None
    paras = [p.strip() for p in r["body"].split("\n\n") if len(p.split()) >= 25]
    return {"id": r["id"], "title": r["title"], "url": r["url"],
            "paragraphs": paras, "words": r["words"]}


def para_locator(item_id: int, para_no: int, url: str) -> str:
    base = url or ""
    return f"{base}#para-{para_no}" if base else f"item:{item_id}#para-{para_no}"


# ---------------------------------------------------------------- reporting

def stats(con: sqlite3.Connection) -> dict:
    g = lambda q, *a: con.execute(q, a).fetchone()[0]
    per_source = []
    for s in source_rows(con, enabled_only=False):
        n_items = g("SELECT COUNT(*) FROM items WHERE source_id=? AND binned_at IS NULL", s["id"])
        n_tx = g("""SELECT COUNT(*) FROM transcripts t JOIN items i ON i.id=t.item_id
                    WHERE i.source_id=? AND i.binned_at IS NULL""", s["id"])
        n_words = g("""SELECT coalesce(sum(i.words),0) FROM items i
                       WHERE i.source_id=? AND i.kind IN ('article','pdf')
                         AND i.binned_at IS NULL""", s["id"])
        # What the source actually gave up: text Trunk can quote from, and the cards
        # that came out of it. A source with items but no text is a source doing badly.
        n_text = g("""SELECT COUNT(*) FROM items i
                       WHERE i.source_id=? AND i.binned_at IS NULL AND (
                         EXISTS (SELECT 1 FROM transcripts t WHERE t.item_id=i.id)
                         OR coalesce(i.words,0) > 0)""", s["id"])
        n_cards = g("""SELECT COUNT(*) FROM cards c JOIN items i ON i.id=c.item_id
                        WHERE i.source_id=? AND i.binned_at IS NULL
                          AND c.retired_at IS NULL""", s["id"])
        n_kept = g("""SELECT COUNT(*) FROM cards c JOIN items i ON i.id=c.item_id
                       WHERE i.source_id=? AND i.binned_at IS NULL
                         AND c.retired_at IS NULL AND c.status='active'""", s["id"])
        per_source.append({"id": s["id"], "slug": s["slug"], "name": s["name"],
                           "kind": s["kind"],
                           "items": n_items, "items_text": n_text,
                           "transcript_lines": n_tx,
                           "article_words": n_words, "cards": n_cards, "kept": n_kept,
                           "last_synced": s["last_synced"]})
    return {"sources": per_source,
            "items": g("SELECT COUNT(*) FROM items WHERE binned_at IS NULL"),
            "transcript_lines": g("SELECT COUNT(*) FROM transcripts"),
            "cards_proposed": g("SELECT COUNT(*) FROM cards WHERE status='proposed'"),
            "cards_accepted": g("SELECT COUNT(*) FROM cards WHERE status='accepted'"),
            "schema": g("PRAGMA user_version")}
