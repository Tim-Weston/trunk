#!/usr/bin/env python3
"""Register local audio/video files as Trunk items so they play and can be kept offline.

  python3 tools/import_media.py                    # scan the default media roots
  python3 tools/import_media.py --dry-run          # show what would be added
  python3 tools/import_media.py "media/USB Drive(D)/Music" --limit 5

Scan-Never-Move: files are read where they lie, never copied, renamed or touched.
Each item gets size, duration, a poster frame (video) and a short content hash so
the same recording stored twice is only registered once.

These items have no transcript, so they cannot produce cards until ASR exists —
they are here to be watched, listened to, resumed, and saved to a phone.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

import db  # noqa: E402
import sources  # noqa: E402

DB = db.DB_PATH
MEDIA_ROOT = os.environ.get("TRUNK_MEDIA", os.path.join(HERE, "media"))
DEFAULT_ROOTS = [MEDIA_ROOT]
THUMBS = os.path.join(HERE, "static", "img")

VIDEO_EXT = {".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi"}
AUDIO_EXT = {".mp3", ".wav", ".m4a", ".ogg", ".opus", ".flac", ".aac"}
SKIP_DIRS = {"_not-needed", "$RECYCLE.BIN", "System Volume Information", "node_modules", ".git"}
GENERIC = {"music", "movies", "media", "audio", "video", "videos",
           "_media-no-transcript", "usb drive(d)", "trunk"}
GENERIC_RX = re.compile(r"^(module|week|lesson|part|day|chapter|session|cd|disc)\s*\d*$", re.I)
MONTH_DAY = re.compile(r"\b\d{1,2}[-.]\d{1,2}[-.]\d{2,4}\b")
NUM_PREFIX = re.compile(r"^\d+[_\- ]+")
SPACES = re.compile(r"\s+")


def tidy(stem: str) -> str:
    """'23664108_16355218820854_Money_Vibration_Rest' → 'Money Vibration Rest'."""
    t = stem
    for _ in range(3):                       # some exports carry two numeric prefixes
        t = NUM_PREFIX.sub("", t)
    t = t.replace("_", " ").replace(".", " ")
    t = MONTH_DAY.sub(" ", t)
    t = SPACES.sub(" ", t).strip(" -–")
    if t and t == t.lower():                 # don't touch deliberate casing
        t = " ".join(w.capitalize() if w.islower() else w for w in t.split())
    return t or stem


def author_of(path: str, roots: list[str]) -> str | None:
    """Nearest folder that names a person or collection, not a generic bucket."""
    stop = {os.path.realpath(r) for r in roots}
    d = os.path.dirname(os.path.abspath(path))
    while os.path.realpath(d) not in stop and os.path.dirname(d) != d:
        name = os.path.basename(d)
        low = name.strip().lower()
        if low not in GENERIC and not GENERIC_RX.match(low) and not low.isdigit():
            return name
        d = os.path.dirname(d)
    return None


def probe(path: str) -> dict:
    """Duration, dimensions and stream kinds in one ffprobe call."""
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         "format=duration:stream=codec_type,codec_name,width,height,duration:stream_disposition=attached_pic",
         "-of", "json", path],
        capture_output=True, text=True, timeout=120).stdout
    try:
        d = json.loads(out or "{}")
    except json.JSONDecodeError:
        return {}
    streams = d.get("streams", [])
    # a still cover image is not a video: mp3/wav carry one as a "video" stream
    real = [s for s in streams if s.get("codec_type") == "video"
            and not (s.get("disposition") or {}).get("attached_pic")]
    vid = real[0] if real else None
    aud = next((s for s in streams if s.get("codec_type") == "audio"), None)
    try:
        dur = float(d.get("format", {}).get("duration") or 0)
    except (TypeError, ValueError):
        dur = 0.0
    return {"duration_s": int(round(dur)),
            "video": bool(vid), "audio": bool(aud),
            "cover": any((s.get("disposition") or {}).get("attached_pic")
                         for s in streams if s.get("codec_type") == "video"),
            "w": (vid or {}).get("width"), "h": (vid or {}).get("height"),
            "vcodec": (vid or {}).get("codec_name"),
            "acodec": (aud or {}).get("codec_name")}


def head_hash(path: str, limit: int = 2 << 20) -> str:
    """Hash the first 2 MB — full hashing 14 GB of video is pointless."""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        h.update(fh.read(limit))
    return h.hexdigest()[:16]


def poster(path: str, ext_id: str, info: dict) -> str | None:
    """One frame as the library thumbnail; returns the file name under /img/."""
    if not info.get("video") or not info.get("w"):
        return None
    os.makedirs(THUMBS, exist_ok=True)
    name = f"thumb_{ext_id}.jpg"
    dest = os.path.join(THUMBS, name)
    if os.path.exists(dest) and os.path.getsize(dest) > 0:
        return name
    at = max(1, min(10, int((info.get("duration_s") or 10) * 0.1)))
    r = subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-ss", str(at), "-i", path,
         "-frames:v", "1", "-vf", "scale=480:-2", "-q:v", "4", dest],
        capture_output=True, text=True, timeout=180)
    if r.returncode != 0 or not os.path.exists(dest) or os.path.getsize(dest) == 0:
        if os.path.exists(dest):
            os.remove(dest)
        return None
    return name


AUDIO_OK_EXT = {".mp3", ".m4a", ".aac", ".wav", ".ogg", ".oga", ".opus", ".flac"}
VIDEO_OK_EXT = {".mp4", ".m4v", ".mov", ".webm"}
VIDEO_OK_CODEC = {"h264", "vp8", "vp9", "av1", "av01"}
AUDIO_OK_CODEC = {"aac", "mp3", "opus", "vorbis", "flac", "alac",
                  "pcm_s16le", "pcm_s24le", "pcm_u8", "pcm_f32le", "pcm_s32le"}


def compat(path: str, info: dict) -> str:
    """What it takes to play this in a browser: 'ok' | 'remux' | 'transcode'.

    remux = same streams in an mp4 wrapper (fast, lossless).
    transcode = the codec itself is not supported (hevc, ac3, wma).
    """
    ext = os.path.splitext(path)[1].lower()
    audio_only = info.get("audio") and not info.get("video")
    if audio_only:
        if ext in AUDIO_OK_EXT:
            return "ok" if (info.get("acodec") in AUDIO_OK_CODEC or not info.get("acodec")) else "transcode"
        return "transcode" if ext in {".wma", ".aiff", ".aif", ".amr"} else "remux"
    if ext in VIDEO_OK_EXT:
        if info.get("vcodec") and info["vcodec"] not in VIDEO_OK_CODEC:
            return "transcode"
        if info.get("acodec") and info["acodec"] not in AUDIO_OK_CODEC:
            return "transcode"
        return "ok"
    return "remux"


def web_copy(path: str, ext_id: str) -> str | None:
    """Copy the streams into an mp4 the browser will open, without re-encoding."""
    dest_dir = os.path.join(HERE, "media", "web")
    os.makedirs(dest_dir, exist_ok=True)
    name = f"{ext_id}.mp4"
    dest = os.path.join(dest_dir, name)
    if os.path.exists(dest) and os.path.getsize(dest) > 0:
        return os.path.relpath(dest, HERE)
    r = subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-i", path, "-map", "0:v:0?", "-map", "0:a:0?",
         "-c", "copy", "-movflags", "+faststart", dest],
        capture_output=True, text=True, timeout=1800)
    if r.returncode != 0 or not os.path.exists(dest) or os.path.getsize(dest) == 0:
        if os.path.exists(dest):
            os.remove(dest)
        return None
    return os.path.relpath(dest, HERE)


def walk(roots: list[str]):
    for root in roots:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
            for fn in filenames:
                ext = os.path.splitext(fn)[1].lower()
                if ext in VIDEO_EXT or ext in AUDIO_EXT:
                    yield os.path.join(dirpath, fn)


def local_source(con: sqlite3.Connection) -> int:
    # 'media' has to fit the sources.kind CHECK before anything is inserted, and the
    # rebuild has to happen here rather than in main(): this runs first.
    if sources.ensure_source_kinds(con):
        print("sources table rebuilt to allow the 'media' kind")
    row = con.execute("SELECT id FROM sources WHERE slug='local-media'").fetchone()
    if row:
        return row[0]
    cur = con.execute(
        """INSERT INTO sources (slug,name,kind,url,lang,share,enabled,max_backlog,notes,created_at)
           VALUES ('local-media','Local library — audio and video','media','file://media','en',0,1,0,
                   'Local files scanned in place; no transcript yet, so no cards',?)""",
        (int(time.time()),))
    con.commit()
    return int(cur.lastrowid)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("roots", nargs="*", default=None)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--no-thumbs", action="store_true")
    ap.add_argument("--remux", action="store_true",
                    help="also make browser-playable mp4 copies of mkv/avi files")
    ap.add_argument("--recheck", action="store_true",
                    help="re-probe files already registered and fix kind, sizes, compatibility")
    a = ap.parse_args(argv)
    roots = [os.path.abspath(r) for r in (a.roots or DEFAULT_ROOTS)]
    con = db.connect(DB)          # 30-second lock wait, same as the app
    sid = local_source(con) if not a.dry_run else 0

    known = {}
    for r in con.execute("SELECT path, ext_id, id FROM items WHERE path IS NOT NULL"):
        if r["path"]:
            known[os.path.relpath(os.path.join(HERE, r["path"]), HERE)] = (r["ext_id"], r["id"])
    by_hash = {v[0]: v[1] for v in known.values() if v[0]}

    added = refreshed = skipped = dupes = thumbs = 0
    total_bytes = 0
    todo = list(walk(roots))
    if a.limit:
        todo = todo[:a.limit]
    print(f"{len(todo)} candidate files under {', '.join(roots)}")
    t0 = time.time()
    for i, path in enumerate(todo, 1):
        rel = os.path.relpath(path, HERE)
        if rel in known:
            if not a.recheck:
                skipped += 1
                continue
            info = probe(path)
            if not info:
                skipped += 1
                continue
            kind = "video" if info.get("video") else "audio"
            fit = compat(path, info)
            # A re-probe must not discard a rendition another tool built. The meta
            # dict below is written whole, so anything not carried over is lost.
            row = con.execute("SELECT meta FROM items WHERE id=?", (known[rel][1],)).fetchone()
            ex = json.loads((row["meta"] if row and row["meta"] else "{}") or "{}")
            keep = {k: ex[k] for k in ("webcopy", "webcodec", "webbytes", "webaudio", "webrepaired")
                    if ex.get(k) and (k != "webcopy"
                                      or os.path.exists(os.path.join(HERE, ex["webcopy"])))}
            copy = keep.get("webcopy")
            if not copy and a.remux and fit != "ok":
                copy = web_copy(path, known[rel][0])
            meta = {**{k: info.get(k) for k in ("w", "h", "vcodec", "acodec", "cover")},
                    "play": "ok" if (fit == "ok" or copy) else fit, "webcopy": copy}
            meta.update({k: v for k, v in keep.items() if k != "webcopy"})
            con.execute("""UPDATE items SET kind=?, bytes=?, duration_s=?,
                             thumb=COALESCE(thumb, ?), meta=? WHERE path=?""",
                        (kind, os.path.getsize(path), info.get("duration_s"),
                         poster(path, known[rel][0], info), json.dumps(meta), rel))
            con.commit()
            refreshed += 1
            print(f"  ~ {kind:5} {tidy(os.path.splitext(os.path.basename(path))[0])[:55]:55} play={fit}")
            continue
        size = os.path.getsize(path)
        info = probe(path)
        if not info:
            print(f"  ! unreadable: {rel}")
            skipped += 1
            continue
        ext_id = head_hash(path)
        if ext_id in by_hash:
            print(f"  = duplicate of item {by_hash[ext_id]}: {rel}")
            dupes += 1
            continue
        kind = "video" if info.get("video") else "audio"
        title = tidy(os.path.splitext(os.path.basename(path))[0])
        author = author_of(path, roots)
        thumb = None if a.no_thumbs else poster(path, ext_id, info)
        if a.dry_run:
            print(f"  + {kind:5} {title[:60]:60} {size/1e6:7.1f} MB "
                  f"{(info.get('duration_s') or 0)/60:6.1f} min  {author or ''}")
            added += 1
            total_bytes += size
            continue
        fit = compat(path, info)
        copy = web_copy(path, ext_id) if (a.remux and fit != "ok") else None
        item_id, created = sources.upsert_item(
            con, sid, ext_id=ext_id, title=title, kind=kind, author=author,
            path=rel, bytes=size, duration_s=info.get("duration_s"),
            thumb=thumb, transcript_state="none", distill_state="idle")
        con.execute("UPDATE items SET meta=? WHERE id=?",
                    (json.dumps({**{k: info.get(k) for k in ("w", "h", "vcodec", "acodec", "cover")},
                                 "play": "ok" if (fit == "ok" or copy) else fit,
                                 "webcopy": copy}), item_id))
        con.commit()
        added += created
        refreshed += (not created)
        thumbs += bool(thumb)
        total_bytes += size
        if i % 10 == 0 or i == len(todo):
            print(f"  … {i}/{len(todo)}  ({added} new, {dupes} dupes)  {time.time()-t0:.0f}s", flush=True)

    print(f"\n{'would add' if a.dry_run else 'added'} {added} items, {refreshed} refreshed, "
          f"{dupes} duplicate, {skipped} already known")
    print(f"  {total_bytes/1e9:.2f} GB of media, {thumbs} poster frames")
    if not a.dry_run:
        rows = con.execute("SELECT kind, COUNT(*) n FROM items WHERE path IS NOT NULL "
                           "GROUP BY kind ORDER BY n DESC").fetchall()
        print("  library now: " + ", ".join(f"{r['n']} {r['kind']}" for r in rows))
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
