#!/usr/bin/env python3
"""Speak the word list aloud: one WAV per word, Thai and English.

The page expects a clip at static/audio/<wav> for each row in data/dictionary.json.
They are not in the repository — they are generated, so every install can have them
without shipping megabytes of audio:

    python3 tools/make_word_audio.py             # missing clips only
    python3 tools/make_word_audio.py --force     # redo everything
    python3 tools/make_word_audio.py --words one,two,three

Voice files come from Piper (https://github.com/rhasspy/piper — MIT, voices CC BY):

    TRUNK_PIPER_TH=~/voices/th_TH-tsync2-medium.onnx
    TRUNK_PIPER_EN=~/voices/en_US-amy-medium.onnx

Thai: https://huggingface.co/rhasspy/piper-voices/tree/main/th/th_TH/tsync2/medium
English: https://huggingface.co/rhasspy/piper-voices/tree/main/en/en_US/amy/medium

`piper-tts` has to be importable by whichever python runs this script. For Thai it
also needs tltk (piper's Thai phonemizer uses it):

    uv venv ~/.config/trunk/tts && uv pip install --python ~/.config/trunk/tts/bin/python piper-tts
    ~/.config/trunk/tts/bin/python tools/make_word_audio.py

Known limitation: Piper's Thai voice keeps tones 1/2/3/5 within about a semitone of
each other, and "rising" does not rise much on an isolated syllable. Fine for learning
words; for tone drills use recordings of a native speaker instead.
"""

import argparse
import json
import os
import sys
import wave

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AUDIO = os.path.join(HERE, "static", "audio")
DICT = os.path.join(HERE, "data", "dictionary.json")


def load_voice(path, what):
    try:
        from piper import PiperVoice            # noqa: PLC0415 — optional dependency
    except ImportError:
        raise SystemExit(
            "piper is not importable by this python.\n"
            "  uv venv ~/.config/trunk/tts && uv pip install --python ~/.config/trunk/tts/bin/python piper-tts\n"
            "  ~/.config/trunk/tts/bin/python tools/make_word_audio.py")
    if not path or not os.path.exists(path):
        raise SystemExit(f"no {what} voice model: set {what.upper()} to a .onnx file")
    return PiperVoice.load(os.path.expanduser(path))


def speak(voice, text, dest):
    """Write one 22 kHz mono WAV. A half-written file must never look finished."""
    tmp = dest + ".part.wav"
    with wave.open(tmp, "wb") as w:
        first = True
        for chunk in voice.synthesize(text):
            if first:
                # set before any frame is written, or wave raises "channels not specified"
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(chunk.sample_rate)
                first = False
            w.writeframes(chunk.audio_int16_bytes)
    if first:
        os.remove(tmp)
        return False
    os.replace(tmp, dest)
    return True


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--force", action="store_true", help="regenerate clips that already exist")
    ap.add_argument("--words", default="", help="comma separated English words to limit to")
    ap.add_argument("--dict", default=DICT, help="word list to read (default data/dictionary.json)")
    a = ap.parse_args(argv)

    with open(a.dict, encoding="utf-8") as fh:
        words = json.load(fh)
    if a.words:
        keep = {w.strip().casefold() for w in a.words.split(",") if w.strip()}
        words = [w for w in words if (w.get("en") or "").casefold() in keep]
    if not words:
        print("nothing to do")
        return 1

    th_env = os.environ.get("TRUNK_PIPER_TH", "")
    en_env = os.environ.get("TRUNK_PIPER_EN", "")
    th = load_voice(th_env, "trunk_piper_th")
    en = load_voice(en_env, "trunk_piper_en") if en_env else None

    os.makedirs(AUDIO, exist_ok=True)
    made = skipped = failed = 0
    for w in words:
        for key, text, voice in (("wav", w.get("th"), th), ("enwav", w.get("en"), en)):
            name = w.get(key)
            if not name or not text or voice is None:
                continue
            dest = os.path.join(AUDIO, name)
            if os.path.exists(dest) and os.path.getsize(dest) > 1000 and not a.force:
                skipped += 1
                continue
            try:
                if speak(voice, text, dest):
                    made += 1
                    print("  %-14s %-28s %s" % (key, text, name))
                else:
                    failed += 1
                    print("  %-14s %-28s produced no audio" % (key, text))
            except Exception as exc:                # noqa: BLE001 — one bad word is not a stop
                failed += 1
                print("  %-14s %-28s %s" % (key, text, exc))
    print("\n%d made, %d already there, %d failed -> %s" % (made, skipped, failed, AUDIO))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
