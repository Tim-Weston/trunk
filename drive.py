"""Drive mode — one tap, then it plays on its own like a radio made of your library.

The queue is built from where you are, never from a catalogue:

  1. what you are part-way into, from the second you stopped;
  2. the next item in the same series (folder = series), up to two in a row;
  3. then the next thing you are part-way into, round and round;
  4. about one item in five is something you have not started, from another series;
  5. between items, one idea read aloud by the local English voice: a recap of the
     item just played when it has cards for that stretch, else one of your kept
     cards (every third gap) or a fresh one.

Nothing here is invented: spoken cards are the cards' own claim and why, which were
quote-proven when they were made. Card audio is made on this machine with Piper and
kept in data/tts/ so the second play is instant and offline.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
import threading
import time

import db
import feed
import shelves

PIPER = os.environ.get("TRUNK_PIPER", "piper")            # on PATH, or a full path
EN_VOICE = os.environ.get("TRUNK_EN_VOICE", "")            # a piper .onnx voice; audio cards are optional
TTS_DIR = os.path.join(os.path.dirname(os.path.abspath(db.DB_PATH)), "tts")

FINISHED_MS = shelves.FINISHED_MS   # this close to the end counts as finished
OPEN_MINUTES = 120            # "no limit" returns this much, the page asks for more
EXPLORE_EVERY = 5             # one item in five is something new
SERIES_RUN = 2                # items taken from one series before moving on
CARD_WPS = 2.6                # spoken words per second, for the time estimate
THINK_PAUSE_S = 2.5           # silence between the claim and the why

_TTS_LOCK = threading.Lock()   # one Piper at a time: the CPU is shared


def migrate(con) -> None:
    """drive_log: which spoken cards were heard or skipped (feeds 'Keep which?' later)."""
    con.execute("""CREATE TABLE IF NOT EXISTS drive_log (
        id         INTEGER PRIMARY KEY,
        profile_id TEXT    NOT NULL,
        card_id    INTEGER,
        item_id    INTEGER,
        role       TEXT,
        skipped    INTEGER NOT NULL DEFAULT 0,
        at         INTEGER NOT NULL
    )""")
    con.execute("CREATE INDEX IF NOT EXISTS drive_log_p ON drive_log(profile_id, at DESC)")


def _natkey(s: str):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s or "")]


def _seeded(key: str) -> int:
    """A stable order that changes once a day: the same drive twice gives the same queue."""
    return int(hashlib.sha1((time.strftime("%Y-%m-%d") + key).encode()).hexdigest()[:8], 16)


def _playable(con) -> list[dict]:
    out = []
    for r in con.execute(
            """SELECT i.id, i.kind, i.title, i.path, i.duration_s, i.meta, i.added_at
                 FROM items i
                WHERE i.kind IN ('audio','video') AND coalesce(i.path,'')<>''
                  AND i.binned_at IS NULL AND coalesce(i.duration_s,0) > 0"""):
        try:
            meta = json.loads(r["meta"] or "{}") or {}
        except (TypeError, ValueError):
            meta = {}
        play, web = meta.get("play", "ok"), meta.get("webcopy")
        if play == "transcode" or (play == "remux" and not web):
            continue                                  # the phone cannot open it yet
        d = dict(r)
        d.pop("meta", None)
        d["webcopy"] = bool(web)
        # A shelf, not a raw folder: "Module 4" is a section of its course, and a
        # file sitting loose in Music is a shelf of its own.
        where = shelves.classify(d)
        d["shelf_key"] = where["key"]
        d["series"] = where["title"]              # the voice says "next in <series>"
        d["section"] = where["section"]
        d["folder"] = os.path.dirname(r["path"])
        out.append(d)
    return out


def _speak_text(card: dict, role: str) -> tuple[str, str]:
    claim = (card.get("claim") or "").strip().rstrip(".") + "."
    why = (card.get("why") or "").strip()
    who = card.get("author") or card.get("source_name") or card.get("item_title") or ""
    who = re.sub(r"\s+[—-]\s+(YouTube|PDFs?|garyvaynerchuk\.com)$", "", who)
    if role == "recap":
        lead = "One idea from that."
    elif role == "review":
        lead = "Remember this one" + (f", from {who}." if who else ".")
    else:
        lead = "Something to think about" + (f", from {who}." if who else ".")
    return f"{lead} {claim}", why


def card_audio_name(card: dict, role: str) -> str:
    a, b = _speak_text(card, role)
    h = hashlib.sha1(f"{role}|{a}|{b}|{os.path.basename(EN_VOICE)}".encode()).hexdigest()[:12]
    return f"c{card['id']}-{role}-{h}.m4a"


def _card_rows(con, where: str, args=()) -> list[dict]:
    return [dict(r) for r in con.execute(
        f"""SELECT c.id, c.item_id, c.claim, c.why, c.kind, c.status, c.weight, c.confidence,
                   c.t_start_ms, i.title AS item_title, i.author, s.name AS source_name
              FROM cards c LEFT JOIN items i ON i.id=c.item_id
              LEFT JOIN sources s ON s.id=i.source_id
             WHERE c.retired_at IS NULL AND coalesce(c.claim,'')<>''
               AND (i.binned_at IS NULL) AND {where}""", args)]


def card_by_id(con, card_id: int) -> dict | None:
    rows = _card_rows(con, "c.id=?", (card_id,))
    return rows[0] if rows else None


def make_card_audio(card: dict, role: str) -> str:
    """Make (once) and return the path of this card's spoken clip."""
    os.makedirs(TTS_DIR, exist_ok=True)
    dest = os.path.join(TTS_DIR, card_audio_name(card, role))
    if os.path.exists(dest) and os.path.getsize(dest) > 0:
        return dest
    first, why = _speak_text(card, role)
    with _TTS_LOCK:
        if os.path.exists(dest) and os.path.getsize(dest) > 0:
            return dest
        if not EN_VOICE:
            raise RuntimeError("no English voice: set TRUNK_EN_VOICE to a piper .onnx file")
        with tempfile.TemporaryDirectory(dir=TTS_DIR) as tmp:
            parts = []
            for n, text in enumerate([first, why]):
                if not text:
                    continue
                wav = os.path.join(tmp, f"{n}.wav")
                r = subprocess.run([PIPER, "-m", EN_VOICE, "-f", wav], input=text,
                                   capture_output=True, text=True, timeout=120)
                if r.returncode != 0 or not os.path.exists(wav):
                    raise RuntimeError("piper failed: " + (r.stderr or "")[-200:])
                parts.append(wav)
            # lead-in, claim, a moment to think, why; mono AAC plays everywhere
            ins, filt = [], []
            for n, w in enumerate(parts):
                ins += ["-i", w]
                pad = THINK_PAUSE_S if n < len(parts) - 1 else 0.6
                filt.append(f"[{n}:a]apad=pad_dur={pad}[a{n}]")
            filt.append("".join(f"[a{n}]" for n in range(len(parts)))
                        + f"concat=n={len(parts)}:v=0:a=1,adelay=400:all=1[out]")
            out = os.path.join(tmp, "out.m4a")
            r = subprocess.run(["ffmpeg", "-y", "-v", "error", *ins, "-filter_complex", ";".join(filt),
                                "-map", "[out]", "-ac", "1", "-c:a", "aac", "-b:a", "64k",
                                "-movflags", "+faststart", out],
                               capture_output=True, text=True, timeout=120)
            if r.returncode != 0 or not os.path.exists(out):
                raise RuntimeError("ffmpeg failed: " + (r.stderr or "")[-200:])
            os.replace(out, dest)
    return dest


def pregenerate(cards: list[tuple[dict, str]]) -> None:
    """Make the first few clips in the background so the first gap does not wait."""
    def run():
        for card, role in cards:
            try:
                make_card_audio(card, role)
            except Exception as e:          # a failed clip is skipped by the page, never fatal
                print("drive: tts failed for card", card.get("id"), e)
    threading.Thread(target=run, daemon=True).start()


def _est_ms(card: dict, role: str) -> int:
    a, b = _speak_text(card, role)
    return int((len((a + " " + b).split()) / CARD_WPS + THINK_PAUSE_S + 1.0) * 1000)


def build_queue(con, profile: str, minutes: int, skip_items=(), skip_cards=()) -> dict:
    """The drive: a list of item and card segments filling `minutes` (0 = open-ended)."""
    budget = (minutes if minutes > 0 else OPEN_MINUTES) * 60_000
    items = _playable(con)
    by_id = {it["id"]: it for it in items}
    prog = {r["item_id"]: r for r in con.execute(
        "SELECT item_id, position_ms, updated_at FROM progress WHERE profile_id=?", (profile,))}

    def pos(it):
        r = prog.get(it["id"])
        return int(r["position_ms"] or 0) if r else 0

    def finished(it):
        return it["id"] in prog and it["duration_s"] * 1000 - pos(it) < FINISHED_MS

    # Shelves, in the order the shelf page shows them: sections in numeric order and
    # inside a section the intro file first. A drive run follows that order.
    order = {}
    for shelf in shelves.snapshot(con, profile)["shelves"]:
        for n, entry in enumerate(shelf["flat"]):
            order[entry["id"]] = n
    series: dict[str, list[dict]] = {}
    for it in items:
        series.setdefault(it["shelf_key"], []).append(it)
    for lst in series.values():
        lst.sort(key=lambda it: order.get(it["id"], 10 ** 9))

    # Seeds: every shelf you have touched, latest first, from its next unfinished item.
    latest: dict[str, int] = {}
    for i, r in prog.items():
        if i in by_id:
            f = by_id[i]["shelf_key"]
            latest[f] = max(latest.get(f, 0), r["updated_at"])
    touched = sorted(latest, key=lambda f: -latest[f])
    threads = []
    for f in touched:
        lst = series[f]
        started = [n for n, it in enumerate(lst) if it["id"] in prog]
        # the part-way one if there is one, else just after the furthest finished
        partway = [n for n in started if not finished(lst[n])]
        start = partway[0] if partway else (max(started) + 1 if started else 0)
        rest = [it for it in lst[start:] if not finished(it)]
        if rest:
            threads.append(rest)

    skip_items = set(int(x) for x in skip_items)
    seed_shelves = set(touched)
    explore = [it for it in items if it["id"] not in prog and it["shelf_key"] not in seed_shelves]
    explore.sort(key=lambda it: _seeded(str(it["id"])))
    if not threads and explore:                  # first drive ever: start a shelf at its start
        f = explore[0]["shelf_key"]
        threads.append([it for it in series[f]])
        explore = [it for it in explore if it["shelf_key"] != f]

    # Cards: never one heard in the last week, or skipped in the last month.
    now = int(time.time())
    recent = {r[0] for r in con.execute(
        """SELECT card_id FROM drive_log WHERE profile_id=? AND card_id IS NOT NULL
             AND ((skipped=0 AND at>?) OR (skipped=1 AND at>?))""",
        (profile, now - 7 * 86400, now - 30 * 86400))}
    recent |= set(int(x) for x in skip_cards)
    # The gap card is the same ranking the Cards tab uses: something you just heard,
    # then a saved card that has come due, then the best-scored thing worth hearing.
    # A card is never spoken twice in a week, and a skipped one rests for a month.
    ranked = [c for c in feed.eligible(con, profile) if c["id"] not in recent]
    kept = [c for c in ranked if c["saved"]]
    fresh = [c for c in ranked if not c["saved"]]
    used_cards: set[int] = set()

    def recap_for(it, start_ms, end_ms):
        return [c for c in _card_rows(
            con, "c.item_id=? AND c.status IN ('active','proposed') AND c.t_start_ms BETWEEN ? AND ?",
            (it["id"], start_ms, end_ms)) if c["id"] not in recent and c["id"] not in used_cards][:2]

    def take(pool):
        while pool:
            c = pool.pop(0)
            if c["id"] not in used_cards:
                used_cards.add(c["id"])
                return c
        return None

    segs, total, gap, n_items = [], 0, 0, 0
    used_items: set[int] = set(skip_items)
    ti, run = 0, 0

    def next_item():
        nonlocal ti, run
        if n_items and n_items % EXPLORE_EVERY == EXPLORE_EVERY - 1:
            while explore:
                it = explore.pop(0)
                if it["id"] not in used_items:
                    return it, "something new"
        for _ in range(len(threads) + 1):
            if not threads:
                break
            ti %= len(threads)
            th = threads[ti]
            while th and th[0]["id"] in used_items:
                th.pop(0)
            if th and run < SERIES_RUN:
                run += 1
                it = th.pop(0)
                return it, ("where you stopped" if pos(it) else "next in " + it["series"])
            if not th:
                threads.pop(ti)
            else:
                ti += 1
            run = 0
        while explore:
            it = explore.pop(0)
            if it["id"] not in used_items:
                return it, "something new"
        return None, None

    pregen = []
    last = None
    while total < budget:
        it, why = next_item()
        if not it:
            break
        start = pos(it) if not finished(it) else 0
        left = it["duration_s"] * 1000 - start
        room = budget - total + 5 * 60_000            # finish on a whole item, at most 5 min over
        if minutes > 0 and segs and left > room:
            # Too long for this trip. Never jump ahead in a series: put it back and
            # look for something new that fits; if nothing fits, the drive ends here.
            # Too long for this trip. Never jump ahead in a series: that series rests
            # until next time, and the loop tries the other series and new items.
            used_items.add(it["id"])
            for th in threads:
                if th and th[0]["shelf_key"] == it["shelf_key"]:
                    th.clear()
            continue
        if last:                              # the gap between two items: one spoken idea
            gap += 1
            lit, ls, le = last
            cards = [(c, "recap") for c in recap_for(lit, ls, le)]
            for c, _ in cards:
                used_cards.add(c["id"])
            if not cards:
                c = take(kept) if (gap % 3 == 0 and kept) else None
                c = c or take(fresh) or take(kept)
                role = "review" if (c and c.get("saved")) else "idea"
                cards = [(c, role)] if c else []
            for c, role in cards:
                est = _est_ms(c, role)
                segs.append({"type": "card", "card_id": c["id"], "role": role,
                             "claim": c["claim"], "why": c["why"],
                             "from": c.get("item_title") or "", "item_id": c["item_id"],
                             "src": f"/tts/c/{c['id']}.m4a?role={role}", "est_ms": est})
                total += est
                if len(pregen) < 6:
                    pregen.append((c, role))
        used_items.add(it["id"])
        n_items += 1
        segs.append({"type": "item", "item_id": it["id"], "title": it["title"], "kind": it["kind"],
                     "series": it["series"], "shelf_key": it["shelf_key"], "section": it["section"],
                     "why": why, "start_ms": start, "dur_ms": left,
                     "total_ms": it["duration_s"] * 1000, "webcopy": it["webcopy"], "path": it["path"],
                     "src": f"/media/{it['id']}" + ("?web=1" if it["webcopy"] else "")})
        total += left
        last = (it, start, start + left)

    if pregen:
        pregenerate(pregen)
    return {"queue": segs, "total_ms": total, "minutes": minutes,
            "open": minutes <= 0, "playable": len(items)}


def log_heard(con, profile: str, card_id, item_id, role: str, skipped: bool) -> None:
    con.execute("INSERT INTO drive_log(profile_id,card_id,item_id,role,skipped,at) VALUES(?,?,?,?,?,?)",
                (profile, card_id, item_id, role, 1 if skipped else 0, int(time.time())))
    if skipped and card_id:                   # skipped while driving = a weak "not for me"
        con.execute("UPDATE cards SET weight=max(0.1, weight-0.1) WHERE id=?", (card_id,))
