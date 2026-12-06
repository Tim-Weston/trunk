#!/usr/bin/env python3
"""Distill verbatim knowledge cards out of transcripts and article bodies.

The rule this tool enforces, inherited from the Thai dictionary: the model never
writes the quote. It only selects text that already exists in the source, and every
selection is then proved against the source by `sources.quote_span` (video) or an
exact normalised substring test (article). A card whose quote cannot be proved is
discarded, not repaired.

Usage:
    python3 tools/distill.py --item 42 --dry-run
    python3 tools/distill.py --item 42 --backend local
    python3 tools/distill.py --all --limit 5 --backend deepseek
    python3 tools/distill.py --queue            # items with transcripts, no cards yet
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import db                     # noqa: E402
import sources                 # noqa: E402

VERSION = "distill-2"
CHUNK_WORDS = 750

SYSTEM = (
    "You extract knowledge cards from a source text. You may only use text that "
    "appears in the SOURCE. You never add outside facts and you never reword a quote. "
    "You reply with JSON only, no prose and no markdown fence."
)

PROMPT = """SOURCE ({i} of {n}):
\"\"\"
{text}
\"\"\"

Extract between 0 and 4 cards. A card is one idea this source states explicitly.
Return [] only if the source is genuinely filler: intros, sponsor reads, subscribe asks,
navigation, or a bare list of names. A promotional, hyped or sales-heavy tone is NOT a
reason to reject: if the author states a tactic, a principle, a warning or a story, card
it. Most chunks of a talk contain one to three usable ideas; extract them rather than
declining the whole chunk.

- claim: the idea in one sentence, in your own words
- why: why the author says it matters, one sentence
- how: the concrete action or mechanism, one sentence, or "" if none is given
- quote: 12 to 45 consecutive words copied EXACTLY from SOURCE, character for
  character including punctuation. It must carry the core of the claim. Do not
  join text from two places. Do not fix typos. If you cannot copy a supporting
  passage exactly, return no card for that idea.
- kind: one of "principle", "tactic", "warning", "story"

JSON array only:
[{{"claim":"","why":"","how":"","quote":"","kind":""}}]"""


# ------------------------------------------------------------------ backends

def _post(url: str, payload: dict, key: str = "", timeout: int = 600) -> dict:
    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json",
                                          **({"Authorization": f"Bearer {key}"} if key else {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def _config_provider(name: str) -> tuple[str, str, str]:
    """(base_url, api_key, model) for a named provider.

    Environment first — TRUNK_LLM_BASE / TRUNK_LLM_KEY / TRUNK_LLM_MODEL, or
    TRUNK_LLM_<PROVIDER>_BASE and friends for more than one — then an optional
    ~/.config/trunk/llm.json of the shape {"providers": {"local": {...}}}.
    Nothing is assumed about where a model runs.
    """
    cfg = {}
    path = os.path.expanduser(os.environ.get("TRUNK_LLM_CONFIG", "~/.config/trunk/llm.json"))
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as fh:
                cfg = json.load(fh)
        except (OSError, ValueError):
            cfg = {}
    p = (cfg.get("providers") or {}).get(name) or {}
    up = name.upper()

    def env(suffix):
        return os.environ.get(f"TRUNK_LLM_{up}_{suffix}") or os.environ.get(f"TRUNK_LLM_{suffix}") or ""

    return (env("BASE") or p.get("base_url") or "").rstrip("/"), \
           env("KEY") or p.get("api_key") or "", \
           env("MODEL") or p.get("model") or ""


def ask_local(prompt: str) -> str:
    base, key, model = _config_provider("local")
    if not base:
        raise RuntimeError("no local model configured: set TRUNK_LLM_BASE (see README)")
    r = _post(f"{base}/chat/completions",
              {"model": model or "local", "messages": [
                  {"role": "system", "content": SYSTEM},
                  {"role": "user", "content": prompt}],
               "temperature": 0.1, "max_tokens": 1200, "stream": False}, key)
    return r["choices"][0]["message"]["content"]


def ask_deepseek(prompt: str) -> str:
    base, key, model = _config_provider("deepseek")
    base = base or "https://api.deepseek.com/v1"
    r = _post(f"{base}/chat/completions",
              {"model": model or "deepseek-chat", "messages": [
                  {"role": "system", "content": SYSTEM},
                  {"role": "user", "content": prompt}],
               "temperature": 0.1, "max_tokens": 1600, "stream": False}, key)
    return r["choices"][0]["message"]["content"]


NUDGE = ("""
You returned an empty array for {n} words of talk. Read it again: a passage this long,
spoken by a practitioner, almost always contains at least one tactic, principle, warning
or story. Return those cards now, quoting exactly. Reply with the JSON array only.
""")

BACKENDS = {"local": ask_local, "deepseek": ask_deepseek}


def parse_json_array(raw: str) -> list[dict]:
    """Models wrap JSON in fences or add a sentence; salvage the first array."""
    raw = raw.strip()
    raw = re.sub(r"^```(?:json)?|```$", "", raw, flags=re.M).strip()
    i, j = raw.find("["), raw.rfind("]")
    if i < 0 or j <= i:
        return []
    try:
        data = json.loads(raw[i:j + 1])
    except json.JSONDecodeError:
        # trailing commas are the common failure
        try:
            data = json.loads(re.sub(r",\s*([\]}])", r"\1", raw[i:j + 1]))
        except json.JSONDecodeError:
            return []
    return [d for d in data if isinstance(d, dict)]


# ------------------------------------------------------------------- sources

def video_chunks(con: sqlite3.Connection, item_id: int) -> list[tuple[str, dict]]:
    """Chunks of transcript text, each carrying char->start_ms mapping."""
    rows = list(con.execute(
        "SELECT start_ms, text FROM transcripts WHERE item_id=? ORDER BY start_ms", (item_id,)))
    chunks, cur, cur_words, marks = [], [], 0, []
    for r in rows:
        cur.append(r["text"])
        marks.append((sum(len(x) + 1 for x in cur[:-1]), r["start_ms"]))
        cur_words += len(r["text"].split())
        if cur_words >= CHUNK_WORDS:
            chunks.append((" ".join(cur), {"marks": marks}))
            cur, cur_words, marks = [], 0, []
    if cur:
        chunks.append((" ".join(cur), {"marks": marks}))
    return chunks


def article_chunks(con: sqlite3.Connection, item_id: int) -> list[tuple[str, dict]]:
    row = con.execute("SELECT body FROM items WHERE id=?", (item_id,)).fetchone()
    body = (row["body"] or "") if row else ""
    paras = [p.strip() for p in re.split(r"\n\s*\n", body) if p.strip()]
    chunks, cur, cur_words, first = [], [], 0, 0
    for i, p in enumerate(paras):
        if not cur:
            first = i
        cur.append(p)
        cur_words += len(p.split())
        if cur_words >= CHUNK_WORDS:
            chunks.append(("\n\n".join(cur), {"para": first + 1}))
            cur, cur_words = [], 0
    if cur:
        chunks.append(("\n\n".join(cur), {"para": first + 1}))
    return chunks


def tc(ms: int) -> str:
    s = int(ms // 1000)
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def prove(con, item: dict, quote: str, meta: dict, min_ratio: float) -> dict | None:
    """Return locator fields if the quote is provably in the source."""
    if item["kind"] in ("article", "pdf", "epub"):
        row = con.execute("SELECT body FROM items WHERE id=?", (item["id"],)).fetchone()
        body = (row["body"] or "") if row else ""
        nq = sources._norm(quote)
        if not nq or nq not in sources._norm(body):
            return None
        paras = [p for p in re.split(r"\n\s*\n", body) if p.strip()]
        where = meta.get("para", "?")
        chapter = ""
        for k, para in enumerate(paras, 1):
            if para.lstrip().startswith("## "):          # chapter heading written by import_epub
                chapter = para.lstrip()[3:].strip()
            if nq in sources._norm(para):
                where = k
                break
        loc = f"para {where}"
        if chapter:
            loc = f"{chapter} — para {where}"
        return {"locator": loc, "t_start_ms": None, "ratio": 1.0}
    span = sources.quote_span(con, item["id"], quote, min_ratio=min_ratio)
    if not span:
        return None
    return {"locator": tc(span["start_ms"]), "t_start_ms": span["start_ms"],
            "ratio": span["ratio"]}


# --------------------------------------------------------------------- write

def insert_cards(con, item: dict, cards: list[dict]) -> int:
    """One short transaction; a passing lock waits and retries rather than losing the batch."""
    return db.retry_locked(lambda: _insert_cards(con, item, cards))


def _insert_cards(con, item: dict, cards: list[dict]) -> int:
    made = skipped = 0
    for c in cards:
        q = (c.get("quote") or "").strip()
        h = hashlib.sha1(sources._norm(q).encode()).hexdigest()
        # cards_quote is UNIQUE across the whole table: a sentence a speaker repeats in three
        # videos earns one card, keeping the first provenance. Skip, never crash.
        cur = con.execute(
            """INSERT OR IGNORE INTO cards (item_id, profile_id, claim, why, how, quote, locator, kind,
                                  confidence, weight, extractor_version, created_at,
                                  status, quote_hash, t_start_ms)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (item["id"], db.DEFAULT_PROFILE, (c.get("claim") or "").strip(), (c.get("why") or "").strip(),
             (c.get("how") or "").strip(), q, c["_locator"], (c.get("kind") or "principle"),
             round(float(c["_ratio"]), 4), 1.0, VERSION, int(time.time()), "proposed", h,
             c.get("_t_start_ms")))
        if cur.rowcount:
            made += 1
        else:
            skipped += 1
    # Count what the table holds, not what this attempt inserted: a retried batch
    # would otherwise add its cards twice.
    con.execute("""UPDATE items SET distill_state='done',
                     cards_made=(SELECT COUNT(*) FROM cards WHERE item_id=?) WHERE id=?""",
                (item["id"], item["id"]))
    con.commit()
    if skipped:
        print(f"  {skipped} quote(s) already carded from another item", flush=True)
    return made


def distill_item(con, item: dict, backend: str, min_ratio: float, dry: bool) -> dict:
    prose = item["kind"] in ("article", "pdf", "epub")   # PDFs/EPUBs keep extracted text in items.body
    chunks = (article_chunks if prose else video_chunks)(con, item["id"])
    if not chunks:
        con.execute("UPDATE items SET distill_state='failed' WHERE id=?", (item["id"],))
        con.commit()
        return {"item": item["id"], "chunks": 0, "cards": 0, "rejected": 0,
                "note": "no text", "secs": 0}
    ask = BACKENDS[backend]
    kept, rejected, t0 = [], 0, time.time()
    for i, (text, meta) in enumerate(chunks, 1):
        if dry:
            print(f"  chunk {i}/{len(chunks)}: {len(text.split())} words")
            continue
        try:
            raw = ask(PROMPT.format(i=i, n=len(chunks), text=text))
        except Exception as e:                                    # noqa: BLE001
            print(f"  chunk {i}: backend error {e}", file=sys.stderr)
            continue
        cards = parse_json_array(raw)
        tries = 0
        while not cards and len(text.split()) >= 300 and tries < 2:
            tries += 1                     # the model sometimes declines a chunk outright
            try:
                raw = ask(PROMPT.format(i=i, n=len(chunks), text=text)
                          + "\n\n" + NUDGE.format(n=len(text.split())))
            except Exception as e:                                # noqa: BLE001
                print(f"  chunk {i}: retry error {e}", file=sys.stderr)
                break
            cards = parse_json_array(raw)
        moved, rej_before = 0, rejected
        for c in cards:
            q = (c.get("quote") or "").strip()
            if len(q.split()) < 8:
                rejected += 1
                continue
            ok = prove(con, item, q, meta, min_ratio)
            if not ok:
                rejected += 1
                continue
            c["_locator"], c["_t_start_ms"], c["_ratio"] = ok["locator"], ok["t_start_ms"], ok["ratio"]
            kept.append(c)
            moved += 1
        print(f"  chunk {i}/{len(chunks)}: {moved} kept, {rejected - rej_before} rejected",
              flush=True)
    made = 0 if dry else insert_cards(con, item, kept)
    return {"item": item["id"], "chunks": len(chunks), "cards": made,
            "proved": len(kept), "rejected": rejected, "secs": round(time.time() - t0, 1)}


# ---------------------------------------------------------------------- main

def queue(con, kind: str = "") -> list[dict]:
    sql = """SELECT i.id, i.kind, i.title FROM items i
             WHERE i.distill_state='idle'
               AND (i.transcript_state='fetched'
                    OR (i.kind IN ('article','pdf','epub') AND length(coalesce(i.body,''))>500))"""
    args: tuple = ()
    if kind:
        sql += " AND i.kind=?"
        args = (kind,)
    sql += " ORDER BY i.kind, i.id"
    return [dict(r) for r in con.execute(sql, args)]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--item", type=int)
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--queue", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--kind", choices=["article", "video", "audio", "pdf", "epub"], default="")
    ap.add_argument("--backend", default="local", choices=sorted(BACKENDS))
    ap.add_argument("--min-ratio", type=float, default=0.95)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    con = db.connect()
    db.migrate(con)
    if a.item:
        items = [dict(r) for r in con.execute(
            "SELECT id, kind, title FROM items WHERE id=?", (a.item,))]
    elif a.queue or a.all:
        items = queue(con, a.kind)
        if a.limit:
            items = items[:a.limit]
    else:
        ap.error("pick --item, --queue or --all")
    if not items:
        print("nothing to do")
        return 0

    total_c = total_r = 0
    for it in items:
        print(f"[{it['id']}] {it['kind']:7} {it['title'][:60]}")
        r = distill_item(con, it, a.backend, a.min_ratio, a.dry_run)
        total_c += r["cards"]; total_r += r["rejected"]
        dupes = r.get("proved", r["cards"]) - r["cards"]
        tail = f" ({dupes} duplicate{'s' if dupes != 1 else ''} dropped)" if dupes else ""
        print(f"  -> {r['cards']} cards stored{tail}, {r['rejected']} rejected, {r['secs']}s\n")
    print(f"done: {total_c} cards from {len(items)} items, {total_r} quotes rejected")
    if total_c and not a.dry_run:
        # Score what this run just made, so the feed never waits for a later pass.
        # A model that is down leaves the cards unscored, never hidden.
        try:
            import score_cards as _sc
            st = _sc.score(con, _sc.candidates(con, items=[it["id"] for it in items]))
            print(f"scored {st['scored']} cards"
                  + (f", {st['unscored']} left unscored" if st["unscored"] else "")
                  + (f", {st['dups']} duplicate(s) folded in" if st["dups"] else ""))
        except Exception as e:                                    # noqa: BLE001
            print(f"warn: scoring skipped: {e}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
