# Trunk

A local-first library that turns what you read and watch into spaced-repetition cards.
Books, audiobooks, articles and videos sit on your own disk; the app plays them, keeps
your place, and — once a transcript exists — pulls short, quotable ideas out of them into
a review queue that shows each card again just before you would forget it.

No account, no cloud, no subscription. One Python file server, one SQLite database, and a
single-page app that installs to a phone home screen.

**Status:** a personal project, published because parts of it might be useful. The
library, player, resume, shelves, Thai deck and card queue all work. Automatic
transcription is wired up but not finished — see [Not built yet](#not-built-yet).

---

## What it does

* **One library for everything** — audio, video, EPUB, PDF. Folders become shelves; a
  book that sits beside its audiobook becomes the reading copy of that shelf.
* **Watch and listen in place** — HTML5 playback with per-item resume, speed and a sleep
  timer, plus a "continue where you left off" row.
* **Cards from what you actually heard** — every card keeps the exact words it came from
  and a locator back into the audio or the page.
* **Spaced repetition that admits uncertainty** — an interval grows only when you answer
  a card; nothing is scheduled from a guess.
* **Profiles** — more than one reader, separate progress and stars, and a child profile
  that never sees what an adult marked private.
* **A Thai deck** — 170 words with tone marks, IPA, pictures and locally generated audio.
* **Offline** — a service worker caches the shell; saved items play from the cache.

## Requirements

* Python 3.11+ (developed on 3.12). The app itself needs no third-party packages.
* `ffmpeg` / `ffprobe` — media import, durations, poster frames, web copies.
* Optional: `yt-dlp` for YouTube sources, `faster-whisper` for transcripts,
  `piper-tts` for word audio, an OpenAI-compatible endpoint for distillation.

## Quick start

```bash
git clone https://github.com/<you>/trunk.git
cd trunk
python3 tools/seed_demo.py        # about 14 MB of public-domain media + the word list
./run.sh                          # http://localhost:8790
```

`seed_demo.py` downloads only public-domain and openly licensed material:

| Source | What | Licence |
| --- | --- | --- |
| [LibriVox](https://librivox.org) | Sun Tzu, *The Art of War* — three parts | public domain |
| [Project Gutenberg](https://www.gutenberg.org/ebooks/132) | the same book as EPUB, beside the audio | public domain |
| [Blender Foundation](https://www.youtube.com/watch?v=aqz-KE-bpKQ) | *Big Buck Bunny* | CC BY 3.0 |

It creates the database, one profile and the 170-word deck, then registers the files
through the same importer you would use for your own media, so the demo library behaves
like a real one: shelves from folders, the book paired with its audio, resume, playback.

```bash
python3 tools/seed_demo.py --check    # only prove the URLs still answer
python3 tools/seed_demo.py --all      # also Kafka's The Metamorphosis
```

To use your own files:

```bash
python3 tools/import_media.py /path/to/audiobooks /path/to/video
python3 tools/import_epub.py book.epub                  # copies into media/books
python3 tools/import_epub.py book.epub --in-place       # or leave it where it is
```

Tests (each builds its own temporary database):

```bash
python3 tools/test_shelves.py     # 21 tests: shelf rules, sections, companions, progress
python3 tools/test_feed.py        # 22 tests: card feed scoring, marks, review scheduling
```

## Transcripts and cards

A card needs a transcript. For YouTube items, captions come from `yt-dlp`; for local
files, queue a whisper job:

```bash
python3 tools/transcribe.py --queue          # needs faster-whisper installed
python3 tools/distill.py --item 12 --backend local
```

`distill.py` asks an OpenAI-compatible model for claims plus the exact quote behind each
one, and `tools/score_cards.py` rates them so the feed is not everything at once. No
model is bundled: point it at whatever you run (`TRUNK_LLM_*` below).

`sources.py` is the gate that keeps cards honest — a card's quote is matched against the
transcript (or article body) with `difflib`, rejected under 0.92 similarity, and the
match position is stored as the card's locator. Cards cannot be invented.

`tools/sync_sources.py` walks `tools/sources.json` and registers new uploads, articles
and PDFs. Edit that file to list the channels, feeds and sites you follow:

```bash
python3 tools/sync_sources.py --list
python3 tools/sync_sources.py --all
```

## Thai deck

`data/dictionary.json` holds the words: Thai spelling, English gloss, IPA and tones from
[TLTK](https://pypi.org/project/tltk/), a romanisation, a category and an OpenMoji
picture. The audio is not in the repository; generate it locally:

```bash
uv venv ~/.config/trunk/tts
uv pip install --python ~/.config/trunk/tts/bin/python piper-tts
TRUNK_PIPER_TH=~/voices/th_TH-tsync2-medium.onnx \
TRUNK_PIPER_EN=~/voices/en_US-amy-medium.onnx \
  ~/.config/trunk/tts/bin/python tools/make_word_audio.py
```

Voices: [piper-voices](https://huggingface.co/rhasspy/piper-voices), Thai
`th/th_TH/tsync2/medium` and English `en/en_US/amy/medium`. `tools/expand_dict.py` grows
the list from a frequency corpus plus a Wiktionary extract; it needs `tltk` and the two
optional corpus files named below.

Known limitation: Piper's Thai voice keeps tones 1/2/3/5 within about a semitone of each
other and "rising" barely rises on an isolated syllable. Fine for vocabulary; for tone
drills use recordings of a native speaker.

## Configuration

Environment variables only; there is no config file to learn.

| Variable | Default | Meaning |
| --- | --- | --- |
| `PORT` / `HOST` | `8790` / `0.0.0.0` | where `run.sh` listens |
| `TRUNK_DB` | `data/trunk.db` | database path |
| `TRUNK_PROFILE_NAME` | `Me` | name of the profile created on first run |
| `TRUNK_PIPER_TH` | — | Thai voice `.onnx` for `tools/make_word_audio.py` |
| `TRUNK_PIPER_EN` | — | English voice `.onnx` |
| `TRUNK_LLM_BASE` | — | OpenAI-compatible base URL for distillation |
| `TRUNK_LLM_KEY` | — | its API key, if it wants one |
| `TRUNK_LLM_MODEL` | — | model name |
| `TRUNK_LLM_CONFIG` | `~/.config/trunk/llm.json` | optional per-provider settings |
| `TRUNK_NUDGE_SUBJECT` | — | `mailto:` for web-push subscriptions |
| `TRUNK_YTDLP` | `yt-dlp` on `PATH` | yt-dlp binary to use |
| `TRUNK_TH_FREQ`, `TRUNK_KAIKKI_TH` | — | optional inputs for `tools/expand_dict.py` |

## How it works

```
app.py            HTTP server, JSON API, static files, Range requests for media
db.py             schema, migrations, first-run seeding of profiles and words
shelves.py        item rows -> shelves: folders, sections, progress, companions
sources.py        one row per creator; upsert_item() for anything the web brings in
feed.py           the card feed: what to show, what to hide, what is due
drive.py          Google Drive listing (optional; the library works from disk alone)
tools/            importers, transcriber, distiller, seed and test scripts
static/           the single-page app, service worker, icons
```

The database is the whole state: `items` (what exists), `sources` (who made it), `cards`
(claims plus their source quote), `reviews` (interval per profile per card), `words` and
`word_state` (the Thai deck). Progress is keyed by profile, so two phones do not share a
place in a book just because they share a network.

Shelf rules, because they are the part that surprises people:

* one folder is one shelf; `Module 3`-style names become sections of their parent;
* a root folder called `books`/`audio`/`music` is a catch-all, so its items stand alone;
* an EPUB or PDF beside playable items is that shelf's book — shown once, not counted as
  another lesson;
* anything without a file path (a video, an article) is shelved by its source.

## Not built yet

* **Automatic transcription is unfinished.** `tools/transcribe.py` queues jobs and the
  schema tracks state, but no speech model is bundled; without one, local media produces
  no cards. YouTube captions are the working path.
* **No authentication.** It is built for a home network or behind a VPN, not the open
  internet. Do not expose `0.0.0.0:8790` to the world.
* **Push nudges** need `TRUNK_NUDGE_SUBJECT` and HTTPS; the signing and encryption are
  implemented here, but the scheduled sender is deliberately minimal.
* Drive sync is read-only and optional. Windows and macOS are untested.

## Credits

* [LibriVox](https://librivox.org) and [Project Gutenberg](https://www.gutenberg.org) —
  the demo library.
* [Piper](https://github.com/rhasspy/piper) (MIT) and
  [piper-voices](https://huggingface.co/rhasspy/piper-voices) (CC BY) — word audio.
* [OpenMoji](https://openmoji.org) (CC BY-SA 4.0) — the pictures in `static/img`.
* *Big Buck Bunny*, Blender Foundation, CC BY 3.0.

## Licence

MIT — see [LICENSE](LICENSE). The bundled word list keeps its own provenance (see
[Thai deck](#thai-deck)); the icons keep CC BY-SA 4.0.
