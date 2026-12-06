#!/usr/bin/python3
"""Give large or unusual audio a copy every browser can play.

Some sources are 32-bit float WAV, or simply enormous. Chrome will usually decode
them; iOS Safari often will not, and a 600 MB file is a miserable thing to pull over
a phone connection. This writes an AAC/m4a rendition into media/web/ and points the
item at it — the original is never touched, only read.

    python3 tools/make_web_audio.py --dry-run          # what it would convert
    python3 tools/make_web_audio.py                    # float/heavy audio only
    python3 tools/make_web_audio.py --ids 98,99 --bitrate 96k
"""

import argparse
import json
import os
import sqlite3
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
import db  # noqa: E402  (after sys.path)
DB = db.DB_PATH
WEB_DIR = os.path.join(HERE, "media", "web")

# Codecs a phone may refuse, or that are simply too big to stream.
SUSPECT = {"pcm_f32le", "pcm_s24le", "pcm_s32le", "pcm_f64le", "wma", "wmav2",
           "ac3", "dts", "ape", "tta"}
SAFE = {"mp3", "aac", "opus", "vorbis", "pcm_s16le", "pcm_u8"}   # every browser decodes these


def ffprobe(path):
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json",
         "-show_streams", "-show_format", path],
        capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        return None
    try:
        return json.loads(r.stdout)
    except ValueError:
        return None


def targets(con, ids, min_mb, everything, by_size):
    rows = con.execute(
        "SELECT id, path, bytes, meta FROM items WHERE path IS NOT NULL AND kind='audio'").fetchall()
    out = []
    for r in rows:
        meta = json.loads(r["meta"] or "{}")
        if ids and r["id"] not in ids:
            continue
        if meta.get("webcopy") and os.path.exists(os.path.join(HERE, meta["webcopy"])):
            continue
        codec = (meta.get("acodec") or "").lower()
        heavy = by_size and (r["bytes"] or 0) > min_mb * 1024 * 1024
        # never re-encode a codec that is already safe: mp3 -> aac only loses quality
        unsafe = codec not in SAFE and codec != ""
        if everything or heavy or unsafe:
            out.append((r["id"], r["path"], r["bytes"] or 0, codec, meta))
    return out


def duration_of(path):
    info = ffprobe(path) or {}
    try:
        return float(info.get("format", {}).get("duration") or 0)
    except (TypeError, ValueError):
        return 0.0


def convert(src_abs, item_id, bitrate, repair=True):
    """Encode to a temp name and rename only once it is whole.

    Writing straight to a98.m4a means a killed run leaves a file that looks
    finished (non-zero size) and every later run skips it.
    """
    os.makedirs(WEB_DIR, exist_ok=True)
    dest = os.path.join(WEB_DIR, f"a{item_id}.m4a")
    if os.path.exists(dest) and os.path.getsize(dest) > 0:
        return dest, "kept"
    tmp = os.path.join(WEB_DIR, f".a{item_id}.part.m4a")   # keeps .m4a so ffmpeg picks the muxer
    # Some of these WAVs are 32-bit float with NaN samples and no channel layout:
    # aac refuses them outright ("Error submitting audio frame to the encoder").
    # Clamping through int16 first drops the bad samples and declares a layout;
    # measured after the fact at peak -11 dB / RMS -27 dB, so the audio survives.
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", src_abs, "-vn", "-map", "0:a:0"]
    if repair:
        cmd += ["-af", "aresample=osf=s16", "-ac", "2"]
    cmd += ["-c:a", "aac", "-b:a", bitrate, "-movflags", "+faststart", tmp]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=7200)
    ok = (r.returncode == 0 and os.path.exists(tmp) and os.path.getsize(tmp) > 0)
    if ok:
        # a truncated copy that ffmpeg still wraps is the failure mode to catch
        src_s, out_s = duration_of(src_abs), duration_of(tmp)
        if src_s and out_s and abs(src_s - out_s) > max(5.0, src_s * 0.02):
            ok = False
            r = type("R", (), {"stderr": f"duration {out_s:.0f}s != source {src_s:.0f}s"})()
    if not ok:
        for f in (tmp, dest):
            if os.path.exists(f):
                os.remove(f)
        tail = (r.stderr or "").strip().splitlines()[-1:] or ["ffmpeg failed"]
        return None, tail[0]
    os.replace(tmp, dest)
    return dest, ("made (float samples clamped)" if repair else "made")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ids", default="", help="comma separated item ids")
    ap.add_argument("--by-size", action="store_true",
                    help="also convert safe codecs above --min-mb (lossy re-encode; opt in)")
    ap.add_argument("--min-mb", type=int, default=60, help="size threshold for --by-size")
    ap.add_argument("--bitrate", default="128k")
    ap.add_argument("--no-repair", action="store_true",
                    help="do not clamp float samples through int16 (only if the source is clean)")
    ap.add_argument("--everything", action="store_true", help="convert every audio item")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    ids = {int(x) for x in a.ids.split(",") if x.strip()} if a.ids else set()

    con = db.connect(DB)          # 30-second lock wait, same as the app
    todo = targets(con, ids, a.min_mb, a.everything, a.by_size)
    if not todo:
        print("every audio item already has a browser copy")
        return 0

    print(f"{len(todo)} audio item(s) need an m4a copy")
    total_in = total_out = 0
    for item_id, rel, size, codec, meta in todo:
        src = os.path.join(HERE, rel)
        mb = size / 1024 / 1024
        print(f"  {item_id:>4}  {mb:7.1f} MB  {codec or '?':10}  {os.path.basename(rel)[:52]}")
        total_in += size
        if a.dry_run:
            continue
        dest, how = convert(src, item_id, a.bitrate, repair=not a.no_repair)
        if not dest:
            print(f"        FAILED: {how}")
            continue
        info = ffprobe(dest) or {}
        streams = [s for s in info.get("streams", []) if s.get("codec_type") == "audio"]
        out_size = os.path.getsize(dest)
        total_out += out_size
        if not streams:
            print(f"        FAILED: no audio stream in the copy")
            os.remove(dest)
            continue
        meta = dict(meta)
        meta.update({"webcopy": os.path.relpath(dest, HERE),
                     "webcodec": streams[0].get("codec_name"),
                     "webbytes": out_size,
                     "webaudio": True,
                     "webrepaired": None if a.no_repair else "float samples clamped through int16"})
        con.execute("UPDATE items SET meta=? WHERE id=?", (json.dumps(meta), item_id))
        con.commit()
        print(f"        {how:4}  {out_size/1024/1024:7.1f} MB  "
              f"({100 * out_size / max(size, 1):.0f}% of the original)  "
              f"{float(info.get('format', {}).get('duration', 0)):.0f}s")

    if a.dry_run:
        print(f"\nwould convert {total_in/1024/1024:.0f} MB")
        return 0
    if total_in:
        print(f"\n{total_in/1024/1024:.0f} MB in, {total_out/1024/1024:.0f} MB of copies "
              f"({100 * total_out / max(total_in, 1):.0f}%)")
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
