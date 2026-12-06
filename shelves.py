"""Shelves.

An item belongs to a shelf: the folder it sits in, or — for anything the web brought
in — the source it came from.

A folder whose name is a plain category (Music, Movies, Videos, Audio, Books,
Podcasts, Downloads) is not a shelf. Files directly inside one are singles, each a
shelf of its own; folders inside one are shelves. A folder named after a numbered
part (Module 4, Chapter 12, Disc 2) is a section of its parent shelf, not a shelf.

Nothing here touches the drive. It reads item rows and works out where they belong.
"""
from __future__ import annotations

import os
import posixpath
import re

# The profile these helpers read when the caller does not name one.
PROFILE = os.environ.get("TRUNK_PROFILE", "me")

FINISHED_MS = 30_000          # within 30s of the end counts as finished, same as drive.py
WPM = 220.0                   # plain reading speed, same as the UI
DONE_PCT = 0.95               # text is finished at 95%
WEB_TYPES = {"youtube", "articles", "pdfs"}   # a channel is a timeline, not a folder

CATCH_ALL = {"music", "movies", "videos", "audio", "books", "podcasts", "downloads"}
ROOT_FOLDERS = {"", "/", ".", "media"}

# A book that sits beside its own audiobook is a reading copy of the shelf, not a
# lesson. Counting it adds its reading time to the audio's and makes the shelf look
# half again as long as it is.
COMPANION_KINDS = {"epub", "pdf"}
PLAYABLE_KINDS = {"audio", "video"}

SECTION_RE = re.compile(r"^\s*(?:module|part|chapter|section|disc|cd|season|volume)\s*(\d+)", re.I)
DATE_RE = re.compile(r"(?:[\s_\-–—]+)(?:\d{1,2}[-_/.]\d{1,2}[-_/.]\d{2,4}|\d{4}[-_/.]\d{1,2}[-_/.]\d{1,2})\s*$")

WEB_TYPE = {"youtube_channel": "youtube", "feed": "articles", "pdf": "pdfs",
            "book": "articles", "media": "series"}

SQL = """
SELECT i.id, i.kind, i.title, i.path, i.source_id, i.duration_s, i.words, i.thumb,
       i.author, i.url, i.published, i.added_at,
       s.name AS source_name, s.kind AS source_kind,
       p.position_ms, p.position_pct, p.updated_at AS p_updated,
       ip.pct AS ip_pct, ip.status AS ip_status, ip.last_touched AS ip_touched,
       (SELECT COUNT(*) FROM cards c
         WHERE c.item_id = i.id AND c.retired_at IS NULL) AS cards,
       (SELECT COUNT(*) FROM cards c
         WHERE c.item_id = i.id AND c.retired_at IS NULL AND c.status = 'active') AS kept
  FROM items i
  LEFT JOIN sources s       ON s.id = i.source_id
  LEFT JOIN progress p      ON p.item_id = i.id AND p.profile_id = ?
  LEFT JOIN item_progress ip ON ip.item_id = i.id AND ip.profile_id = ?
 WHERE i.binned_at IS NULL
"""


# ---------- names ----------

def strip_date(name):
    """'Devine Invocation guide 14-3-24' -> 'Devine Invocation guide'."""
    text = (name or "").strip()
    return DATE_RE.sub("", text).strip(" -–—_·") or text


def _natural(text):
    return [int(part) if part.isdigit() else part.casefold()
            for part in re.split(r"(\d+)", text or "")]


def _fold(text):
    return " ".join((text or "").casefold().split())


def _source_title(name):
    """'Alex Hormozi — YouTube' -> 'Alex Hormozi'. The type label says the rest.

    Only the type-ish tail is dropped: a channel, 'PDFs', or a hostname. Anything
    else after the dash is part of the name.
    """
    text = (name or "").strip()
    head, _, tail = text.rpartition(" — ")
    if head and (tail.casefold() in ("youtube", "pdfs", "feed", "articles", "blog")
                 or "." in tail):
        return head.strip()
    return text or "source"


def _stem(path):
    return strip_date(posixpath.splitext(posixpath.basename(path or ""))[0])


# ---------- where an item belongs ----------

def _single(item):
    return {"key": "item:%d" % item["id"], "title": strip_date(item["title"]),
            "type": "single", "section": None, "folder": None}


def is_companion(item, shelf_items):
    """True for a book that is the reading copy of a shelf's audio or video.

    An EPUB/PDF alone on its shelf is an ordinary item. Beside the audiobook of the
    same book it is the same text twice, so it must not count as a second lesson.
    """
    if (item.get("kind") or "").casefold() not in COMPANION_KINDS:
        return False
    return any((it.get("kind") or "").casefold() in PLAYABLE_KINDS
               for it in (shelf_items or ()))


def classify(item):
    """Return the shelf an item row belongs to: key, title, type, section, folder."""
    path = (item.get("path") or "").strip()
    if not path:                                        # the web brought this one in
        return {"key": "source:%s" % item.get("source_id"),
                "title": _source_title(item.get("source_name")),
                "type": WEB_TYPE.get(item.get("source_kind"), "series"),
                "section": None, "folder": None}
    folder = posixpath.dirname(path).strip("/")
    name = posixpath.basename(folder)
    if folder in ROOT_FOLDERS or name.casefold() in CATCH_ALL:
        return _single(item)
    match = SECTION_RE.match(name)
    if match:
        parent = posixpath.dirname(folder).strip("/")
        pname = posixpath.basename(parent)
        if parent and parent not in ROOT_FOLDERS and pname.casefold() not in CATCH_ALL:
            return {"key": "dir:" + parent, "title": strip_date(pname),
                    "type": "series", "section": strip_date(name), "folder": parent}
    return {"key": "dir:" + folder, "title": strip_date(name),
            "type": "series", "section": None, "folder": folder}


# ---------- how far through an item ----------

def _pct(row):
    for value in (row.get("ip_pct"), row.get("position_pct")):
        if value is None:
            continue
        value = float(value)
        return value / 100.0 if value > 1.0 else value
    return 0.0


def progress_of(row):
    """'done', 'partial' or 'new', plus minutes and minutes left."""
    duration_s = row.get("duration_s") or 0
    words = row.get("words") or 0
    minutes = duration_s / 60.0 if duration_s else (words / WPM if words else 0.0)
    pos_ms = row.get("position_ms")
    pct = _pct(row)
    # a book keeps its place in progress.position_pct, not in item_progress: that still counts
    touched = (row.get("ip_status") or pos_ms is not None
               or row.get("ip_pct") is not None or row.get("position_pct") is not None)
    done = False
    if (row.get("ip_status") or "").lower() in ("finished", "done", "complete"):
        done = True
    elif duration_s and pos_ms is not None:
        done = pos_ms >= duration_s * 1000 - FINISHED_MS
    elif not duration_s and pct >= DONE_PCT:
        done = True
    if done:
        return "done", minutes, 0.0
    if not touched:
        return "new", minutes, minutes
    if duration_s and pos_ms is not None:
        left = max(0.0, (duration_s * 1000 - pos_ms) / 60000.0)
    else:
        left = max(0.0, (1.0 - pct) * minutes)
    return "partial", minutes, left


# ---------- building ----------

def _row_to_item(row, profile):
    item = {k: row[k] for k in row.keys()}
    item["state"], item["minutes"], item["minutes_left"] = progress_of(item)
    item["display_title"] = strip_date(item.get("title"))
    item["last_touched"] = item.get("p_updated") or item.get("ip_touched")
    return item


def _order(item, section):
    stem = _stem(item.get("path"))
    if section and _fold(stem).startswith(_fold(section)):
        return (0, _natural(stem))
    return (1, _natural(stem))


def _sections(items):
    """Group a shelf's items into listenable parts, in order."""
    groups = {}
    for item in items:
        groups.setdefault(item.get("section"), []).append(item)
    out = []
    ordered = sorted(groups, key=lambda name: (name is None, _natural(name) if name else []))
    for name in ordered:
        rows = groups[name]
        if name:
            rows.sort(key=lambda it: _order(it, name))
            subtitle = ""
            first = rows[0]
            if _fold(first["display_title"]).startswith(_fold(name)):
                subtitle = first["display_title"][len(name):].strip(" -–—:·")
            if not subtitle:
                subtitle = first["display_title"]
            out.append({"name": name, "subtitle": subtitle, "items": rows})
        else:
            rows.sort(key=lambda it: _order(it, None))       # '01 …', '02 …' as named
            out.append({"name": None, "subtitle": "", "items": rows})
    return out


def _finish(shelf):
    items = shelf["items"]
    for it in items:
        it["companion"] = is_companion(it, items)
    counted = [it for it in items if not it["companion"]]
    book = next((it for it in items if it["companion"]), None)
    shelf["n"] = len(counted)
    shelf["done"] = sum(1 for it in counted if it["state"] == "done")
    shelf["partial"] = sum(1 for it in counted if it["state"] == "partial")
    shelf["minutes"] = sum(it["minutes"] for it in counted)
    shelf["minutes_left"] = sum(it["minutes_left"] for it in counted)
    # cards are cards, wherever they came from — a reading copy earns them too
    shelf["cards"] = sum(it.get("cards") or 0 for it in items)
    shelf["kept"] = sum(it.get("kept") or 0 for it in items)
    shelf["kinds"] = sorted({it["kind"] for it in items})
    shelf["last_touched"] = max([it["last_touched"] for it in items if it.get("last_touched")],
                                default=None)
    thumb = next((it.get("thumb") for it in items if it.get("thumb")), None)
    shelf["thumb"] = thumb or next((it.get("thumb") for it in items if True), None)
    shelf["book"] = book
    shelf["book_id"] = book["id"] if book else None
    # next: a part-finished item, else the first new one after the furthest done.
    # A reading copy is never what you continue with — the audio is.
    flat = [it for sec in shelf["sections"] for it in sec["items"] if not it["companion"]]
    part = [it for it in flat if it["state"] == "partial"]
    if part:
        shelf["next"] = part[0]
    else:
        last_done = max([i for i, it in enumerate(flat) if it["state"] == "done"], default=-1)
        shelf["next"] = next((it for it in flat[last_done + 1:] if it["state"] == "new"), None)
    shelf["index"] = {it["id"]: i for i, it in enumerate(flat)}
    shelf["flat"] = flat
    # What the Library calls "in progress" has to be the same rows as Where you left off,
    # or a shelf says "0 in progress" while showing something part-way through. A companion
    # book is not in `flat` (it is never the item you continue with), so it is counted here.
    shelf["progress_n"] = len(part) + (1 if book_started(book) else 0)


def snapshot(con, profile=PROFILE):
    """Every shelf, and where each item sits in one."""
    shelves = {}
    for row in con.execute(SQL, (profile, profile)):
        item = _row_to_item(row, profile)
        where = classify(item)
        item["section"] = where["section"]
        shelf = shelves.get(where["key"])
        if shelf is None:
            shelf = shelves[where["key"]] = {"key": where["key"], "title": where["title"],
                                             "type": where["type"], "folder": where["folder"],
                                             "items": []}
        shelf["items"].append(item)
    for shelf in shelves.values():
        shelf["sections"] = _sections(shelf["items"])
        if shelf["type"] in WEB_TYPES:
            # a channel is a timeline: newest first, whatever the folder rules say
            for sec in shelf["sections"]:
                sec["items"].sort(key=lambda it: -(it.get("published")
                                                   or it.get("added_at") or 0))
        _finish(shelf)
    ordered = sorted(shelves.values(),
                     key=lambda s: (s["last_touched"] is None,
                                    _neg_time(s["last_touched"]), _natural(s["title"])))
    of_item = {}
    for shelf in ordered:
        for pos, item in enumerate(shelf["flat"]):
            of_item[item["id"]] = {"key": shelf["key"], "title": shelf["title"],
                                   "section": item.get("section"),
                                   "index": pos, "count": len(shelf["flat"]),
                                   "state": item["state"]}
        book = shelf.get("book")
        if book:                        # on the shelf, but not one of its lessons
            of_item[book["id"]] = {"key": shelf["key"], "title": shelf["title"],
                                   "section": None, "index": None,
                                   "count": len(shelf["flat"]), "state": book["state"]}
    return {"shelves": ordered, "of_item": of_item}


def _neg_time(value):
    """Newest first, as a sort key that works on ISO strings."""
    return "".join(chr(0x10FFFF - ord(c)) for c in str(value or ""))


# ---------- read side ----------

def list_shelves(con, profile=PROFILE, q=None):
    snap = snapshot(con, profile)
    shelves = snap["shelves"]
    if q:
        needle = q.casefold()
        shelves = [s for s in shelves if needle in (s["title"] or "").casefold()]
    return [_public(shelf) for shelf in shelves]


def book_started(book):
    """A reading copy is part-way through when it has been opened and is not finished.

    The audio decides whether the shelf is done; the book only decides whether it belongs
    in Where you left off."""
    return bool(book) and book.get("state") != "done" and _pct(book) > 0


def in_progress(con, profile=PROFILE):
    """Every item that has been started and not finished, newest first.

    This is the top of the Library: what you were in the middle of, where you
    stopped, and how much is left. Nothing else belongs there."""
    snap = snapshot(con, profile)
    rows = []
    for shelf in snap["shelves"]:
        for item in shelf["flat"]:
            if item["state"] != "partial" or item.get("companion"):
                continue
            row = _item_public(item)
            row["shelf_key"] = shelf["key"]
            row["shelf_title"] = shelf["title"]
            row["source_name"] = item.get("source_name")
            row["thumb"] = item.get("thumb")
            row["of"] = len(shelf["flat"])
            row["at"] = (shelf["index"].get(item["id"], 0) + 1)
            if item.get("position_ms") is not None:
                started = item["position_ms"] / 60000.0
            else:                                   # a book: the page number, not a clock
                started = item["minutes"] * (item.get("position_pct") or 0)
            row["left_minutes"] = max(0, round(item["minutes"] - started))
            rows.append(row)
        # the reading copy: you opened it, you did not finish it. It has no place in the
        # running order, so no "item n of m" — just how far in and how much is left.
        book = shelf.get("book")
        if book_started(book):
            row = _item_public(book)
            row["shelf_key"] = shelf["key"]
            row["shelf_title"] = shelf["title"]
            row["source_name"] = book.get("source_name")
            row["thumb"] = book.get("thumb")
            row["of"] = None
            row["at"] = None
            row["left_minutes"] = max(0, round(book["minutes"] * (1 - _pct(book))))
            rows.append(row)
    rows.sort(key=lambda r: r.get("last_touched") or "", reverse=True)
    return rows


def _public(shelf):
    nxt = shelf.get("next")
    return {"key": shelf["key"], "title": shelf["title"], "type": shelf["type"],
            "items": shelf["n"], "done": shelf["done"], "partial": shelf["partial"],
            "progress_n": shelf.get("progress_n", shelf["partial"]),
            "minutes": round(shelf["minutes"]), "minutes_left": round(shelf["minutes_left"]),
            "cards": shelf["cards"], "kept": shelf["kept"], "kinds": shelf["kinds"],
            "sections": len([s for s in shelf["sections"] if s["name"]]),
            "thumb": shelf.get("thumb"),
            "last_touched": shelf.get("last_touched"),
            "book_id": shelf.get("book_id"),
            "next": _item_public(nxt) if nxt else None}


def _item_public(item):
    pct = _pct(item)          # a book keeps its place in item_progress, not progress
    return {"id": item["id"], "kind": item["kind"], "title": item["display_title"],
            "duration_s": item.get("duration_s") or 0, "words": item.get("words") or 0,
            "state": item["state"], "minutes": round(item["minutes"]),
            "pct": round(100.0 * pct, 1) if pct else None,
            "locator": item.get("locator"),
            "position_ms": item.get("position_ms"),
            "section": item.get("section"),
            "companion": bool(item.get("companion")),
            "cards": item.get("cards") or 0}


def get_shelf(con, profile, key):
    snap = snapshot(con, profile)
    for shelf in snap["shelves"]:
        if shelf["key"] != key:
            continue
        data = _public(shelf)
        data["sections_detail"] = [
            {"name": sec["name"], "subtitle": sec["subtitle"],
             "items": [_item_public(it) for it in sec["items"] if not it.get("companion")]}
            for sec in shelf["sections"]]
        book = shelf.get("book")
        data["book"] = _item_public(book) if book else None
        return data
    return None


def item_shelf(con, profile, item_id):
    """Where one item sits, with the ids either side of it."""
    snap = snapshot(con, profile)
    where = snap["of_item"].get(item_id)
    if not where:
        return None
    shelf = next(s for s in snap["shelves"] if s["key"] == where["key"])
    flat = shelf["flat"]
    i = shelf["index"].get(item_id)
    if i is None:               # the reading copy: it sits on the shelf, not in the order
        return {"key": shelf["key"], "title": shelf["title"], "section": None,
                "index": None, "count": len(flat), "prev_id": None,
                "next_id": flat[0]["id"] if flat else None,
                "prev_title": None,
                "next_title": flat[0]["display_title"] if flat else None}
    return {"key": shelf["key"], "title": shelf["title"], "section": where["section"],
            "index": i + 1, "count": len(flat),
            "prev_id": flat[i - 1]["id"] if i > 0 else None,
            "next_id": flat[i + 1]["id"] if i + 1 < len(flat) else None,
            "prev_title": flat[i - 1]["display_title"] if i > 0 else None,
            "next_title": flat[i + 1]["display_title"] if i + 1 < len(flat) else None}


def labels(con, profile=PROFILE):
    """item id -> {shelf, shelf_key, section} for annotating lists and cards."""
    snap = snapshot(con, profile)
    return snap["of_item"]
