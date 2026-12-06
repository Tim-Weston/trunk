"""Transcribe local audio and video with Whisper, on the CPU, so they can make cards.

    python3 tools/transcribe.py --queue      # needs faster-whisper installed
    ... --item 219            # one item
    ... --queue --until 06:30 # stop before starting anything that would not finish by then
    ... --queue --dry-run     # show the order, change nothing

Order: what you are part-way into first, then the rest of those series, then
everything else. Each transcript is also written to data/transcripts/<sha256>.vtt,
keyed by the file's own content, so a file is never transcribed twice: a renamed,
moved or re-imported copy reuses it, and so would a second machine.

Lines go into the same transcripts table as YouTube captions (kind='asr'), so search,
the quote gate in distill.py and card locators work unchanged. The originals are only
read (ffmpeg decodes them); nothing in the library is ever written.

Settings (environment):
    TRUNK_WHISPER_MODEL    small.en (default; ~10x realtime on 12 threads). Use a
                           multilingual model (small, medium) for non-English audio.
    TRUNK_WHISPER_THREADS  8
"""
from __future__ import annotations

import argparse
import hashlib
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import db  # noqa: E402

MODEL = os.environ.get("TRUNK_WHISPER_MODEL", "small.en")
THREADS = int(os.environ.get("TRUNK_WHISPER_THREADS", "8"))
MODEL_DIR = os.path.join(HERE, "models", "whisper")
VTT_DIR = os.path.join(os.path.dirname(os.path.abspath(db.DB_PATH)), "transcripts")
LOCK = os.path.join(os.path.dirname(os.path.abspath(db.DB_PATH)), "transcribe.lock")
SPEED = 6.0            # cautious realtime factor for --until; measured ~10x for small.en


def sha256_of(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(4 << 20), b""):
            h.update(block)
    return h.hexdigest()


def candidates(con, retry: bool) -> list[dict]:
    states = "('none','failed')" if retry else "('none')"
    rows = [dict(r) for r in con.execute(
        f"""SELECT id, kind, title, path, duration_s, sha256 FROM items
             WHERE kind IN ('audio','video') AND coalesce(path,'')<>''
               AND binned_at IS NULL AND coalesce(duration_s,0)>0
               AND transcript_state IN {states}""")]
    prog = {r[0]: r[1] for r in con.execute(
        "SELECT item_id, max(updated_at) FROM progress GROUP BY item_id")}
    folders: dict[str, int] = {}
    for r in con.execute("SELECT i.path, p.updated_at FROM progress p JOIN items i ON i.id=p.item_id "
                         "WHERE coalesce(i.path,'')<>''"):
        f = os.path.dirname(r[0])
        folders[f] = max(folders.get(f, 0), r[1])

    def rank(it):
        f = os.path.dirname(it["path"])
        if it["id"] in prog:
            return (0, -prog[it["id"]], it["path"])          # part-way: latest first
        if f in folders:
            return (1, -folders[f], it["path"])              # the rest of those series, in order
        return (2, 0, it["path"])
    return sorted(rows, key=rank)


def read_vtt(path: str) -> list[tuple[int, str]]:
    out, start = [], None
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if "-->" in line:
                hms = line.split("-->")[0].strip()
                h, m, s = hms.split(":")
                start = int((int(h) * 3600 + int(m) * 60 + float(s)) * 1000)
            elif line and start is not None and not line.startswith("WEBVTT"):
                out.append((start, line))
                start = None
    return out


def _ts(ms: int) -> str:
    s, ms = divmod(int(ms), 1000)
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


def write_vtt(path: str, segs: list[tuple[int, int, str]], lang: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".part"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(f"WEBVTT\nKind: asr\nLanguage: {lang}\n\n")
        for a, b, text in segs:
            f.write(f"{_ts(a)} --> {_ts(b)}\n{text}\n\n")
    os.replace(tmp, path)


_MODEL = None


def whisper(path: str):
    """(segments [(start_ms, end_ms, text)], language) for one file."""
    global _MODEL
    import numpy as np
    from faster_whisper import WhisperModel
    if _MODEL is None:
        _MODEL = WhisperModel(MODEL, device="cpu", compute_type="int8",
                              cpu_threads=THREADS, download_root=MODEL_DIR)
    # ffmpeg decodes anything Trunk can play; PyAV's bundled decoder is not relied on
    raw = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-i", path, "-vn",
                          "-f", "s16le", "-ac", "1", "-ar", "16000", "-"],
                         capture_output=True, check=True).stdout
    audio = np.frombuffer(raw, np.int16).astype(np.float32) / 32768.0
    segs, info = _MODEL.transcribe(audio, vad_filter=True, beam_size=5)
    out = [(int(s.start * 1000), int(s.end * 1000), s.text.strip()) for s in segs if s.text.strip()]
    return out, info.language


def store(con, item_id: int, segs: list[tuple[int, str]], lang: str) -> int:
    con.execute("DELETE FROM transcripts WHERE item_id=? AND kind='asr'", (item_id,))
    n, last = 0, -1
    for start, text in segs:
        start = max(start, last + 1)                   # start_ms is unique per item
        con.execute("INSERT INTO transcripts(item_id,start_ms,text,lang,kind) VALUES(?,?,?,?, 'asr')",
                    (item_id, start, text, lang))
        last, n = start, n + 1
    con.execute("UPDATE items SET transcript_state='fetched', caption_kind='asr' WHERE id=?", (item_id,))
    return n


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--item", type=int)
    ap.add_argument("--queue", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--until", help="HH:MM local; don't start an item that would end after it")
    ap.add_argument("--retry", action="store_true", help="include items that failed before")
    ap.add_argument("--distill", action="store_true",
                    help="make cards from each new transcript straight away (tools/distill.py, local model)")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    if not (a.item or a.queue):
        ap.error("pick --item or --queue")

    try:
        fd = os.open(LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
    except FileExistsError:
        pid = open(LOCK).read().strip()
        if pid.isdigit() and os.path.exists(f"/proc/{pid}"):
            print(f"another transcribe run is going (pid {pid})", file=sys.stderr)
            return 1
        os.remove(LOCK)                                 # stale lock from a killed run
        return main()

    try:
        con = db.connect()
        if a.item:
            items = [dict(r) for r in con.execute(
                "SELECT id, kind, title, path, duration_s, sha256 FROM items WHERE id=?", (a.item,))]
        else:
            items = candidates(con, a.retry)
        if a.limit:
            items = items[:a.limit]
        total = sum(it["duration_s"] or 0 for it in items)
        print(f"{len(items)} to transcribe, {total / 3600:.1f} h of audio, model {MODEL}", flush=True)
        if a.dry_run:
            for it in items:
                print(f"  [{it['id']}] {it['kind']:5} {it['duration_s'] // 60:4} min  {it['title'][:60]}")
            return 0

        stop_at = None
        if a.until:
            hh, mm = (int(x) for x in a.until.split(":"))
            t = time.localtime()
            stop_at = time.mktime((t.tm_year, t.tm_mon, t.tm_mday, hh, mm, 0, 0, 0, -1))
            if stop_at < time.time():
                stop_at += 86400                          # 06:30 means tomorrow morning

        done = 0
        for it in items:
            if stop_at and time.time() + (it["duration_s"] or 0) / SPEED > stop_at:
                print(f"  stopping: [{it['id']}] would not finish by {a.until}", flush=True)
                break
            src = os.path.realpath(os.path.join(HERE, it["path"]))
            if not os.path.isfile(src):
                print(f"  [{it['id']}] missing file, skipped", flush=True)
                continue
            t0 = time.time()
            try:
                sha = it["sha256"] or sha256_of(src)
                if not it["sha256"]:
                    con.execute("UPDATE items SET sha256=? WHERE id=?", (sha, it["id"]))
                    # commit now: an open write here would hold the database for the whole
                    # Whisper run (minutes), so the app's position saves and distill's
                    # card inserts fail with "database is locked"
                    con.commit()
                vtt = os.path.join(VTT_DIR, sha + ".vtt")
                if os.path.exists(vtt):
                    lines = read_vtt(vtt)
                    lang = next((ln.split(":", 1)[1].strip() for ln in open(vtt, encoding="utf-8")
                                 if ln.startswith("Language:")), "en")
                    how = "reused"
                else:
                    segs, lang = whisper(src)
                    write_vtt(vtt, segs, lang)
                    lines = [(s, t) for s, _, t in segs]
                    how = MODEL
                n = store(con, it["id"], lines, lang)
                con.commit()
                done += 1
                secs = time.time() - t0
                print(f"  [{it['id']}] {n} lines, {lang}, {how}, "
                      f"{(it['duration_s'] or 0) / max(secs, 0.1):.1f}x  {it['title'][:50]}", flush=True)
                if a.distill and n:
                    # stdlib-only tool, so the system python runs it; a failure here
                    # leaves the transcript in place and distill_state='idle' for next time
                    r = subprocess.run(["/usr/bin/python3", os.path.join(HERE, "tools", "distill.py"),
                                        "--item", str(it["id"])], capture_output=True, text=True,
                                       timeout=3600)
                    tail = [ln for ln in (r.stdout or "").splitlines() if "cards stored" in ln]
                    print("    cards: " + (tail[-1].strip() if tail else f"distill exit {r.returncode}"),
                          flush=True)
            except Exception as e:                       # noqa: BLE001 — one bad file never stops the night
                con.rollback()
                con.execute("UPDATE items SET transcript_state='failed' WHERE id=?", (it["id"],))
                con.commit()
                print(f"  [{it['id']}] FAILED: {str(e)[-200:]}", flush=True)
        print(f"transcribed {done}", flush=True)
        con.close()
        return 0
    finally:
        try:
            os.remove(LOCK)
        except OSError:
            pass


if __name__ == "__main__":
    sys.exit(main())
