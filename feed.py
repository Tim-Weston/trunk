"""The card feed — one ranked stream instead of a triage pile.

The model has already decided whether a card is worth reading (tools/score_cards.py
writes `score` and `score_reason`). This module decides *which* of the good ones
comes next for one person, and it decides it from what they actually did: what they
played, what they saved, what they hid, and what they looked at for more than a
moment. Nothing here asks a question or waits for a decision — saving, hiding and
regenerating are all optional moves a person can make, never steps they owe.

Ranking (points, highest first):

    +5  recap: the card's own item was played or read in the last 48h and the
        passage is behind the saved position — you just heard this
    +4  saved by this profile and due again
    +3  its shelf was touched in the last 14 days
    +2  same shelf or same source as a saved card (at most +4)
    +    (score - 6) * 0.5 — the model's judgement, as a tie-breaker
    -1  per hide on this card's item, shelf or source in the last 60 days, max -3
    +1  a source opened or read for more than 8 s on that shelf in the last 30 days

Ties fall to newer. Every 5th card comes from a shelf this profile has never
touched, if one has anything good, so the feed cannot close in on itself.
"""
from __future__ import annotations

import json
import re
import sqlite3
import time

import db
import shelves

SEEN_DAYS = 30
RECAP_HOURS = 48
TOUCH_DAYS = 14
HIDE_DAYS = 60
DWELL_MS = 8000          # reading, not scrolling past
MAX_PER_ITEM = 3         # in a row
SOURCE_MAX_ITEMS = 12    # a "source" bigger than this is a channel, not a work
EVERY_NTH_NEW = 5
MIN_SCORE_FALLBACK = 6


def _now() -> int:
    return int(time.time())


# ------------------------------------------------------------------- signals

def _due(con, profile: str) -> dict[int, dict]:
    rows = con.execute("""
        SELECT subject_id, interval_s, next_due FROM reviews r
         WHERE profile_id=? AND subject_kind='card'
           AND reviewed_at=(SELECT MAX(reviewed_at) FROM reviews
                             WHERE profile_id=r.profile_id AND subject_kind='card'
                               AND subject_id=r.subject_id)""", (profile,))
    return {r["subject_id"]: dict(r) for r in rows}


def _saves(con, profile: str) -> dict[int, int]:
    return {r["card_id"]: r["at"] for r in con.execute(
        "SELECT card_id, at FROM card_marks WHERE profile_id=? AND mark IN ('save','love')",
        (profile,))}


def _hides(con, profile: str) -> list[dict]:
    return [dict(r) for r in con.execute(
        "SELECT c.id, c.item_id, m.at FROM card_marks m JOIN cards c ON c.id=m.card_id"
        " WHERE m.profile_id=? AND m.mark='hide'", (profile,))]


def _seen(con, profile: str) -> dict[int, dict]:
    return {r["card_id"]: dict(r) for r in con.execute(
        "SELECT card_id, seen_at, dwell_ms FROM card_seen WHERE profile_id=?", (profile,))}


def _progress(con, profile: str) -> dict[int, dict]:
    return {r["item_id"]: dict(r) for r in con.execute(
        "SELECT item_id, position_ms, position_pct, locator, updated_at FROM progress"
        " WHERE profile_id=?", (profile,))}


def _read_frac(row, t_start_ms, locator) -> bool:
    """Is the card's passage behind the saved position?"""
    if not row:
        return False
    if row.get("position_ms") is not None and t_start_ms is not None:
        return t_start_ms <= row["position_ms"]
    pct = row.get("position_pct")
    if pct:
        mine = re.search(r"(\d+)$", str(locator or ""))
        theirs = re.search(r"(\d+)", str(row.get("locator") or ""))
        if mine and theirs:
            # both are paragraph numbers on the same book: compare like with like
            try:
                return int(mine.group(1)) <= int(theirs.group(1))
            except ValueError:
                pass
        return pct >= 0.02
    return False


# -------------------------------------------------------------------- pieces

def _labels(con, profile: str) -> dict:
    """shelves.labels keyed by item id as text — how the feed looks it up.

    labels() keys are whatever JSON made them, ints on this database; a string
    lookup against int keys silently finds nothing, which quietly turns off every
    shelf signal: nothing counts as touched, nothing is ever new, no shelf chip.
    """
    return {str(k): v for k, v in shelves.labels(con, profile).items()}


def _card_row(con, profile: str | None = None) -> str:
    return """SELECT c.id, c.item_id, c.claim, c.why, c.how, c.quote, c.kind, c.locator,
                     c.t_start_ms, c.confidence, c.created_at, c.score, c.score_reason,
                     c.dup_of, i.title AS item_title, i.kind AS item_kind,
                     i.source_id, i.author, i.body IS NOT NULL AS has_body,
                     i.binned_at, c.retired_at
                FROM cards c JOIN items i ON i.id=c.item_id
               WHERE c.retired_at IS NULL AND i.binned_at IS NULL"""


def _decorate(rows: list[dict], lab: dict, prof: dict, saves: dict, due: dict,
              seen: dict) -> list[dict]:
    out = []
    for r in rows:
        d = dict(r)
        info = lab.get(str(d["item_id"])) or {}
        d["shelf"] = info.get("title")
        d["shelf_key"] = info.get("key")
        d["section"] = info.get("section")
        d["saved"] = d["id"] in saves
        rv = due.get(d["id"])
        d["due"] = bool(rv and rv["next_due"] <= _now())
        s = seen.get(d["id"])
        d["seen_at"] = s["seen_at"] if s else None
        out.append(d)
    return out


def eligible(con, profile: str = db.DEFAULT_PROFILE, limit: int | None = None,
             exclude: set[int] | None = None) -> list[dict]:
    """Every card this profile is allowed to see, ranked. The feed's one source."""
    min_score = db.card_min_score(con)
    exclude = exclude or set()
    saves, due, seen, prog = _saves(con, profile), _due(con, profile), _seen(con, profile), _progress(con, profile)
    hides = _hides(con, profile)
    lab = _labels(con, profile)
    now = _now()

    rows = [dict(r) for r in con.execute(
        _card_row(con, profile) + " AND c.dup_of IS NULL"
        " AND (c.score IS NULL OR c.score >= ?) ORDER BY c.score DESC, c.created_at DESC",
        (min_score,))]
    rows = _decorate(rows, lab, prog, saves, due, seen)

    # shelf / source of every save, and the shelves this profile has actually used
    saved_shelves = {r["shelf_key"] for r in rows if r["saved"] and r["shelf_key"]}
    # A channel with 500 videos is not "the same source" in any useful sense: saving one
    # card from it would lift its whole catalogue above a card scored 9. Only a source
    # small enough to be one work — a book, a site, a PDF — earns the source bonus.
    counts = {r[0]: r[1] for r in con.execute(
        "SELECT source_id, COUNT(*) FROM items WHERE binned_at IS NULL AND source_id IS NOT NULL"
        " GROUP BY source_id")}
    saved_sources = {r["source_id"] for r in rows if r["saved"] and r["source_id"]
                     and counts.get(r["source_id"], 999) <= SOURCE_MAX_ITEMS}
    # A shelf counts as used if something on it was played in the last fortnight, or a
    # card from it was read for more than a moment. "Ever" is what "never touched" means.
    touched, touched_sources, ever = set(), set(), set()
    for iid, p in prog.items():
        info = lab.get(str(iid)) or {}
        if not info.get("key"):      # unlabelled item: not a shelf, and not "None"
            continue
        ever.add(info["key"])
        if p["updated_at"] and now - p["updated_at"] < TOUCH_DAYS * 86400:
            touched.add(info["key"])
            if info.get("source_id"):
                touched_sources.add(info["source_id"])
    for row in con.execute("SELECT c.item_id, i.source_id FROM card_seen s"
                           " JOIN cards c ON c.id=s.card_id JOIN items i ON i.id=c.item_id"
                           " WHERE s.profile_id=? AND (s.dwell_ms>=? OR s.opened=1) AND s.seen_at>?",
                           (profile, DWELL_MS, now - 30 * 86400)):
        info = lab.get(str(row["item_id"])) or {}
        if not info.get("key"):
            continue
        touched.add(info["key"])
        if row["source_id"]:
            touched_sources.add(row["source_id"])
        ever.add(info["key"])

    # hides, grouped, with their window
    hidden_ids = set()          # hidden means gone, not demoted: only unhiding brings it back
    hide_item, hide_shelf, hide_source = {}, {}, {}
    for h in hides:
        if now - h["at"] > HIDE_DAYS * 86400:
            continue
        info = lab.get(str(h["item_id"])) or {}
        hidden_ids.add(h["id"])
        hide_item[h["item_id"]] = hide_item.get(h["item_id"], 0) + 1
        if info.get("key"):
            hide_shelf[info["key"]] = hide_shelf.get(info["key"], 0) + 1
        if info.get("source_id"):
            hide_source[info["source_id"]] = hide_source.get(info["source_id"], 0) + 1

    ranked = []
    for r in rows:
        if r["id"] in exclude or r["id"] in hidden_ids:
            continue
        # already shown recently — unless it is saved and has come due again
        if r["seen_at"] and now - r["seen_at"] < SEEN_DAYS * 86400 and not (r["saved"] and r["due"]):
            continue
        if r["dup_of"]:
            continue
        p = prog.get(r["item_id"])
        recap = bool(p and p["updated_at"] and now - p["updated_at"] < RECAP_HOURS * 3600
                     and _read_frac(p, r["t_start_ms"], r["locator"]))
        pts = 0.0
        if recap:
            pts += 5
        if r["saved"] and r["due"]:
            pts += 4
        if r["shelf_key"] and r["shelf_key"] in touched:
            pts += 3
        alike = (1 if r["shelf_key"] and r["shelf_key"] in saved_shelves else 0) + \
                (1 if r["source_id"] in saved_sources else 0)
        pts += alike * 2
        pts += ((r["score"] if r["score"] is not None else min_score) - 6) * 0.5
        pen = hide_item.get(r["item_id"], 0) + hide_shelf.get(r["shelf_key"], 0) \
            + hide_source.get(r["source_id"], 0)
        pts -= min(3, pen)
        if r["source_id"] and r["source_id"] in touched_sources:
            pts += 1
        r["_pts"] = pts
        r["_recap"] = recap
        r["_untouched"] = bool(r["shelf_key"]) and r["shelf_key"] not in ever
        r["reason_chip"] = ("Just heard" if recap else
                            "Due again" if (r["saved"] and r["due"]) else
                            "Like ones you saved" if alike else
                            "Your shelf" if r["shelf_key"] and r["shelf_key"] in touched else
                            "Something new")
        ranked.append(r)

    ranked.sort(key=lambda x: (-x["_pts"], -(x["score"] or 0), -(x["created_at"] or 0)))
    if limit:
        return ranked[:limit]
    return ranked


def feed(con, profile: str = db.DEFAULT_PROFILE, limit: int = 20, exclude: set[int] | None = None,
         saved: bool = False) -> dict:
    """A page of the feed, mixed so it does not read as one book's margin notes."""
    min_score = db.card_min_score(con)
    if saved:
        saves, due, seen, prog = _saves(con, profile), _due(con, profile), _seen(con, profile), _progress(con, profile)
        lab = _labels(con, profile)
        rows = [dict(r) for r in con.execute(
            _card_row(con, profile) + " AND c.dup_of IS NULL ORDER BY c.created_at DESC")]
        rows = _decorate(rows, lab, prog, saves, due, seen)
        rows = [r for r in rows if r["saved"]]
        rows.sort(key=lambda r: -(saves.get(r["id"]) or 0))
        return {"cards": [_public(r) for r in rows[:limit]], "more": len(rows) > limit,
                "saved": True, "min_score": min_score, "total": len(rows),
                "hidden": _hidden_count(con, profile, min_score)}

    ranked = eligible(con, profile, exclude=exclude)
    picked, rest = [], list(ranked)
    # "the best card from a shelf never touched": best by score, then by rank
    unt = sorted((r for r in rest if r["_untouched"]),
                 key=lambda r: (-(r["score"] or 0), -r["_pts"]))
    taken = set()
    run_item, run_len = None, 0
    while rest and len(picked) < limit:
        want_new = (len(picked) + 1) % EVERY_NTH_NEW == 0
        cand = None
        if want_new:
            for r in unt:
                if r["id"] in taken:
                    continue
                if r["item_id"] == run_item and run_len >= MAX_PER_ITEM:
                    continue
                cand = r
                break
            if cand is None:      # a new shelf exists but not one that fits here
                cand = next((r for r in unt if r["id"] not in taken), None)
        if cand is None:
            for r in rest:
                if r["item_id"] == run_item and run_len >= MAX_PER_ITEM:
                    continue
                cand = r
                break
            if cand is None:                      # every remaining card is a run of one item
                cand = rest[0]
        rest.remove(cand)
        taken.add(cand["id"])
        picked.append(cand)
        if cand["item_id"] == run_item:
            run_len += 1
        else:
            run_item, run_len = cand["item_id"], 1
    return {"cards": [_public(r) for r in picked], "more": len(rest) > 0 and len(picked) >= limit,
            "saved": False, "min_score": min_score,
            "considered": len(ranked), "hidden": _hidden_count(con, profile, min_score)}


def _public(r: dict) -> dict:
    keep = ("id", "item_id", "claim", "why", "how", "quote", "kind", "locator", "t_start_ms",
            "score", "score_reason", "item_title", "item_kind", "author", "shelf", "shelf_key",
            "section", "saved", "due", "seen_at", "reason_chip")
    out = {k: r.get(k) for k in keep}
    return out


# --------------------------------------------------------------------- marks

def mark(con, profile: str, card_id: int, what: str) -> dict:
    """save / unsave / love / hide / unhide / show. Returns the card's new state.

    "show" is what "Show it after all" sends: the AI judged the card not worth
    showing, or it was merged into a duplicate. Nothing is deleted either way.
    An AI-hidden card is raised to the threshold with the reason "kept by hand";
    a duplicate has its dup_of cleared.
    """
    card = con.execute("SELECT id, claim FROM cards WHERE id=? AND retired_at IS NULL",
                       (card_id,)).fetchone()
    if not card:
        return {"ok": False, "error": "no such card"}
    now = _now()
    if what in ("save", "love"):
        con.execute("INSERT OR IGNORE INTO card_marks(profile_id, card_id, mark, at) VALUES(?,?,?,?)",
                    (profile, card_id, what, now))
        # A save is a promise to see it again: put it on the spaced ladder at one
        # day. The ladder then moves it to 4, 10 and 30 days as it is re-read.
        if (what == "save" and not con.execute(
                "SELECT 1 FROM reviews WHERE profile_id=? AND subject_kind='card' AND subject_id=?",
                (profile, card_id)).fetchone()):
            con.execute("""INSERT INTO reviews(profile_id,subject_kind,subject_id,dir,grade,
                             reviewed_at,next_due,interval_s,seen_count)
                           VALUES(?, 'card', ?, NULL, 0, ?, ?, 86400, 1)""",
                        (profile, card_id, now, now + 86400))
        con.execute("DELETE FROM card_marks WHERE profile_id=? AND card_id=? AND mark='hide'",
                    (profile, card_id))
    elif what in ("unsave", "unlove"):
        con.execute("DELETE FROM card_marks WHERE profile_id=? AND card_id=? AND mark IN ('save','love')",
                    (profile, card_id))
        con.execute("DELETE FROM reviews WHERE profile_id=? AND subject_kind='card' AND subject_id=?",
                    (profile, card_id))
    elif what == "hide":
        con.execute("INSERT OR IGNORE INTO card_marks(profile_id, card_id, mark, at) VALUES(?,?,?,?)",
                    (profile, card_id, "hide", now))
        con.commit()
        return {"ok": True, "id": card_id, "saved": False, "hidden": True}
    elif what == "unhide":
        con.execute("DELETE FROM card_marks WHERE profile_id=? AND card_id=? AND mark='hide'",
                    (profile, card_id))
        con.commit()
        return {"ok": True, "id": card_id, "saved": False, "hidden": False}
    elif what == "show":
        min_score = db.card_min_score(con)
        con.execute("UPDATE cards SET dup_of=NULL WHERE id=? AND dup_of IS NOT NULL", (card_id,))
        con.execute("UPDATE cards SET score=?, score_reason='kept by hand'"
                    " WHERE id=? AND score IS NOT NULL AND score < ?",
                    (min_score, card_id, min_score))
        con.commit()
        return {"ok": True, "id": card_id, "saved": False, "hidden": False}
    else:
        return {"ok": False, "error": f"unknown mark {what}"}
    con.commit()
    saved = bool(con.execute("SELECT 1 FROM card_marks WHERE profile_id=? AND card_id=?"
                             " AND mark IN ('save','love')", (profile, card_id)).fetchone())
    due = con.execute("SELECT next_due FROM reviews WHERE profile_id=? AND subject_kind='card'"
                      " AND subject_id=? ORDER BY reviewed_at DESC LIMIT 1",
                      (profile, card_id)).fetchone()
    return {"ok": True, "id": card_id, "saved": saved,
            "next_due": due["next_due"] if due else None}


def seen(con, profile: str, items: list[dict]) -> dict:
    """Record what was actually on screen. A due saved card moves up one rung."""
    now = _now()
    n = 0
    saves = _saves(con, profile)
    due = _due(con, profile)
    for e in items:
        if e.get("id") is None:
            continue
        try:
            cid = int(e["id"])
        except (TypeError, ValueError):
            continue
        dwell = max(0, min(600_000, int(e.get("dwell_ms") or 0)))
        opened = 1 if e.get("opened") else 0
        con.execute("""INSERT INTO card_seen(profile_id, card_id, seen_at, dwell_ms, opened)
                       VALUES(?,?,?,?,?)
                       ON CONFLICT(profile_id, card_id) DO UPDATE SET
                         seen_at=excluded.seen_at, dwell_ms=MAX(card_seen.dwell_ms, excluded.dwell_ms),
                         opened=MAX(card_seen.opened, excluded.opened)""",
                    (profile, cid, now, dwell, opened))
        n += 1
        rv = due.get(cid)
        if cid in saves and rv and rv["next_due"] <= now:
            # read it again and it earns a longer rest, one rung at a time
            grade = 1 if rv["interval_s"] <= 86400 else 2 if rv["interval_s"] <= 4 * 86400 \
                else 3
            db.record_review(con, profile, "card", cid, grade, None)
    con.commit()
    return {"ok": True, "seen": n}


def _hidden_count(con, profile: str, min_score: int) -> int:
    a = con.execute("SELECT COUNT(*) FROM cards c JOIN items i ON i.id=c.item_id"
                    " WHERE c.retired_at IS NULL AND i.binned_at IS NULL"
                    " AND (c.dup_of IS NOT NULL OR (c.score IS NOT NULL AND c.score < ?))",
                    (min_score,)).fetchone()[0]
    b = con.execute("SELECT COUNT(*) FROM card_marks m JOIN cards c ON c.id=m.card_id"
                    " JOIN items i ON i.id=c.item_id WHERE m.profile_id=? AND m.mark='hide'"
                    " AND c.retired_at IS NULL AND i.binned_at IS NULL", (profile,)).fetchone()[0]
    return a + b


def hidden(con, profile: str = db.DEFAULT_PROFILE, limit: int = 200) -> dict:
    """What the feed is not showing, and why. Nothing is deleted; all of it is reversible."""
    min_score = db.card_min_score(con)
    lab = _labels(con, profile)
    ai = [dict(r) for r in con.execute(
        _card_row(con, profile) + " AND (c.dup_of IS NOT NULL OR (c.score IS NOT NULL AND c.score < ?))"
        " ORDER BY c.score ASC, c.id", (min_score,))]
    yours = [dict(r) for r in con.execute(
        _card_row(con, profile) + " AND c.id IN (SELECT card_id FROM card_marks"
        " WHERE profile_id=? AND mark='hide') ORDER BY c.id", (profile,))]
    for r in ai:
        r["hidden_by"] = "ai"
        r["why"] = ("duplicate of card " + str(r["dup_of"])) if r["dup_of"] else \
            (r["score_reason"] or f"scored {r['score']}")
    for r in yours:
        r["hidden_by"] = "you"
        r["why"] = "hidden by you"
    out = []
    for r in yours + ai:
        info = lab.get(str(r["item_id"])) or {}
        r["shelf"] = info.get("title")
        r["shelf_key"] = info.get("key")
        out.append({k: r.get(k) for k in ("id", "item_id", "claim", "why", "kind", "score",
                                          "score_reason", "dup_of", "item_title", "shelf",
                                          "hidden_by")})
    return {"cards": out[:limit], "total": len(out), "min_score": min_score}


# ------------------------------------------------------------------ regen

REGEN_SYSTEM = """You re-read a passage for one reader and write a different card from it.

The card you are given already exists and the reader has seen it. Your job is not to \
reword it: find a second thing the same passage says — a mechanism, a cost, a condition, \
a limit — and say that instead. If the passage truly says only one thing, reply \
{"refuse": "one thing only"}.

Keep the quote exactly as given: it is the proof. Reply with JSON only:
{"claim": "...", "why": "...", "how": "..."}
`claim` is one sentence, specific and checkable. `why` is two sentences at most. `how` is \
one concrete action, or "" if there is none. Do not open with "This passage" or "The author"."""


def _item_text(con, card: dict) -> str:
    row = con.execute("SELECT kind, body, duration_s FROM items WHERE id=?",
                      (card["item_id"],)).fetchone()
    if not row:
        return ""
    if row["body"] and len(row["body"]) > 200:
        return row["body"]
    if card["t_start_ms"] is not None:
        rows = con.execute("SELECT start_ms, text FROM transcripts WHERE item_id=?"
                           " AND start_ms BETWEEN ? AND ?",
                           (card["item_id"], card["t_start_ms"] - 60000, card["t_start_ms"] + 90000))
        return "\n".join(r["text"] for r in rows)
    rows = con.execute("SELECT text FROM transcripts WHERE item_id=? ORDER BY start_ms LIMIT 400",
                       (card["item_id"],))
    return "\n".join(r["text"] for r in rows)


def _around(text: str, needle: str, pad: int = 1200) -> str:
    if not text:
        return ""
    flat = re.sub(r"\s+", " ", text)
    idx = flat.find(re.sub(r"\s+", " ", needle.strip())[:80])
    if idx < 0:
        return flat[:pad * 2]
    return flat[max(0, idx - pad): idx + len(needle) + pad]


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").lower()).strip()


def _similar(a: str, b: str) -> float:
    a, b = _norm(a), _norm(b)
    if not a or not b:
        return 0.0
    A = {a[i:i + 3] for i in range(max(0, len(a) - 2))}
    B = {b[i:i + 3] for i in range(max(0, len(b) - 2))}
    return len(A & B) / max(1, len(A | B))


def regen(con, profile: str, card_id: int) -> dict:
    """Write a different card from the same passage, keeping the quote as proof."""
    import score_cards as sc            # local: regen is rare, the import is cold

    card = con.execute("""SELECT c.*, i.title AS item_title FROM cards c
                          JOIN items i ON i.id=c.item_id WHERE c.id=?""", (card_id,)).fetchone()
    if not card:
        return {"ok": False, "error": "no such card"}
    card = dict(card)
    text = _item_text(con, card)
    passage = _around(text, card["quote"]) if text else ""
    if not passage:
        return {"ok": False, "error": "the source text for this card is gone; nothing to re-read"}

    prompt = (f"Passage:\n{passage}\n\nThe card that already exists:\n"
              f"claim: {card['claim']}\nwhy: {card['why'] or ''}\n"
              f"quote: \"{card['quote']}\"\n\nWrite the other card this passage supports.")
    try:
        raw = sc._ask(prompt)
    except Exception as e:                                   # noqa: BLE001
        return {"ok": False, "error": f"the model is not answering ({e})"}

    m = re.search(r"\{.*\}", raw or "", re.S)
    try:
        got = json.loads(m.group(0)) if m else {}
    except json.JSONDecodeError:
        got = {}
    if got.get("refuse"):
        return {"ok": False, "error": "this passage says only the one thing the card already says"}
    claim = (got.get("claim") or "").strip()
    why = (got.get("why") or "").strip()
    how = (got.get("how") or "").strip()
    quote = (got.get("quote") or "").strip() or card["quote"]
    if len(claim.split()) < 5:
        return {"ok": False, "error": "the model had nothing different to say"}
    if _similar(claim, card["claim"]) >= 0.9:
        return {"ok": False, "error": "the model only reworded the same claim"}

    # The quote is the proof: it has to be provably in the source. A new quote the
    # model picked gets one second chance, then the card stands as it was.
    flat = _norm(text)
    if _norm(quote) not in flat:
        try:
            raw2 = sc._ask(prompt + "\n\nThe quote must be copied word for word from the passage.")
            m2 = re.search(r"\{.*\}", raw2 or "", re.S)
            got2 = json.loads(m2.group(0)) if m2 else {}
        except Exception:                                    # noqa: BLE001
            got2 = {}
        quote = (got2.get("quote") or "").strip()
        if not quote or _norm(quote) not in flat:
            return {"ok": False, "error": "could not find a better quote in this passage"}
    locator, t_start_ms = card["locator"], card["t_start_ms"]
    if _norm(quote) != _norm(card["quote"]):
        here = text.find(quote[:60]) if quote[:60] in text else -1
        if card["kind"] in ("article", "pdf", "epub"):
            locator = "para " + str(text[:max(here, 0)].count("\n\n") + 1)
        elif here >= 0 and card["t_start_ms"] is not None:
            t_start_ms = card["t_start_ms"]

    now = _now()
    con.execute("""INSERT INTO card_versions(card_id, claim, why, how, quote, at, why_gone)
                   VALUES(?,?,?,?,?,?,?)""",
                (card_id, card["claim"], card["why"], card["how"], card["quote"],
                 card["created_at"] or now, "regenerated by request"))
    con.execute("""UPDATE cards SET claim=?, why=?, how=?, quote=?, locator=?, t_start_ms=?,
                          extractor_version=? WHERE id=?""",
                (claim, why, how, quote, locator, t_start_ms,
                 (card.get("extractor_version") or "") + "+regen", card_id))
    con.commit()

    # Score the new card the same way the nightly pass would.
    got_s, err = sc.score_group([dict(card, claim=claim, why=why, how=how)])
    if card_id in got_s:
        s, reason = got_s[card_id]
        con.execute("UPDATE cards SET score=?, score_reason=?, scored_at=? WHERE id=?",
                    (s, reason, now, card_id))
        con.commit()

    fresh = dict(con.execute(_card_row(con, profile) + " AND c.id=?", (card_id,)).fetchone() or {})
    info = _labels(con, profile).get(str(fresh.get("item_id"))) or {}
    fresh["shelf"] = info.get("title")
    fresh["shelf_key"] = info.get("key")
    fresh["saved"] = bool(con.execute("SELECT 1 FROM card_marks WHERE profile_id=? AND card_id=?"
                                      " AND mark IN ('save','love')", (profile, card_id)).fetchone())
    out = _public(fresh)
    out["ok"] = True
    out["unscored"] = err or None
    return out
