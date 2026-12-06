#!/usr/bin/env python3
"""Sync creator sources into Trunk: video lists, captions, articles, PDFs.

Everything here is published text. No ASR, no lead forms, no video downloads.

  python3 tools/sync_sources.py --list
  python3 tools/sync_sources.py --videos  --limit 5
  python3 tools/sync_sources.py --transcripts --limit 5
  python3 tools/sync_sources.py --articles --limit 10
  python3 tools/sync_sources.py --pdfs
  python3 tools/sync_sources.py --stats

Safe to re-run: items are keyed on (source_id, ext_id), caption lines on
(item_id, start_ms), articles on their URL.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from html import unescape
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))

import db          # noqa: E402
import sources     # noqa: E402

# Pinned: /usr/bin/yt-dlp is a 2024 build that exits 0 and prints nothing.
YTDLP = os.environ.get("TRUNK_YTDLP", "yt-dlp")   # on PATH, or a full path
MEDIA = HERE / "media"
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/130.0 Safari/537.36 Trunk/0.1")


def log(msg: str) -> None:
    print(msg, flush=True)


def http_get(url: str, timeout: int = 30) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA,
                                               "Accept-Language": "en-AU,en;q=0.9"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def ytdlp(args: list[str], timeout: int = 240) -> subprocess.CompletedProcess:
    return subprocess.run([YTDLP, *args], capture_output=True, text=True, timeout=timeout)


# ------------------------------------------------------------------ videos

def sync_videos(con, src, limit: int) -> dict:
    end = min(limit, int(src["max_backlog"]))
    cp = ytdlp(["--flat-playlist", "--no-warnings", "--ignore-errors",
                "--playlist-end", str(end), "--print",
                "%(id)s\x1f%(duration)s\x1f%(title)s", src["url"]])
    if cp.returncode != 0 and not cp.stdout.strip():
        return {"error": (cp.stderr or "").strip().splitlines()[-1:] or ["yt-dlp failed"]}
    added = seen = 0
    MEDIA.joinpath("thumbs").mkdir(parents=True, exist_ok=True)
    for line in cp.stdout.splitlines():
        parts = line.split("\x1f")
        if len(parts) < 3 or not parts[0]:
            continue
        yt_id, dur, title = parts[0].strip(), parts[1].strip(), parts[2].strip()
        try:
            duration_s = int(float(dur)) if dur not in ("", "NA", "None") else None
        except ValueError:
            duration_s = None
        thumb = f"media/thumbs/{yt_id}.jpg"
        item_id, created = sources.upsert_item(
            con, src["id"], yt_id, title, kind="video",
            url=f"https://www.youtube.com/watch?v={yt_id}",
            duration_s=duration_s, thumb=thumb)
        seen += 1
        if created:
            added += 1
            try:
                if not (HERE / thumb).exists():
                    (HERE / thumb).write_bytes(
                        http_get(f"https://i.ytimg.com/vi/{yt_id}/mqdefault.jpg", 20))
            except Exception:
                con.execute("UPDATE items SET thumb=NULL WHERE id=?", (item_id,))
    con.commit()
    return {"seen": seen, "new": added}


def _is_429(cp) -> bool:
    """yt-dlp exits 0 on a rate-limited subtitle fetch, so read its output."""
    txt = (cp.stderr or "") + (cp.stdout or "")
    return "429" in txt or "Too Many Requests" in txt


def sync_transcripts(con, src, limit: int) -> dict:
    """Fetch captions for videos that have none yet. A 429 is not a failure.

    Bulk caption fetching trips YouTube's rate limiter; yt-dlp then exits 0 having
    written nothing. Treating that as `failed` retires the video for good, so a
    throttled video is left queued (`none`) and retried on a later run, with
    backoff inside the attempt and a circuit breaker across the batch.
    """
    rows = list(con.execute(
        """SELECT id, ext_id, url, title FROM items
           WHERE source_id=? AND kind='video' AND transcript_state IN ('none','failed')
           ORDER BY id DESC LIMIT ?""", (src["id"], limit)))
    ok = failed = throttled = lines = 0
    streak = 0
    for r in rows:
        if streak >= 3:
            log("    stopping early: YouTube is rate-limiting caption fetches (429)")
            break
        got = blocked = False
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as td:
            for mode, kind in (("--write-subs", "manual"), ("--write-auto-subs", "auto")):
                for attempt in range(3):
                    cp = ytdlp(["--skip-download", "--no-warnings", mode,
                                "--sub-langs", "en,en-US,en-GB,en-orig",
                                "--sub-format", "json3", "-o", f"{td}/%(id)s", r["url"]])
                    if not _is_429(cp):
                        break
                    blocked = True
                    if attempt < 2:
                        wait = 45 * (attempt + 1)
                        log(f"    429 from YouTube — waiting {wait}s, retrying")
                        time.sleep(wait)
                files = sorted(Path(td).glob(f"{r['ext_id']}*.json3"))
                if not files:
                    continue
                payload = files[0].read_text(encoding="utf-8", errors="ignore")
                pairs = parse_json3(payload)
                if not pairs:
                    continue
                lines += sources.add_lines(con, r["id"], pairs, lang="en", kind=kind)
                con.execute("UPDATE items SET caption_kind=?, transcript_state='fetched' "
                            "WHERE id=?", (kind, r["id"]))
                con.commit()
                got = True
                streak = 0
                ok += 1
                log(f"    {kind:<6} {len(pairs):>4} lines  {r['title'][:58]}")
                break
        if got:
            continue
        if blocked:
            con.execute("UPDATE items SET transcript_state='none' WHERE id=?", (r["id"],))
            con.commit()
            throttled += 1
            streak += 1
            log(f"    THROTTLED      {r['title'][:58]} (queued for a later run)")
        else:
            con.execute("UPDATE items SET transcript_state='failed', caption_kind='none' "
                        "WHERE id=?", (r["id"],))
            con.commit()
            failed += 1
            log(f"    FAILED         {r['title'][:58]}")
    return {"videos": len(rows), "ok": ok, "failed": failed,
            "throttled": throttled, "lines": lines}


def parse_json3(payload: str) -> list[tuple[int, str]]:
    import json
    try:
        d = json.loads(payload)
    except Exception:
        return []
    out = []
    for e in d.get("events", []):
        segs = e.get("segs") or []
        txt = "".join(s.get("utf8", "") for s in segs).strip()
        if txt:
            out.append((int(e.get("tStartMs", 0)), txt))
    return out


# ------------------------------------------------------------------ articles

def _strip_noise(html_text: str) -> str:
    for tag in ("script", "style", "nav", "footer", "header", "aside", "form"):
        html_text = re.sub(rf"<{tag}\b.*?</{tag}>", " ", html_text, flags=re.S | re.I)
    return html_text


def extract_article(html_text: str) -> tuple[str, str]:
    """Return (title, body) from a publisher page using <p> runs, not guesswork."""
    title = ""
    m = re.search(r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)', html_text, re.I)
    if not m:
        m = re.search(r"<title[^>]*>(.*?)</title>", html_text, re.S | re.I)
    if m:
        title = unescape(re.sub(r"\s+", " ", m.group(1))).strip()
    clean = _strip_noise(html_text)
    paras, seen = [], set()
    for raw in re.findall(r"<p[^>]*>(.*?)</p>", clean, re.S | re.I):
        txt = unescape(re.sub(r"<[^>]+>", " ", raw))
        txt = re.sub(r"\s+", " ", txt).strip()
        if len(txt.split()) < 25:
            continue
        key = txt.lower()[:120]
        if key in seen:            # site banners repeat as <p> on every page
            continue
        seen.add(key)
        paras.append(txt)
    return title, "\n\n".join(paras)


def sync_articles(con, src, limit: int, min_words: int) -> dict:
    try:
        feed = http_get(src["url"], 40)
    except Exception as e:
        return {"error": f"feed: {e}"}
    try:
        root = ET.fromstring(feed)
    except ET.ParseError as e:
        return {"error": f"feed parse: {e}"}
    entries = []
    for it in root.iter("item"):
        link = (it.findtext("link") or "").strip()
        if link:
            entries.append({"link": link,
                            "title": (it.findtext("title") or "").strip(),
                            "date": (it.findtext("pubDate") or "").strip()})
    end = min(limit, int(src["max_backlog"]))
    new = skipped_short = existing = failed = 0
    words_total = 0
    for e in entries[:end]:
        if con.execute("SELECT 1 FROM items WHERE source_id=? AND ext_id=?",
                       (src["id"], e["link"])).fetchone():
            existing += 1
            continue
        try:
            html_text = http_get(e["link"], 40).decode("utf-8", "ignore")
        except Exception:
            failed += 1
            continue
        title, body = extract_article(html_text)
        words = len(body.split())
        if words < min_words:
            skipped_short += 1
            continue
        published = None
        if e["date"]:
            try:
                published = int(parsedate_to_datetime(e["date"]).timestamp())
            except Exception:
                published = None
        res = sources.store_article(con, src["id"], e["link"], title or e["title"],
                                    body, words, published, min_words=min_words)
        if res:
            new += 1
            words_total += words
            log(f"    {words:>5}w  {(title or e['title'])[:64]}")
    return {"feed": len(entries), "new": new, "short": skipped_short,
            "existing": existing, "failed": failed, "words": words_total}


def sync_pdfs(con, src) -> dict:
    MEDIA.joinpath("docs").mkdir(parents=True, exist_ok=True)
    name = os.path.basename(src["url"].split("?")[0]) or f"{src['slug']}.pdf"
    dest = MEDIA / "docs" / name
    if not dest.exists():
        dest.write_bytes(http_get(src["url"], 60))
    try:                                    # reading order + paragraphs: -layout splices columns
        import pdf_columns
        body = "\n\n".join(pdf_columns.paragraphs(pdf_columns.extract(str(dest))))
    except Exception as e:                  # noqa: BLE001
        log(f"    pdf_columns failed ({e}); falling back to pdftotext -layout")
        txt = subprocess.run(["pdftotext", "-layout", str(dest), "-"],
                             capture_output=True, text=True).stdout
        paras = [re.sub(r"\s+", " ", p).strip() for p in re.split(r"\n\s*\n", txt)]
        body = "\n\n".join(p for p in paras if len(p.split()) >= 25)
    words = len(body.split())
    stem = os.path.splitext(name)[0].replace("_", " ").replace("-", " ").strip()
    title = " ".join(w.capitalize() if w.islower() else w for w in stem.split()) or src["name"]
    res = sources.store_article(con, src["id"], src["url"], title, body, words, None,
                                kind="pdf", path=str(dest.relative_to(HERE)))
    return {"bytes": dest.stat().st_size, "words": words, "stored": bool(res)}


# ------------------------------------------------------------------ main

def main(argv: list[str]) -> int:
    args = set(a for a in argv if a.startswith("--"))
    limit = 5
    min_words = 400
    for i, a in enumerate(argv):
        if a == "--limit" and i + 1 < len(argv):
            limit = int(argv[i + 1])
        if a == "--min-words" and i + 1 < len(argv):
            min_words = int(argv[i + 1])

    con = db.connect()
    sources.ensure(con)
    n = sources.seed_sources(con)

    if "--list" in args:
        for s in sources.source_rows(con):
            log(f"{s['slug']:<18} {s['kind']:<17} backlog={s['max_backlog']:<3} {s['url']}")
        return 0
    if "--stats" in args:
        import json
        log(json.dumps(sources.stats(con), indent=2))
        return 0

    if not (args & {"--videos", "--transcripts", "--articles", "--pdfs", "--all"}):
        log(__doc__ or "")
        return 2

    log(f"seeded {n} sources from tools/sources.json")
    for s in sources.source_rows(con):
        heads = []
        if s["kind"].startswith("youtube") and (args & {"--videos", "--all"}):
            log(f"[{s['slug']}] videos")
            r = sync_videos(con, s, limit)
            heads.append(f"videos {r}")
        if s["kind"].startswith("youtube") and (args & {"--transcripts", "--all"}):
            log(f"[{s['slug']}] transcripts")
            heads.append(f"transcripts {sync_transcripts(con, s, limit)}")
        if s["kind"] in ("feed", "site") and (args & {"--articles", "--all"}):
            log(f"[{s['slug']}] articles")
            heads.append(f"articles {sync_articles(con, s, limit, min_words)}")
        if s["kind"] == "pdf" and (args & {"--pdfs", "--all"}):
            log(f"[{s['slug']}] pdf")
            try:
                heads.append(f"pdf {sync_pdfs(con, s)}")
            except Exception as e:
                heads.append(f"pdf error {e}")
        if heads:
            sources.mark_synced(con, s["id"])
            log("  -> " + " | ".join(heads))
    log("done: " + str(sources.stats(con)["items"]) + " items, "
        + str(sources.stats(con)["transcript_lines"]) + " caption lines")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
