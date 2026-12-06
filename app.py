"""Trunk — HTTP layer (stdlib only, no Flask).

    python3 app.py --port 8790

Serves the app from trunk/static and reads/writes everything through db.py.
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import os
import re
import subprocess
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import urllib.request
from urllib.parse import parse_qs, unquote, urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools"))
import db  # noqa: E402
import drive  # noqa: E402
import epub_text  # noqa: E402
import feed  # noqa: E402
import sources  # noqa: E402
import shelves  # noqa: E402
import webpush  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(HERE, "static")
MEDIA_AUDIO = os.path.join(STATIC, "audio")
MEDIA_IMG = os.path.join(STATIC, "img")
DECK_IDS = ["น้ำ", "ไก่", "ข้าว", "หมา", "ห้า", "รถ"]

# Nudges: one a day, never inside quiet hours. The push service needs a contact
# address for the sender; nothing is sent anywhere else.
NUDGE_SUBJECT = os.environ.get("TRUNK_NUDGE_SUBJECT", "")   # mailto: or https: for the daily nudge
NUDGE_HOUR = int(os.environ.get("TRUNK_NUDGE_HOUR", "18"))
NUDGE_WEBHOOK = os.environ.get("TRUNK_NUDGE_WEBHOOK", "").strip()

# Parsed book outlines, keyed by (path, mtime). Reading a zip per request is fine
# for chapters, but the outline is rebuilt on every page render without this.
BOOK_CACHE: dict[tuple[str, float], dict] = {}
# Full chapter text for locating quotes, keyed separately so a lookup never evicts
# the outline the reader is using.
LOCATE_CACHE: dict[tuple[str, float], dict] = {}


def _fold(s: str) -> str:
    """Lowercase words and single spaces — enough to compare a quote to its page."""
    return " ".join((s or "").lower().split())


def _needles(quote: str):
    """Progressively shorter heads of a quote, longest first.

    A card's quote is copied from the source, but a paragraph break or a footnote
    in the middle can still stop the full string matching, so fall back to the head.
    """
    f = _fold(quote)
    for n in (120, 80, 50, 30):
        if len(f) >= n:
            yield f[:n]
        elif f:
            yield f



def shell_version() -> str:
    """The build the served HTML says it is — read from the file so it cannot drift from it."""
    try:
        with open(os.path.join(STATIC, "index.html"), encoding="utf-8") as fh:
            m = re.search(r"__shellVersion = '([^']+)'", fh.read())
    except OSError:
        return ""
    return m.group(1) if m else ""


def _int_or_none(q: dict, key: str):
    """Query-string int, or None when absent/blank/garbage."""
    try:
        raw = q.get(key, [""])[0]
        return int(raw) if raw not in ("", None) else None
    except (TypeError, ValueError):
        return None


class Handler(BaseHTTPRequestHandler):
    server_version = "Trunk/0.1"

    # ---------- helpers ----------
    def _send(self, code: int, body: bytes, ctype: str = "application/json; charset=utf-8",
              cache: str = "no-store"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, obj, code: int = 200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def _err(self, code: int, msg: str):
        self._json({"error": msg}, code)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        raw = self.rfile.read(n)
        try:
            return json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError:
            raise ValueError("body is not JSON")

    def _file(self, path: str, cache: str = "no-store", download: bool = False):
        """Send a file, honouring Range so a video can seek and a download can resume.

        Without 206 responses the player buffers the whole file before the first
        frame and seeking does nothing, so the byte range handling is not optional.
        """
        if not os.path.isfile(path):
            return self._err(404, "not found")
        ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
        size = os.path.getsize(path)
        start, end, partial = 0, size - 1, False
        rng = self.headers.get("Range") or ""
        if rng.startswith("bytes="):
            spec = rng[6:].split(",")[0].strip()
            a, _, b = spec.partition("-")
            try:
                if a:
                    start = max(0, int(a))
                    end = int(b) if b else size - 1
                elif b:                              # suffix range: last N bytes
                    start = max(0, size - int(b))
                partial = True
            except ValueError:
                start, end, partial = 0, size - 1, False
            end = min(end, size - 1)
            if start > end or start >= size:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
        length = end - start + 1
        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Cache-Control", cache)
        if download:
            self.send_header("Content-Disposition",
                             'attachment; filename="%s"' % os.path.basename(path))
        self.end_headers()
        if self.command == "HEAD":
            return
        try:
            with open(path, "rb") as fh:
                fh.seek(start)
                left = length
                while left > 0:
                    chunk = fh.read(min(262144, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass                                     # player closed the socket after seeking

    UA_RE = re.compile(r"(Opera Mini|OPR|Opera|Chrome|CriOS|EdgA|Firefox|FxiOS|Safari|Version)/([\d.]+)")
    UA_ORDER = ("Opera Mini", "OPR", "Opera", "EdgA", "CriOS", "Chrome", "Firefox", "FxiOS", "Version", "Safari")

    def log_message(self, format, *args):  # quieter than the default
        # Which browser, not just which path: "works in Chrome, not in Opera" is
        # unanswerable from a log that only records 127.0.0.1 and the path.
        # Pick by priority, not by position: Opera is "Chrome/120 … OPR/80" and Android
        # Chrome is "Chrome/120 … Safari/537.36", so either rule alone mislabels one.
        hits = dict(self.UA_RE.findall(self.headers.get("User-Agent") or ""))
        who = next((n + "/" + hits[n] for n in self.UA_ORDER if n in hits), "-")
        sys.stderr.write("%s [%s] %s\n" % (self.address_string(), who, format % args))

    # ---------- routes ----------
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        u = urlparse(self.path)
        p, q = u.path, parse_qs(u.query)
        try:
            if p in ("/", "/index.html"):
                return self._file(os.path.join(STATIC, "index.html"))
            if p == "/manifest.webmanifest":
                return self._file(os.path.join(STATIC, "manifest.webmanifest"),
                                  "public, max-age=3600")
            if p == "/sw.js":
                return self._file(os.path.join(STATIC, "sw.js"))
            if p in ("/icon.svg", "/favicon.ico"):
                return self._file(os.path.join(STATIC, "icon.svg"), "public, max-age=86400")
            if p.startswith("/icon-") and p.endswith(".png"):
                # the manifest and the service worker precache both ask for these at
                # the origin root; only /static/ used to be routed, so they 404'd
                return self._file(os.path.join(STATIC, os.path.basename(p)),
                                  "public, max-age=86400")
            if p == "/api/push/key":
                return self._json({"public": webpush.load_or_make_vapid()["public"],
                                   "subject": NUDGE_SUBJECT})
            if p == "/api/health":
                con = db.init()
                n = con.execute("SELECT COUNT(*) FROM words").fetchone()[0]
                con.close()
                return self._json({"ok": True, "words": n, "db": db.DB_PATH,
                                   "schema": db.SCHEMA_VERSION})
            if p == "/api/version":
                # A resumed PWA tab keeps running whatever build it started with, so the page
                # checks this and reloads itself once when the server has moved on.
                return self._json({"shell": shell_version()})
            if p == "/api/bootstrap":
                return self._json(self.bootstrap(q.get("profile", [db.DEFAULT_PROFILE])[0]))
            if p == "/api/words":
                con = db.connect()
                rows = db.search_words(con, q.get("q", [""])[0], q.get("cat", [""])[0],
                                       pending=("pending" in q))
                con.close()
                return self._json({"words": rows, "count": len(rows)})
            if p == "/api/deck":
                con = db.connect()
                res = db.build_queue(
                    con,
                    q.get("profile", [db.DEFAULT_PROFILE])[0],
                    _int_or_none(q, "new"),
                    _int_or_none(q, "review"),
                )
                con.close()
                return self._json(res)
            if p == "/api/prefs":
                con = db.connect()
                prefs = db.get_prefs(con, q.get("profile", [db.DEFAULT_PROFILE])[0])
                con.close()
                return self._json({"prefs": prefs})
            if p == "/api/favourites":
                con = db.connect()
                rows = db.favourites(con, q.get("profile", [db.DEFAULT_PROFILE])[0])
                con.close()
                return self._json({"favourites": rows})
            if p == "/api/items":
                return self._items(q)
            if p == "/api/shelves":
                return self._shelves(q)
            if p.startswith("/api/shelves/"):
                return self._shelf(unquote(p[len("/api/shelves/"):]), q)
            if p == "/api/feed":
                return self._feed(q)
            if p == "/api/cards/hidden":
                return self._cards_hidden(q)
            if p == "/api/cards/deck":
                return self._cards_deck(q)
            if p == "/api/cards":
                return self._cards(q)
            if p == "/api/sources":
                return self._sources()
            if p.startswith("/api/sources/"):
                return self._source_items(p.rsplit("/", 1)[-1])
            if p.startswith("/api/items/"):
                try:
                    item_id = int(p.rsplit("/", 1)[-1])
                except ValueError:
                    return self._err(400, "item id must be an integer")
                return self._item(item_id, q)
            if p == "/api/locate":
                return self._locate(q)
            if p == "/api/progress":
                return self._progress(q)
            if p == "/api/drive":
                return self._drive(q)
            if p.startswith("/tts/c/"):
                try:
                    card_id = int(p.rsplit("/", 1)[-1].split(".")[0])
                except ValueError:
                    return self._err(400, "card id must be an integer")
                return self._tts_card(card_id, q)
            if p.startswith("/media/"):
                try:
                    media_id = int(p.rsplit("/", 1)[-1].split(".")[0])
                except ValueError:
                    return self._err(400, "media id must be an integer")
                return self._media(media_id, q)
            if p.startswith("/api/book/"):
                try:
                    book_id = int(p.rsplit("/", 1)[-1])
                except ValueError:
                    return self._err(400, "book id must be an integer")
                return self._book_info(book_id)
            if p.startswith("/book/"):
                parts = p.split("/", 3)                    # '', 'book', id, 'c/3' | 'a/path'
                if len(parts) < 4:
                    return self._err(404, "no route")
                try:
                    book_id = int(parts[2])
                except ValueError:
                    return self._err(400, "book id must be an integer")
                rest = parts[3]
                if rest.startswith("c/"):
                    try:
                        return self._book_chapter(book_id, int(rest[2:].split("?")[0]))
                    except ValueError:
                        return self._err(400, "chapter must be an integer")
                if rest.startswith("a/"):
                    return self._book_asset(book_id, unquote(rest[2:].split("?")[0]))
                return self._err(404, "no route")
            if p.startswith("/audio/"):
                return self._file(os.path.join(MEDIA_AUDIO, os.path.basename(p)), "public, max-age=86400")
            if p.startswith("/img/"):
                return self._file(os.path.join(MEDIA_IMG, os.path.basename(p)), "public, max-age=86400")
            if p.startswith("/static/"):
                return self._file(os.path.join(STATIC, os.path.basename(p)))
            return self._err(404, "no route")
        except Exception:
            traceback.print_exc()
            return self._err(500, "server error")

    def do_POST(self):
        p = urlparse(self.path).path
        try:
            body = self._body()
            if p == "/api/review":
                return self._review(body)
            if p.startswith("/api/words/"):
                return self._word_check(p, body)
            if p == "/api/favourite":
                return self._favourite(body)
            if p == "/api/prefs":
                return self._prefs(body)
            if p == "/api/quote-check":
                return self._quote_check(body)
            if p == "/api/progress":
                return self._set_progress(body)
            if p == "/api/drive/heard":
                return self._drive_heard(body)
            if p.startswith("/api/items/") and p.endswith("/remux"):
                return self._remux(p)
            if p == "/api/push/subscribe":
                return self._push_subscribe(body)
            if p == "/api/push/unsubscribe":
                return self._push_unsubscribe(body)
            if p == "/api/push/test":
                return self._push_test(body)
            if p == "/api/bin":
                return self._bin(body)
            if p == "/api/bin/empty":
                return self._bin_empty(body)
            if p == "/api/cards/seen":
                return self._cards_seen(body)
            if p.startswith("/api/cards/") and p.endswith("/mark"):
                return self._card_mark(p, body)
            if p.startswith("/api/cards/") and p.endswith("/regen"):
                return self._card_regen(p, body)
            if p == "/api/cards/bulk":
                return self._cards_bulk(body)
            if p.startswith("/api/cards/"):
                return self._card_status(p, body)
            return self._err(404, "no route")
        except ValueError as e:
            return self._err(400, str(e))
        except Exception:
            traceback.print_exc()
            return self._err(500, "server error")

    # ---------- handlers ----------
    # ---------- push ----------
    def _push_subscribe(self, b: dict):
        """Register one browser. The endpoint is the identity, so a re-subscribe repairs."""
        sub = b.get("subscription") or {}
        keys = sub.get("keys") or {}
        endpoint = (sub.get("endpoint") or "").strip()
        if not endpoint or not keys.get("p256dh") or not keys.get("auth"):
            return self._err(400, "need a subscription with endpoint and keys")
        if not endpoint.startswith("https://"):
            return self._err(400, "push endpoints are https; this origin is not secure yet")
        prof = (b.get("profile") or db.DEFAULT_PROFILE).strip()
        con = db.connect()
        if not con.execute("SELECT 1 FROM profiles WHERE id=?", (prof,)).fetchone():
            con.close()
            return self._err(400, "no such profile")
        con.execute(
            "INSERT INTO push_subscriptions(endpoint,profile_id,p256dh,auth,ua,created_at) "
            "VALUES(?,?,?,?,?,?) ON CONFLICT(endpoint) DO UPDATE SET "
            "profile_id=excluded.profile_id, p256dh=excluded.p256dh, "
            "auth=excluded.auth, fails=0",
            (endpoint, prof, keys["p256dh"], keys["auth"],
             (self.headers.get("User-Agent") or "")[:200], int(time.time())))
        con.commit()
        n = con.execute("SELECT COUNT(*) FROM push_subscriptions WHERE profile_id=?",
                        (prof,)).fetchone()[0]
        con.close()
        return self._json({"ok": True, "profile": prof, "devices": n})

    def _push_unsubscribe(self, b: dict):
        endpoint = (b.get("endpoint") or "").strip()
        con = db.connect()
        con.execute("DELETE FROM push_subscriptions WHERE endpoint=?", (endpoint,))
        con.commit()
        con.close()
        return self._json({"ok": True, "removed": bool(endpoint)})

    def _push_test(self, b: dict):
        """Prove the whole chain now, not at 18:00 when nobody is watching."""
        prof = (b.get("profile") or db.DEFAULT_PROFILE).strip()
        return self._json(push_send(prof, "Trunk is awake",
                                    "This is a test nudge. Nothing is due because of it.",
                                    url="/#thai", tag="trunk-test"))

    def _word_check(self, path: str, body: dict):
        """Settle a model-drafted word: confirm it, correct it, or drop it.

        Drafted words never enter the deck until someone with ears on the audio
        says the Thai, the meaning and the tone actually match.
        """
        try:
            word_id = int([x for x in path.split("/") if x][-1])
        except (IndexError, ValueError):
            return self._err(400, "bad word id")
        action = (body.get("action") or "").strip()
        con = db.connect()
        row = con.execute("SELECT * FROM words WHERE id=?", (word_id,)).fetchone()
        if not row:
            con.close()
            return self._err(404, "no such word")
        if action == "drop":
            con.execute("UPDATE words SET dropped=1 WHERE id=?", (word_id,))
        elif action in ("verify", "fix"):
            sets, args = ["verified=1", "dropped=0"], []
            for col in ("en", "ipa", "roman"):
                val = (body.get(col) or "").strip()
                if val:
                    sets.append(col + "=?")
                    args.append(val)
            con.execute("UPDATE words SET " + ", ".join(sets) + " WHERE id=?", (*args, word_id))
        else:
            con.close()
            return self._err(400, "action must be verify, fix or drop")
        con.commit()
        left = con.execute("SELECT COUNT(*) FROM words WHERE verified=0 AND dropped=0").fetchone()[0]
        con.close()
        return self._json({"ok": True, "id": word_id, "action": action, "pending": left})

    def _card_status(self, path: str, body: dict):
        """Keep, reject, or un-decide one card.

        The quote was already proved against its source before the card existed,
        so this is the human judgement call and nothing more.
        """
        parts = [x for x in path.split("/") if x]
        try:
            card_id = int(parts[-2])
        except (IndexError, ValueError):
            return self._err(400, "bad card id")
        status = (body.get("status") or "").strip()
        if status not in ("proposed", "active", "rejected"):
            raise ValueError("status must be proposed, active or rejected")
        reason = (body.get("reason") or "").strip()[:200] or None
        con = db.connect()
        row = con.execute("SELECT id, status FROM cards WHERE id=?", (card_id,)).fetchone()
        if not row:
            con.close()
            return self._err(404, "no such card")
        before = row["status"]
        con.execute("UPDATE cards SET status=?, reason=COALESCE(?, reason) WHERE id=?",
                    (status, reason, card_id))
        con.commit()
        by_status = dict(con.execute(
            "SELECT status, COUNT(*) FROM cards WHERE retired_at IS NULL GROUP BY status").fetchall())
        con.close()
        return self._json({"ok": True, "id": card_id, "was": before,
                           "status": status, "by_status": by_status})

    # ---------- the feed ----------
    def _feed(self, q: dict):
        """A page of cards for one profile. Never a question, never a quota."""
        con = db.connect()
        try:
            profile = q.get("profile", [db.DEFAULT_PROFILE])[0]
            try:
                limit = min(60, max(1, int(q.get("limit", ["20"])[0] or 20)))
            except ValueError:
                limit = 20
            skip = {int(x) for x in (q.get("exclude", [""])[0] or "").split(",")
                    if x.strip().lstrip("-").isdigit()}
            saved = (q.get("saved", ["0"])[0] in ("1", "true"))
            return self._json(feed.feed(con, profile, limit=limit, exclude=skip, saved=saved))
        finally:
            con.close()

    def _cards_hidden(self, q: dict):
        con = db.connect()
        try:
            return self._json(feed.hidden(con, q.get("profile", [db.DEFAULT_PROFILE])[0]))
        finally:
            con.close()

    def _cards_seen(self, body: dict):
        items = body.get("cards") if isinstance(body.get("cards"), list) else body.get("seen")
        if not isinstance(items, list):
            raise ValueError("send {cards:[{id,dwell_ms}]}")
        con = db.connect()
        try:
            return self._json(feed.seen(con, body.get("profile") or db.DEFAULT_PROFILE, items[:200]))
        finally:
            con.close()

    def _card_mark(self, path: str, body: dict):
        parts = [x for x in path.split("/") if x]
        try:
            card_id = int(parts[-2])
        except (IndexError, ValueError):
            return self._err(400, "bad card id")
        what = (body.get("mark") or "").strip()
        if what not in ("save", "unsave", "love", "unlove", "hide", "unhide", "show"):
            raise ValueError("mark must be save, unsave, love, unlove, hide, unhide or show")
        con = db.connect()
        try:
            out = feed.mark(con, body.get("profile") or db.DEFAULT_PROFILE, card_id, what)
            return self._json(out, 200 if out.get("ok") else 404)
        finally:
            con.close()

    def _card_regen(self, path: str, body: dict):
        """Re-read the passage and write the other card it supports. Slow on purpose."""
        parts = [x for x in path.split("/") if x]
        try:
            card_id = int(parts[-2])
        except (IndexError, ValueError):
            return self._err(400, "bad card id")
        con = db.connect()
        try:
            out = feed.regen(con, body.get("profile") or db.DEFAULT_PROFILE, card_id)
            return self._json(out, 200 if out.get("ok") else 422)
        finally:
            con.close()

    def _bin(self, body: dict):
        """Bin an item, or every item in a folder (a series), or undo it.

        Nothing here deletes: binned_at is a timestamp, and clearing it puts the item
        back exactly where it was. The file on disk is never opened.
        """
        restore = bool(body.get("restore"))
        folder = (body.get("folder") or "").strip().rstrip("/")
        ids = body.get("ids") or []
        con = db.connect()
        if folder:
            if not folder.startswith("media/") or "%" in folder or ".." in folder:
                raise ValueError("folder must be a path inside the library")
            ids = [r[0] for r in con.execute(
                "SELECT id FROM items WHERE path LIKE ?", (folder + "/%",)).fetchall()]
        if not isinstance(ids, list) or not ids:
            raise ValueError("give ids or a folder")
        ids = [int(i) for i in ids][:2000]
        marks = ",".join("?" * len(ids))
        n = con.execute(f"UPDATE items SET binned_at=? WHERE id IN ({marks})",
                        (None if restore else int(time.time()), *ids)).rowcount
        con.commit()
        binned = con.execute("SELECT COUNT(*) FROM items WHERE binned_at IS NOT NULL").fetchone()[0]
        con.close()
        return self._json({"ok": True, "changed": n, "binned": binned,
                           "restore": restore, "folder": folder or None})

    def _bin_empty(self, body: dict):
        """Empty the bin: app records only, plus the generated web copies.

        The records go (cards, progress, the item row). Files in media/web/ that Trunk
        itself produced go too, because they are regenerable. The source media on the
        drive is never deleted — that is the one rule this app does not bend.
        """
        webroot = os.path.realpath(os.path.join(HERE, "media", "web"))
        con = db.connect()
        rows = [dict(r) for r in con.execute(
            "SELECT id, title, meta FROM items WHERE binned_at IS NOT NULL")]
        freed, web_deleted, skipped = 0, 0, []
        for r in rows:
            try:
                meta = json.loads(r["meta"] or "{}")
            except (TypeError, ValueError):
                meta = {}
            rel = meta.get("webcopy")
            if rel:
                path = os.path.realpath(os.path.join(HERE, rel))
                # only inside media/web/, never a path that escaped it
                if path.startswith(webroot + os.sep) and os.path.isfile(path):
                    freed += os.path.getsize(path)
                    try:
                        os.remove(path)
                        web_deleted += 1
                    except OSError:
                        skipped.append(rel)
            con.execute("DELETE FROM cards WHERE item_id=?", (r["id"],))
            con.execute("DELETE FROM progress WHERE item_id=?", (r["id"],))
            con.execute("DELETE FROM items WHERE id=?", (r["id"],))
        con.execute("DELETE FROM progress WHERE item_id NOT IN (SELECT id FROM items)")
        con.commit()
        con.close()
        return self._json({"ok": True, "items": len(rows), "web_deleted": web_deleted,
                           "freed_mb": round(freed / 1048576, 1), "skipped": skipped})

    def _cards_bulk(self, body: dict):
        """One decision across many cards — clearing a proposal backlog in one go."""
        ids = body.get("ids") or []
        status = (body.get("status") or "").strip()
        if status not in ("proposed", "active", "rejected"):
            raise ValueError("status must be proposed, active or rejected")
        if not isinstance(ids, list) or not ids:
            raise ValueError("ids must be a non-empty list")
        ids = [int(i) for i in ids][:2000]
        marks = ",".join("?" * len(ids))
        con = db.connect()
        n = con.execute(f"UPDATE cards SET status=? WHERE id IN ({marks})", (status, *ids)).rowcount
        con.commit()
        by_status = dict(con.execute(
            "SELECT status, COUNT(*) FROM cards WHERE retired_at IS NULL GROUP BY status").fetchall())
        con.close()
        return self._json({"ok": True, "changed": n, "status": status, "by_status": by_status})

    def bootstrap(self, profile: str) -> dict:
        con = db.connect()
        words = db.search_words(con)
        by_th = {w["th"]: w for w in words}
        names = [dict(r) for r in con.execute("SELECT id,name,is_kid,sex FROM profiles ORDER BY is_kid, id")]
        if profile not in {n["id"] for n in names}:
            profile = db.DEFAULT_PROFILE
        q = db.build_queue(con, profile)
        deck = [w["id"] for w in q["queue"]][:20]
        if len(deck) < 2:                       # brand-new database, nothing reviewed
            deck = [by_th[t]["id"] for t in DECK_IDS if t in by_th]
        favs = db.favourites(con, profile)
        con.close()
        counts = q["counts"]
        return {
            "profile": profile,
            "profiles": names,
            "words": words,
            "deck": deck,
            "prefs": q["prefs"],
            "favourites": favs,
            "stats": {"reviews": counts["reviews_today"], "due_words": q["due"],
                      "words": len(words), "streak": counts["streak"],
                      "new_available": counts["new_available"],
                      "next_due": counts["next_due"],
                      "accuracy_7d": counts["accuracy_7d"]},
        }

    def _items(self, q: dict):
        """The library: every item Trunk knows about, newest first."""
        kind = q.get("kind", ["all"])[0]
        source = q.get("source", ["all"])[0]
        text = (q.get("q", [""])[0] or "").strip()
        try:
            limit = max(1, min(int(q.get("limit", ["200"])[0]), 500))
        except ValueError:
            limit = 200
        where, args = [], []
        if kind in ("video", "article", "pdf", "epub", "audio"):
            where.append("i.kind=?")
            args.append(kind)
        if source != "all":
            where.append("s.slug=?")
            args.append(source)
        if text:
            where.append("lower(i.title) LIKE ?")
            args.append("%" + text.lower() + "%")
        binned = q.get("bin", ["0"])[0] == "1"
        where.append("i.binned_at IS NOT NULL" if binned else "i.binned_at IS NULL")
        clause = ("WHERE " + " AND ".join(where)) if where else ""
        con = db.connect()
        rows = [dict(r) for r in con.execute(
            f"""SELECT i.id, i.kind, i.title, i.url, i.duration_s, i.words, i.published,
                       i.transcript_state, i.caption_kind, i.cards_made,
                       i.path, i.thumb, i.author, i.bytes,
                       s.slug AS source_slug, s.name AS source_name,
                       (SELECT COUNT(*) FROM transcripts t WHERE t.item_id=i.id) AS lines
                FROM items i LEFT JOIN sources s ON s.id=i.source_id
                {clause}
                ORDER BY coalesce(i.published, i.added_at, 0) DESC, i.id DESC LIMIT ?""", (*args, limit))]
        # Every tile says which shelf it is on, so a search result is never an orphan.
        lab = shelves.labels(con, q.get("profile", [db.DEFAULT_PROFILE])[0])
        for r in rows:
            at = lab.get(r["id"])
            r["shelf_title"] = at["title"] if at else None
            r["shelf_key"] = at["key"] if at else None
            r["section"] = at["section"] if at else None
        # Counts describe the live library; the bin is reported separately so an
        # emptied or binned shelf never quietly changes what "all items" means.
        counts = dict(con.execute(
            "SELECT kind, COUNT(*) FROM items WHERE binned_at IS NULL GROUP BY kind").fetchall())
        total = con.execute("SELECT COUNT(*) FROM items WHERE binned_at IS NULL").fetchone()[0]
        binned_n = con.execute("SELECT COUNT(*) FROM items WHERE binned_at IS NOT NULL").fetchone()[0]
        con.close()
        return self._json({"items": rows, "counts": counts, "total": total,
                           "binned": binned_n, "bin_view": binned,
                           "filter": {"kind": kind, "source": source, "q": text}})

    def _shelves(self, q: dict):
        """Everything the library is made of, one row per folder or source."""
        profile = q.get("profile", [db.DEFAULT_PROFILE])[0]
        text = (q.get("q", [""])[0] or "").strip()
        con = db.connect()
        try:
            rows = shelves.list_shelves(con, profile, text)
            started = shelves.in_progress(con, profile)
        finally:
            con.close()
        return self._json({"shelves": rows, "count": len(rows), "q": text,
                           "continue": started})

    def _shelf(self, key: str, q: dict):
        """One shelf, in listening order, with each section named."""
        profile = q.get("profile", [db.DEFAULT_PROFILE])[0]
        con = db.connect()
        try:
            shelf = shelves.get_shelf(con, profile, key)
        finally:
            con.close()
        if not shelf:
            return self._err(404, "no such shelf")
        return self._json({"shelf": shelf})

    def _cards_deck(self, q: dict):
        """Kept cards due to be read, then ones never read. Reading is the review."""
        profile = q.get("profile", [db.DEFAULT_PROFILE])[0]
        try:
            limit = max(1, min(int(q.get("limit", ["12"])[0]), 50))
        except ValueError:
            limit = 12
        con = db.connect()
        res = db.card_queue(con, profile, limit)
        lab = shelves.labels(con, profile)
        for card in res["queue"]:
            at = lab.get(card["item_id"])
            card["shelf_title"] = at["title"] if at else None
            card["shelf_key"] = at["key"] if at else None
            card["section"] = at["section"] if at else None
        con.close()
        return self._json(res)

    def _cards(self, q: dict):
        """Distilled cards, newest first. Only cards whose quote was proved survive."""
        status = q.get("status", ["all"])[0]
        kind = q.get("kind", ["all"])[0]
        try:
            limit = max(1, min(int(q.get("limit", ["200"])[0]), 1000))
        except ValueError:
            limit = 200
        where, args = ["c.retired_at IS NULL", "i.binned_at IS NULL"], []
        if status in ("proposed", "active", "rejected"):
            where.append("c.status=?")
            args.append(status)
        if kind in ("principle", "tactic", "warning", "story"):
            where.append("c.kind=?")
            args.append(kind)
        if q.get("item"):
            where.append("c.item_id=?")
            args.append(int(q["item"][0]))
        # Every word has to appear somewhere in the card or its source title. LIKE is
        # case-insensitive for ASCII, which is what an English quote needs; the ESCAPE
        # keeps a literal % or _ from turning the query into a wildcard.
        for word in [w for w in re.split(r"\s+", (q.get("q", [""])[0] or "").strip()) if w]:
            pat = "%" + word.replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_") + "%"
            where.append("(c.claim LIKE ? ESCAPE '\\' OR c.quote LIKE ? ESCAPE '\\'"
                         " OR c.why LIKE ? ESCAPE '\\' OR c.how LIKE ? ESCAPE '\\'"
                         " OR i.title LIKE ? ESCAPE '\\')")
            args.extend([pat] * 5)
        con = db.connect()
        rows = [dict(r) for r in con.execute(
            f"""SELECT c.id, c.item_id, c.claim, c.why, c.how, c.quote, c.locator, c.kind,
                       c.confidence, c.status, i.title AS item_title, i.kind AS item_kind,
                       i.url AS item_url, i.duration_s, s.name AS source_name
                FROM cards c JOIN items i ON i.id=c.item_id
                LEFT JOIN sources s ON s.id=i.source_id
                WHERE {' AND '.join(where)}
                ORDER BY c.id DESC LIMIT ?""", (*args, limit))]
        # `count` is what came back; `total` is how many match the filter. Without the
        # latter the UI cannot tell 500 rows from all 877 and never offers the rest.
        total = con.execute(
            f"""SELECT COUNT(*) FROM cards c JOIN items i ON i.id=c.item_id
                WHERE {' AND '.join(where)}""", args).fetchone()[0]
        live = ("FROM cards c JOIN items i ON i.id=c.item_id "
                "WHERE c.retired_at IS NULL AND i.binned_at IS NULL")
        counts = dict(con.execute(f"SELECT c.kind, COUNT(*) {live} GROUP BY c.kind").fetchall())
        by_status = dict(con.execute(f"SELECT c.status, COUNT(*) {live} GROUP BY c.status").fetchall())
        items_with = con.execute(f"SELECT COUNT(DISTINCT c.item_id) {live}").fetchone()[0]
        lab = shelves.labels(con, q.get("profile", [db.DEFAULT_PROFILE])[0])
        for r in rows:
            at = lab.get(r["item_id"])
            r["shelf_title"] = at["title"] if at else None
            r["shelf_key"] = at["key"] if at else None
            r["section"] = at["section"] if at else None
        con.close()
        return self._json({"cards": rows, "count": len(rows), "total": total, "counts": counts,
                           "by_status": by_status, "items": items_with})

    def _sources(self):
        con = db.connect()
        st = sources.stats(con)
        all_shelves = shelves.list_shelves(con, db.DEFAULT_PROFILE)
        # which shelf each item sits on: a local source (the drive) is not one
        # shelf, it is every folder it feeds, so count them from the items
        owner = {}
        for sh in shelves.snapshot(con, db.DEFAULT_PROFILE)["shelves"]:
            for it in sh["flat"]:
                owner.setdefault(it["id"], sh["key"])
        per_source = {}
        for it_id, src_id in con.execute(
                "SELECT id, source_id FROM items WHERE binned_at IS NULL"):
            key = owner.get(it_id)
            if key:
                d = per_source.setdefault(src_id, {})
                d[key] = d.get(key, 0) + 1
        titles = {sh["key"]: sh["title"] for sh in all_shelves}
        for s in st["sources"]:
            s["latest"] = [dict(r) for r in con.execute(
                """SELECT id,kind,title,url,words,duration_s,published,thumb,caption_kind,
                          transcript_state,cards_made
                   FROM items WHERE source_id=(SELECT id FROM sources WHERE slug=?)
                     AND binned_at IS NULL
                   ORDER BY coalesce(published,0) DESC, id DESC LIMIT 6""", (s["slug"],))]
            # a web source is one shelf; the drive feeds many folders, so list them
            s["shelves"] = [{"key": k, "title": titles.get(k, k), "items": n}
                            for k, n in sorted(per_source.get(s["id"], {}).items(),
                                               key=lambda kv: (-kv[1], titles.get(kv[0], kv[0])))]
        con.close()
        return self._json(st)

    def _source_items(self, slug: str):
        con = db.connect()
        src = con.execute("SELECT * FROM sources WHERE slug=?", (slug,)).fetchone()
        if not src:
            con.close()
            return self._err(404, "no such source")
        items = [dict(r) for r in con.execute(
            """SELECT id,kind,title,url,words,duration_s,published,thumb,caption_kind,
                      transcript_state,distill_state,cards_made
               FROM items WHERE source_id=? AND binned_at IS NULL
               ORDER BY coalesce(published,0) DESC, id DESC""", (src["id"],))]
        con.close()
        return self._json({"source": dict(src), "items": items})

    def _item(self, item_id: int, q: dict):
        con = db.connect()
        it = sources.item_row(con, item_id)
        if not it:
            con.close()
            return self._err(404, "no such item")
        d = dict(it)
        d.pop("body", None)                     # served as paragraphs below
        try:
            meta = json.loads(d.get("meta") or "{}")
        except (TypeError, ValueError):
            meta = {}
        d["play"] = meta.get("play", "ok")      # ok | remux | transcode
        d["webcopy"] = meta.get("webcopy")
        d["webbytes"] = meta.get("webbytes")     # the copy can be far smaller than the original
        # Folder = series: the detail view offers to bin the whole run at once.
        d["binned_at"] = it["binned_at"] if "binned_at" in it.keys() else None
        d["folder"] = os.path.dirname(it["path"] or "") or None
        if d["folder"]:
            d["folder_n"] = con.execute(
                "SELECT COUNT(*) FROM items WHERE path LIKE ? AND id<>?",
                (d["folder"].rstrip("/") + "/%", item_id)).fetchone()[0]
        else:
            d["folder_n"] = 0
        if it["kind"] == "video":
            rows = [dict(r) for r in con.execute(
                "SELECT start_ms,text FROM transcripts WHERE item_id=? ORDER BY start_ms LIMIT 8000",
                (item_id,))]
            d["transcript"] = rows
            d["transcript_words"] = sum(len(r["text"].split()) for r in rows)
        else:
            paras = [p for p in (it["body"] or "").split("\n\n") if p.strip()]
            d["paragraphs"] = [{"n": i + 1, "text": p} for i, p in enumerate(paras)]
        d["shelf"] = shelves.item_shelf(con, q.get("profile", [db.DEFAULT_PROFILE])[0], item_id)
        con.close()
        return self._json({"item": d})

    def _remux(self, path: str):
        """Copy one file's streams into an mp4 the browser will open (no re-encode)."""
        parts = [x for x in path.split("/") if x]
        try:
            item_id = int(parts[-2])
        except (IndexError, ValueError):
            return self._err(400, "bad item id")
        con = db.connect()
        it = con.execute("SELECT id,path,meta FROM items WHERE id=?", (item_id,)).fetchone()
        con.close()
        if not it or not it["path"]:
            return self._err(404, "that item has no local file")
        src = os.path.realpath(os.path.join(HERE, it["path"]))
        if not src.startswith(os.path.realpath(HERE) + os.sep) or not os.path.isfile(src):
            return self._err(404, "that item has no local file")
        dest_dir = os.path.join(HERE, "media", "web")
        os.makedirs(dest_dir, exist_ok=True)
        name = os.path.splitext(os.path.basename(src))[0][:60].replace(" ", "_") + f"-{item_id}.mp4"
        dest = os.path.join(dest_dir, name)
        r = subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-i", src, "-map", "0:v:0?", "-map", "0:a:0?",
             "-c", "copy", "-movflags", "+faststart", dest],
            capture_output=True, text=True, timeout=1800)
        if r.returncode != 0 or not os.path.exists(dest) or os.path.getsize(dest) == 0:
            if os.path.exists(dest) and os.path.getsize(dest) == 0:
                os.remove(dest)
            return self._err(500, "could not make a web copy: " + (r.stderr or "")[-200:])
        web = os.path.relpath(dest, HERE)
        con = db.connect()
        row = con.execute("SELECT meta FROM items WHERE id=?", (item_id,)).fetchone()
        try:
            meta = json.loads(row["meta"] or "{}") if row else {}
        except (TypeError, ValueError):
            meta = {}
        meta.update(webcopy=web, play="remux")   # the copy plays, the original still does not
        con.execute("UPDATE items SET meta=? WHERE id=?", (json.dumps(meta), item_id))
        con.commit()
        con.close()
        return self._json({"ok": True, "id": item_id, "webcopy": web,
                           "bytes": os.path.getsize(dest)})

    def _media(self, item_id: int, q: dict):
        """Serve the item's own file (book, PDF, downloaded video) with byte ranges."""
        con = db.connect()
        it = con.execute("SELECT id,path,meta FROM items WHERE id=?", (item_id,)).fetchone()
        if it and "web" in q:
            try:
                web = (json.loads(it["meta"] or "{}") or {}).get("webcopy")
            except (TypeError, ValueError):
                web = None
            if web:
                it = dict(it, path=web)
        con.close()
        if not it or not it["path"]:
            return self._err(404, "no local file for that item")
        full = os.path.realpath(os.path.join(HERE, it["path"]))
        root = os.path.realpath(HERE) + os.sep
        if not full.startswith(root) or not os.path.isfile(full):
            return self._err(404, "no local file for that item")
        return self._file(full, "private, max-age=3600", download=("download" in q))

    def _locate(self, q: dict):
        """Turn a card into the exact place in its source.

        A card is a quote proved against a source, so "open source" must land on that
        quote: a timestamp for media, the paragraph for text, the chapter for a book.
        """
        cid = _int_or_none(q, "card")
        if not cid:
            return self._err(400, "need a card id")
        con = db.connect()
        c = con.execute("SELECT id,item_id,quote,locator,t_start_ms FROM cards WHERE id=?",
                        (cid,)).fetchone()
        if not c:
            con.close()
            return self._err(404, "no such card")
        it = sources.item_row(con, c["item_id"])
        con.close()
        if not it:
            return self._err(404, "no such item")
        loc = c["locator"] or ""
        if c["t_start_ms"] is not None:                 # spoken: the clock is exact
            return self._json({"anchor": {"type": "media", "ms": int(c["t_start_ms"]),
                                          "locator": loc}})

        quote = c["quote"] or ""
        kind = it["kind"]
        if kind == "epub":
            full = self._book_path(c["item_id"])
            if full:
                key = (full, os.path.getmtime(full))
                book = LOCATE_CACHE.get(key)
                if not book:
                    book = epub_text.read(full)
                    LOCATE_CACHE.clear()
                    LOCATE_CACHE[key] = book
                for needle in _needles(quote):
                    for ch in book["chapters"]:
                        if needle in _fold(ch["text"]):
                            return self._json({"anchor": {
                                "type": "book", "chapter": ch["index"],
                                "chapter_title": ch["title"], "snippet": quote,
                                "locator": loc}})

        paras = [p for p in (it["body"] or "").split("\n\n") if p.strip()]
        for needle in _needles(quote):
            for i, p in enumerate(paras):
                if needle in _fold(p):
                    return self._json({"anchor": {"type": "text", "para": i + 1,
                                                  "snippet": quote, "locator": loc}})
        return self._json({"anchor": {"type": "none", "locator": loc}})

    def _book_path(self, item_id: int) -> str | None:
        """Resolve an EPUB item to a file inside Trunk, or None."""
        con = db.connect()
        it = con.execute("SELECT path FROM items WHERE id=? AND kind='epub'", (item_id,)).fetchone()
        con.close()
        if not it or not it["path"]:
            return None
        full = os.path.realpath(os.path.join(HERE, it["path"]))
        if not full.startswith(os.path.realpath(HERE) + os.sep) or not os.path.isfile(full):
            return None
        return full

    def _book_info(self, item_id: int):
        full = self._book_path(item_id)
        if not full:
            return self._err(404, "no book for that item")
        key = (full, os.path.getmtime(full))
        info = BOOK_CACHE.get(key)
        if not info:
            info = epub_text.chapter_list(full)
            BOOK_CACHE.clear()
            BOOK_CACHE[key] = info
        return self._json({"book": info})

    def _book_chapter(self, item_id: int, n: int):
        full = self._book_path(item_id)
        if not full:
            return self._err(404, "no book for that item")
        html = epub_text.chapter_html(full, n, lambda target: f"/book/{item_id}/a/{target}")
        if html is None:
            return self._err(404, "no such chapter")
        self._send(200, html.encode("utf-8"), "text/html; charset=utf-8", "private, max-age=3600")

    def _book_asset(self, item_id: int, href: str):
        full = self._book_path(item_id)
        if not full:
            return self._err(404, "no book for that item")
        try:
            data, ctype = epub_text.asset_bytes(full, href)
        except KeyError:
            return self._err(404, "no such asset in that book")
        self._send(200, data, ctype, "private, max-age=86400")

    def _drive(self, q: dict):
        """Drive mode: the next stretch of listening, items and spoken cards in order."""
        profile = (q.get("profile", [db.DEFAULT_PROFILE])[0] or db.DEFAULT_PROFILE)
        try:
            minutes = max(0, min(int(q.get("minutes", ["0"])[0] or 0), 600))
        except ValueError:
            minutes = 0
        skip_items = [x for x in (q.get("skip_items", [""])[0] or "").split(",") if x.isdigit()]
        skip_cards = [x for x in (q.get("skip_cards", [""])[0] or "").split(",") if x.isdigit()]
        con = db.connect()
        try:
            return self._json(drive.build_queue(con, profile, minutes, skip_items, skip_cards))
        finally:
            con.close()

    def _tts_card(self, card_id: int, q: dict):
        """One card read aloud (made once with Piper, then served from data/tts/)."""
        role = q.get("role", ["idea"])[0]
        if role not in ("recap", "review", "idea"):
            role = "idea"
        con = db.connect()
        card = drive.card_by_id(con, card_id)
        con.close()
        if not card:
            return self._err(404, "no such card")
        try:
            path = drive.make_card_audio(card, role)
        except Exception as e:
            print("tts:", e, flush=True)
            return self._err(503, "could not make the audio for that card")
        return self._file(path, "public, max-age=31536000, immutable")

    def _drive_heard(self, b: dict):
        profile = (b.get("profile") or db.DEFAULT_PROFILE)
        card_id = b.get("card_id")
        item_id = b.get("item_id")
        con = db.connect()
        drive.log_heard(con, profile, int(card_id) if card_id else None,
                        int(item_id) if item_id else None, str(b.get("role") or ""),
                        bool(b.get("skipped")))
        con.commit()
        con.close()
        return self._json({"ok": True})

    def _progress(self, q: dict):
        """Where this profile stopped — one row per (item, profile)."""
        profile = (q.get("profile", [db.DEFAULT_PROFILE])[0] or db.DEFAULT_PROFILE)
        item_id = _int_or_none(q, "item")
        con = db.connect()
        if item_id:
            r = con.execute("SELECT * FROM progress WHERE item_id=? AND profile_id=?",
                            (item_id, profile)).fetchone()
            con.close()
            return self._json({"progress": dict(r) if r else None})
        rows = [dict(r) for r in con.execute(
            """SELECT p.item_id, p.position_ms, p.position_pct, p.locator, p.updated_at,
                      i.title, i.kind, i.duration_s, i.words
                 FROM progress p JOIN items i ON i.id=p.item_id
                WHERE p.profile_id=? ORDER BY p.updated_at DESC LIMIT 20""", (profile,))]
        con.close()
        return self._json({"recent": rows})

    def _set_progress(self, b: dict):
        try:
            item_id = int(b["item_id"])
        except (KeyError, TypeError, ValueError):
            return self._err(400, "need item_id (int)")
        profile = str(b.get("profile") or db.DEFAULT_PROFILE)
        ms = b.get("position_ms")
        pct = b.get("position_pct")
        loc = b.get("locator")
        con = db.connect()
        if not con.execute("SELECT 1 FROM items WHERE id=?", (item_id,)).fetchone():
            con.close()
            return self._err(404, "no such item")
        # coalesce, not overwrite: a book reports percent and a video reports ms,
        # and neither should wipe the other's field.
        con.execute(
            """INSERT INTO progress (item_id,profile_id,position_ms,position_pct,locator,updated_at)
               VALUES (?,?,?,?,?,?)
               ON CONFLICT(item_id,profile_id) DO UPDATE SET
                 position_ms = coalesce(excluded.position_ms, progress.position_ms),
                 position_pct = coalesce(excluded.position_pct, progress.position_pct),
                 locator = coalesce(excluded.locator, progress.locator),
                 updated_at = excluded.updated_at""",
            (item_id, profile, ms, pct, loc, int(time.time())))
        con.commit()
        r = con.execute("SELECT * FROM progress WHERE item_id=? AND profile_id=?",
                        (item_id, profile)).fetchone()
        con.close()
        return self._json({"ok": True, "progress": dict(r)})

    def _quote_check(self, b: dict):
        """Prove a quote against a transcript. The gate every distilled card must pass."""
        try:
            item_id = int(b["item_id"])
            quote = str(b["quote"])
        except (KeyError, TypeError, ValueError):
            return self._err(400, "need item_id (int) and quote (str)")
        con = db.connect()
        hit = sources.quote_span(con, item_id, quote)
        con.close()
        return self._json({"ok": bool(hit), "match": hit})

    def _prefs(self, b: dict):
        profile = b.get("profile") or db.DEFAULT_PROFILE
        try:
            new = b.get("new_per_day")
            rev = b.get("review_per_day")
            con = db.connect()
            prefs = db.set_prefs(
                con, profile, dir=b.get("dir"),
                new_per_day=None if new in (None, "") else int(new),
                review_per_day=None if rev in (None, "") else int(rev),
                show_roman=None if b.get("show_roman") is None else int(bool(b["show_roman"])),
            )
            con.close()
        except (TypeError, ValueError):
            return self._err(400, "prefs must be dir/new_per_day/review_per_day/show_roman")
        return self._json({"prefs": prefs})

    def _review(self, b: dict):
        try:
            profile = b.get("profile") or db.DEFAULT_PROFILE
            kind = b.get("kind") or "word"
            sid = int(b["id"])
            grade = int(b.get("grade", 2))
        except (KeyError, TypeError, ValueError):
            return self._err(400, "need id and grade")
        if kind not in ("word", "card"):
            return self._err(400, "kind must be word or card")
        if grade not in (0, 1, 2, 3):
            return self._err(400, "grade must be 0..3")
        con = db.connect()
        res = db.record_review(con, profile, kind, sid, grade, b.get("dir"))
        con.close()
        return self._json(res)

    def _favourite(self, b: dict):
        profile = b.get("profile") or db.DEFAULT_PROFILE
        k = (b.get("k") or "").strip()
        if not k:
            return self._err(400, "need k")
        op = b.get("op") or "toggle"
        con = db.connect()
        exists = con.execute("SELECT 1 FROM favourites WHERE profile_id=? AND k=?",
                             (profile, k)).fetchone()
        remove = op == "remove" or (op == "toggle" and exists)
        if remove:
            con.execute("DELETE FROM favourites WHERE profile_id=? AND k=?", (profile, k))
        else:
            con.execute(
                "INSERT INTO favourites(profile_id,k,kind,title,sub,ref,created_at) VALUES(?,?,?,?,?,?,?) "
                "ON CONFLICT(profile_id,k) DO NOTHING",
                (profile, k, b.get("kind") or "Item", b.get("title") or k,
                 b.get("sub") or "", b.get("ref") or "", int(time.time())),
            )
        con.commit()
        rows = db.favourites(con, profile)
        con.close()
        return self._json({"removed": bool(remove), "favourites": rows})


# ---------------------------------------------------------------- nudges

def push_send(profile: str, title: str, body: str, url: str = "/#thai",
              tag: str = "trunk-daily") -> dict:
    """One notification to every device this profile registered."""
    con = db.connect()
    rows = con.execute("SELECT endpoint, p256dh, auth FROM push_subscriptions "
                       "WHERE profile_id=?", (profile,)).fetchall()
    con.close()
    payload = {"title": title, "body": body, "url": url, "tag": tag}
    if not rows:
        # No device yet. A webhook is the fallback for "tell me anyway".
        if NUDGE_WEBHOOK:
            try:
                req = urllib.request.Request(
                    NUDGE_WEBHOOK, data=json.dumps(payload).encode(),
                    headers={"Content-Type": "application/json"})
                with urllib.request.urlopen(req, timeout=10) as r:
                    return {"sent": 0, "devices": 0, "via": "webhook", "status": r.status}
            except Exception as exc:               # noqa: BLE001
                return {"sent": 0, "devices": 0, "via": "webhook", "error": str(exc)[:200]}
        return {"sent": 0, "devices": 0, "reason": "no devices registered"}
    vapid = webpush.load_or_make_vapid()
    sent, results = 0, []
    for r in rows:
        sub = {"endpoint": r["endpoint"], "keys": {"p256dh": r["p256dh"], "auth": r["auth"]}}
        res = webpush.send(sub, payload, vapid, NUDGE_SUBJECT)
        results.append({"status": res["status"], "ok": res["ok"], "body": res["body"]})
        con = db.connect()
        if res["ok"]:
            sent += 1
            con.execute("UPDATE push_subscriptions SET fails=0, last_ok=? WHERE endpoint=?",
                        (int(time.time()), r["endpoint"]))
        else:
            con.execute("UPDATE push_subscriptions SET fails=fails+1 WHERE endpoint=?",
                        (r["endpoint"],))
            if res["status"] in (404, 410):        # gone: the browser dropped it
                con.execute("DELETE FROM push_subscriptions WHERE endpoint=?", (r["endpoint"],))
        con.commit()
        con.close()
    return {"sent": sent, "devices": len(rows), "results": results}


def due_summary(profile: str) -> dict:
    con = db.connect()
    deck = db.build_queue(con, profile)
    con.close()
    return {"due": deck["due"], "new": deck["new"], "total": deck["due"] + deck["new"]}


def nudge_once(profile: str = db.DEFAULT_PROFILE, force: bool = False) -> dict:
    """At most one nudge per profile per day, and only if something is waiting."""
    today = time.strftime("%Y-%m-%d")
    con = db.connect()
    already = con.execute(
        "SELECT 1 FROM nudges WHERE profile_id=? AND kind='review' "
        "AND date(created_at,'unixepoch','localtime')=?", (profile, today)).fetchone()
    con.close()
    if already and not force:
        return {"sent": 0, "reason": "already nudged today"}
    n = due_summary(profile)
    if not n["total"]:
        return {"sent": 0, "reason": "nothing due", "counts": n}
    bits = []
    if n["new"]:
        bits.append(f"{n['new']} new word" + ("s" if n["new"] != 1 else ""))
    if n["due"]:
        bits.append(f"{n['due']} to review")
    res = push_send(profile, f"{n['total']} waiting in Trunk", ", ".join(bits) + ".")
    con = db.connect()
    con.execute("INSERT INTO nudges(profile_id,kind,payload,created_at,sent_at) "
                "VALUES(?,?,?,?,?)",
                (profile, "review", json.dumps(n), int(time.time()),
                 int(time.time()) if res.get("sent") else None))
    con.commit()
    con.close()
    return {**res, "counts": n}


def nudge_loop():
    """Wake every ten minutes; fire once, in the evening, not in quiet hours."""
    while True:
        try:
            hour = time.localtime().tm_hour
            if hour == NUDGE_HOUR:
                con = db.connect()
                profiles = [r["id"] for r in con.execute("SELECT id FROM profiles")]
                con.close()
                for prof in profiles:
                    nudge_once(prof)
        except Exception:                          # noqa: BLE001 — a nudge must never kill the app
            traceback.print_exc()
        time.sleep(600)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8790)
    ap.add_argument("--host", default="0.0.0.0")
    args = ap.parse_args()
    db.init()
    # any tool that registers a source kind must find the table already able to hold
    # it; doing this once at boot means the check is never the caller's problem
    con = db.connect()
    drive.migrate(con)
    con.commit()
    if sources.ensure_source_kinds(con):
        print("sources table rebuilt to allow the 'media' kind", flush=True)
    con.close()
    threading.Thread(target=nudge_loop, daemon=True).start()
    db.init().close()          # first run: schema, a profile, the word list
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"Trunk on http://{args.host}:{args.port}  db={db.DB_PATH}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
