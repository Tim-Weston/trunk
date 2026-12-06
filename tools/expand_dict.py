#!/usr/bin/env python3
"""Grow Trunk's Thai dictionary from the frequency list, not from a model.

Authorship split, same rule as build_trunk_dict.py:
  * Thai spelling  -> hermitdave FrequencyWords 2018 `th_50k.txt` (attested, ranked)
  * English gloss  -> kaikki.org Wiktionary extract (a dictionary, not a guess)
  * IPA + tones    -> TLTK (VISTEC lexicon)
  * Thai voice     -> Piper th_TH-tsync2-medium   English voice -> en_US-amy-medium

Usage:
    tools/expand_dict.py --dry-run            # print candidates, change nothing
    tools/expand_dict.py --add 60             # generate audio and insert 60 words

New rows land as verified=0 and level=2: sourced, but nobody has listened to
them yet — that is what the "need your ear" chip in the UI is counting.
"""
import argparse
import json
import os
import re
import sqlite3
import sys
import wave

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.environ.get("TRUNK_DB", os.path.join(HERE, "data", "trunk.db"))
DICT_JSON = os.path.join(HERE, "data", "dictionary.json")
AUDIO = os.path.join(HERE, "static", "audio")
# Optional inputs for --expand: a frequency list (one word per line) and the kaikki
# Thai dictionary export (JSONL). Without them the script still adds what it is given.
FREQ = os.environ.get("TRUNK_TH_FREQ", "")      # e.g. th_50k.txt
KAIKKI = os.environ.get("TRUNK_KAIKKI_TH", "")  # e.g. kaikki.org-dictionary-Thai.jsonl
TH_VOICE = os.environ.get("TRUNK_TH_VOICE", "")   # a piper Thai voice — check its data licence
EN_VOICE = os.environ.get("TRUNK_EN_VOICE", "")   # a piper English voice

TONE = {1: ("mid", "สามัญ"), 2: ("low", "เอก"), 3: ("falling", "โท"),
        4: ("high", "ตรี"), 5: ("rising", "จัตวา")}
POS_OK = {"noun", "verb", "adj", "adv", "num", "pron", "classifier", "intj", "prep", "conj"}
THAI = re.compile(r"^[\u0e00-\u0e7f]{2,8}$")
BAD_TAGS = {"archaic", "obsolete", "rare", "dialectal", "slang", "vulgar", "historical"}


def clean_gloss(sense):
    """One short, unambiguous English gloss, or None."""
    tags = set(sense.get("tags") or [])
    if tags & BAD_TAGS:
        return None
    glosses = sense.get("glosses") or []
    if not glosses:
        return None
    g = glosses[0].strip().rstrip(".")
    if not g or len(g) > 24:
        return None
    if "(" in g or ";" in g or "," in g or ":" in g or " or " in g:
        return None
    if not g.replace("-", "").replace(" ", "").isascii():
        return None
    if g[0].isupper():                      # proper nouns live in the `name` pos anyway
        return None
    return g


def _need(path, what):
    if not path:
        raise SystemExit(f"{what} is not set — see README (TRUNK_TH_FREQ / TRUNK_KAIKKI_TH)")
    return path


def load_kaikki(path):
    """word -> {gloss, pos} for words with exactly ONE clean English meaning.

    Thai is full of homographs (กับ = "with" but also a rare noun "trap";
    มี = "to have" but also the musical note "mi"). Wiktionary lists every
    etymology, so taking any single sense picks the wrong one often. Keeping
    only words whose whole entry set collapses to a single clean gloss trades
    a shorter list for cards that are actually right.
    """
    glosses, pos_of = {}, {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            if r.get("lang_code") != "th":
                continue
            pos = r.get("pos")
            if pos not in POS_OK:
                continue
            w = r.get("word") or ""
            if not THAI.match(w):
                continue
            for s in r.get("senses") or []:
                g = clean_gloss(s)
                if g:
                    glosses.setdefault(w, set()).add(g)
                    pos_of.setdefault(w, pos)
    return {w: {"gloss": next(iter(g)), "pos": pos_of[w]}
            for w, g in glosses.items() if len(g) == 1}


def candidates(limit_rank=4000, min_count=120):
    lex = load_kaikki(_need(KAIKKI, "the kaikki dictionary export"))
    con = sqlite3.connect(DB_PATH, timeout=30)
    have = {r[0] for r in con.execute("SELECT th FROM words")}
    have_gloss = {r[0].lower() for r in con.execute("SELECT en FROM words")}
    con.close()

    out, seen_gloss = [], set()
    with open(_need(FREQ, "the frequency list"), encoding="utf-8") as f:
        for rank, line in enumerate(f, start=1):
            if rank > limit_rank:
                break
            parts = line.split()
            if len(parts) != 2:
                continue
            w, count = parts[0], int(parts[1])
            if count < min_count or w in have or not THAI.match(w):
                continue
            hit = lex.get(w)
            if not hit:
                continue
            g = hit["gloss"]
            if hit["pos"] == "verb" and g.startswith("to "):
                g = g[3:]                        # match the bare-verb style of the seed list
            if g.lower() in have_gloss or g.lower() in seen_gloss:
                continue                         # one card per English meaning
            seen_gloss.add(g.lower())
            out.append({"th": w, "en": g, "pos": hit["pos"], "freq_rank": rank, "count": count})
    return out


def reviewed(path):
    """Hand-reviewed (thai, english, pos, level) pairs, ranked from the corpus."""
    rank = {}
    with open(_need(FREQ, "the frequency list"), encoding="utf-8") as f:
        for r, line in enumerate(f, start=1):
            parts = line.split()
            if len(parts) == 2:
                rank[parts[0]] = r
    con = sqlite3.connect(DB_PATH, timeout=30)
    have = {r[0] for r in con.execute("SELECT th FROM words")}
    con.close()
    out = []
    for th, en, pos, level in json.load(open(path, encoding="utf-8")):
        if th in have:
            continue
        if not THAI.match(th):
            print(f"  BAD SCRIPT {th}", file=sys.stderr)
            continue
        out.append({"th": th, "en": en, "pos": pos, "level": level,
                    "freq_rank": rank.get(th), "count": None})
    return out


def backfill_metadata():
    """Give the original curated words a frequency rank and level 1."""
    rank = {}
    with open(_need(FREQ, "the frequency list"), encoding="utf-8") as f:
        for r, line in enumerate(f, start=1):
            parts = line.split()
            if len(parts) == 2:
                rank.setdefault(parts[0], r)
    con = sqlite3.connect(DB_PATH, timeout=30)
    n = 0
    for wid, th in con.execute("SELECT id, th FROM words").fetchall():
        if th in rank:
            con.execute("UPDATE words SET freq_rank=COALESCE(freq_rank,?) WHERE id=?", (rank[th], wid))
            n += 1
    con.execute("UPDATE words SET level=1 WHERE level IS NULL AND verified=1")
    con.commit()
    print(f"backfilled freq_rank for {n} words", file=sys.stderr)
    con.close()


def tones_of(ipa):
    out = []
    for syl in [s for s in ipa.split(".") if s]:
        m = re.search(r"([1-5])\s*$", syl)
        if m:
            n = int(m.group(1))
            out.append({"n": n, "name": TONE[n][0], "th": TONE[n][1]})
    return out


def write_wav(voice, text, path):
    chunks = list(voice.synthesize(text))
    if not chunks:
        return False
    with wave.open(path, "wb") as w:
        w.setnchannels(getattr(chunks[0], "sample_channels", 1) or 1)
        w.setsampwidth(2)
        w.setframerate(chunks[0].sample_rate)
        for c in chunks:
            w.writeframes(c.audio_int16_bytes)
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--add", type=int, default=0, help="how many words to add")
    ap.add_argument("--max-rank", type=int, default=6000)
    ap.add_argument("--reviewed", help="JSON list of [thai, english, pos, level] pairs")
    ap.add_argument("--backfill", action="store_true", help="fill freq_rank/level on existing rows")
    args = ap.parse_args()

    if args.backfill:
        backfill_metadata()

    cands = reviewed(args.reviewed) if args.reviewed else candidates(limit_rank=args.max_rank)
    print(f"{len(cands)} candidates after filtering", file=sys.stderr)
    if args.dry_run:
        for i, c in enumerate(cands[:40], start=1):
            print(f"{i:3} {c['th']:<10} {c['en']:<18} {c['pos']:<10} rank {c['freq_rank']:<5} count {c['count']}")
        return 0
    if not args.add:
        print("nothing to do — pass --add N or --dry-run", file=sys.stderr)
        return 2

    from tltk.nlp import th2ipa
    from piper import PiperVoice

    con = sqlite3.connect(DB_PATH, timeout=30)
    next_id = (con.execute("SELECT MAX(id) FROM words").fetchone()[0] or 0) + 1
    th_voice = en_voice = None
    os.makedirs(AUDIO, exist_ok=True)
    rows = json.load(open(DICT_JSON, encoding="utf-8"))

    added, skipped = [], []
    for c in cands:
        if len(added) >= args.add:
            break
        ipa = th2ipa(c["th"]).replace("<s/>", "").strip()
        if not ipa or not re.search(r"[1-5]", ipa):
            skipped.append((c["th"], "no TLTK tone"))
            continue
        if th_voice is None:
            th_voice, en_voice = PiperVoice.load(TH_VOICE), PiperVoice.load(EN_VOICE)
        wid = next_id + len(added)
        wav, enwav = f"w{wid:03d}.wav", f"w{wid:03d}_en.wav"
        if not write_wav(th_voice, c["th"], os.path.join(AUDIO, wav)):
            skipped.append((c["th"], "thai audio failed"))
            continue
        if not write_wav(en_voice, c["en"], os.path.join(AUDIO, enwav)):
            enwav = None
        row = {"id": wid, "th": c["th"], "en": c["en"], "cat": None, "ipa": ipa,
               "tones": tones_of(ipa), "wav": wav, "enwav": enwav, "img": None,
               "pos": c["pos"], "level": c.get("level", 2), "freq_rank": c["freq_rank"], "verified": 0}
        rows.append(row)
        con.execute(
            """INSERT INTO words(id,th,en,ipa,roman,cat,tones,tone_n,wav,enwav,img,verified,pos,level,freq_rank)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,0,?,?,?)""",
            (wid, c["th"], c["en"], ipa, None, None, json.dumps(tones_of(ipa), ensure_ascii=False),
             (tones_of(ipa) or [{}])[0].get("n"), wav, enwav, None, c["pos"],
             c.get("level", 2), c["freq_rank"]),
        )
        added.append((c["th"], c["en"], ipa))

    # romanise the new rows with the same fixed mapping the app uses
    sys.path.insert(0, HERE)
    import db
    con.commit()
    con.close()
    con = db.connect(DB_PATH)          # row_factory + WAL, as the app sees it
    db.migrate(con)
    con.commit()
    # seed JSON is rebuilt from the DB so a fresh install matches this one
    rows = [{k: r[k] for k in ("id", "th", "en", "ipa", "roman", "cat", "tones",
                               "wav", "enwav", "img", "verified", "pos", "level", "freq_rank")}
            for r in con.execute("SELECT * FROM words ORDER BY id")]
    con.close()

    with open(DICT_JSON, "w", encoding="utf-8") as f:
        json.dump(rows, f, ensure_ascii=False, separators=(",", ":"))
    print(f"added {len(added)} words; skipped {len(skipped)}")
    for th, en, ipa in added:
        print(f"  {th:<10} {en:<18} {ipa}")
    for th, why in skipped:
        print(f"  SKIP {th}: {why}")
    return 0


if __name__ == "__main__":
    sys.exit(main())