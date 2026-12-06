#!/usr/bin/env python3
"""Score every card 0..10, and collapse cards that say the same thing.

The feed only has to answer one question — is this worth two minutes of your
attention — so the score and the reason for it are written down next to the card
rather than recomputed on every request. Two cards that share most of their
words are one card; the newer one is kept out of the feed by `dup_of`, never
deleted, so a mistake in the merge is always visible and undoable.

    python3 tools/score_cards.py --all                 # the whole library
    python3 tools/score_cards.py --items 310 308       # just these items
    python3 tools/score_cards.py --all --limit 200     # a first pass
    python3 tools/score_cards.py --all --dry-run       # report, write nothing

Called with no arguments by distill.py at the end of each run, scoped to the
items that run just enriched.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
from collections import defaultdict

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "tools"))

import db      # noqa: E402
import distill  # noqa: E402

BATCH = 40                 # cards per model request
DUP_COSINE = 0.92          # same claim, different wording — or the same words twice
FALLBACK_SCORE = 5         # what an unscored card gets, so nothing is silently dropped

SYSTEM = """You judge knowledge cards for one reader. Each card is a claim plus the exact \\
words from the book or talk it came from.

Score 0-10 on ONE question: is this worth two minutes of attention?

9-10  changes what you would do this week, and is specific enough to act on
7-8   a real idea you did not have; worth reading and maybe keeping
5-6   true but familiar; you would nod and forget it
3-4   filler, restates the source's own framing, or a story with no point
0-2   a lecture-style aside, admin, a quote with no claim in it

Penalise: motivational filler, "in today's fast-paced world", anything that only makes \\
sense inside the book, and a claim so abstract it cannot be checked or used. Reward: a \\
named mechanism, a number, a trade-off, or a mistake with a cost attached.

Reply with a JSON array, one object per card, in the order given:
[{"id": 12, "score": 7, "reason": "names the trap in one short clause"}]
`reason` is at most 12 words. No prose outside the array."""


# --------------------------------------------------------------------- model

def _ask(prompt: str, tries: int = 2) -> str:
    base, key, model = distill._config_provider("local")
    if not base:
        raise RuntimeError("no local model configured: set TRUNK_LLM_BASE (see README)")
    last = None
    for n in range(tries):
        try:
            r = distill._post(f"{base}/chat/completions",
                              {"model": model or "local",
                               "messages": [{"role": "system", "content": SYSTEM},
                                            {"role": "user", "content": prompt}],
                               "temperature": 0.1, "max_tokens": 3000, "stream": False}, key)
            return r["choices"][0]["message"]["content"]
        except Exception as e:              # a dropped connection is not a verdict
            last = e
            time.sleep(3 * (n + 1))
    raise RuntimeError(f"model unreachable: {last}")


def parse_scores(raw: str) -> dict[int, tuple[int, str]]:
    """id -> (score, reason). Tolerates a bare array or an {"cards": [...]} wrapper."""
    raw = re.sub(r"^```(?:json)?|```$", "", (raw or "").strip(), flags=re.M).strip()
    data = None
    for attempt in (raw, None):
        if attempt is None:
            i, j = raw.find("["), raw.rfind("]")
            if i < 0 or j <= i:
                break
            attempt = raw[i:j + 1]
        try:
            data = json.loads(attempt)
            break
        except json.JSONDecodeError:
            continue
    if isinstance(data, dict):
        for v in data.values():
            if isinstance(v, list):
                data = v
                break
    out: dict[int, tuple[int, str]] = {}
    for d in (data if isinstance(data, list) else []):
        if not isinstance(d, dict) or d.get("id") is None or d.get("score") is None:
            continue
        try:
            cid = int(d["id"])
            score = max(0, min(10, int(d["score"])))
        except (TypeError, ValueError):
            continue
        out[cid] = (score, str(d.get("reason") or "").strip()[:120])
    return out


def card_line(c: dict) -> str:
    k = c.get("kind") or "idea"
    return (f'id {c["id"]} [{k}] {c["claim"]}\n'
            f'  why: {(c.get("why") or "").strip()[:220]}\n'
            f'  quote: "{(c.get("quote") or "").strip()[:260]}"')


def score_group(cards: list[dict], depth: int = 0) -> tuple[dict[int, tuple[int, str]], str]:
    """Score a group; if the reply will not parse, halve it until it does.

    A batch that overruns the token budget comes back as a truncated array. Retrying the
    same 40 cards just truncates again, so the group is split instead: coverage matters
    more than batch size, and a group of one is either parseable or honestly unscorable.
    """
    body = "\n\n".join(card_line(c) for c in cards)
    prompt = (f"Score these {len(cards)} cards. One object per card, ids exactly as given."
              f"\n\n{body}")
    err = ""
    try:
        got = parse_scores(_ask(prompt))
        if got:
            return got, ""
    except Exception as e:
        err = str(e)
        if len(cards) <= 1:               # a dead endpoint is not a parsing problem
            return {}, err
    if len(cards) > 1 and depth < 4:
        mid = len(cards) // 2
        a, ea = score_group(cards[:mid], depth + 1)
        b, eb = score_group(cards[mid:], depth + 1)
        return {**a, **b}, ea or eb
    return {}, err or "unparseable reply"


# ------------------------------------------------------------------- similar

def _vec(text: str) -> dict[str, float]:
    """Character trigrams over the claim, letters and digits only.

    Hashing whole words is not enough: 'people do not decide from evidence' and
    'people rarely decide from evidence' share every word but one and are the same
    card. Trigrams catch the rewording; the cosine threshold is what stops a
    merely topical pair from merging.
    """
    s = re.sub(r"[^a-z0-9 ]+", " ", (text or "").lower())
    s = re.sub(r"\s+", " ", s).strip()
    grams = [s[i:i + 3] for i in range(max(0, len(s) - 2))]
    if not grams:
        return {}
    tf: dict[str, float] = defaultdict(float)
    for g in grams:
        tf[g] += 1.0
    return tf


def _cos(a: dict[str, float], b: dict[str, float], na: float, nb: float) -> float:
    if not a or not b or not na or not nb:
        return 0.0
    if len(a) > len(b):
        a, b = b, a
    dot = sum(v * b.get(k, 0.0) for k, v in a.items())
    return dot / (na * nb)


def find_duplicates(cards: list[dict], threshold: float = DUP_COSINE) -> dict[int, int]:
    """card id -> representative id, for every card that adds nothing to another.

    Groups are transitive (union-find): three cards saying one thing become one
    representative and two duplicates, rather than an arbitrary pair.
    """
    vecs, norms = {}, {}
    for c in cards:
        v = _vec(c.get("claim") or "")
        vecs[c["id"]] = v
        norms[c["id"]] = math.sqrt(sum(x * x for x in v.values()))
    index: dict[str, list[int]] = defaultdict(list)
    for cid, v in vecs.items():
        for g in v:
            index[g].append(cid)
    parent = {c["id"]: c["id"] for c in cards}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    seen_pairs = set()
    for g, ids in index.items():
        if len(ids) < 2 or len(ids) > 400:      # a trigram every card shares says nothing
            continue
        for i in range(len(ids)):
            for j in range(i + 1, len(ids)):
                a, b = ids[i], ids[j]
                key = (a, b) if a < b else (b, a)
                if key in seen_pairs:
                    continue
                seen_pairs.add(key)
                if _cos(vecs[a], vecs[b], norms[a], norms[b]) >= threshold:
                    union(a, b)

    groups: dict[int, list[int]] = defaultdict(list)
    for c in cards:
        groups[find(c["id"])].append(c["id"])
    by_id = {c["id"]: c for c in cards}
    dup: dict[int, int] = {}
    for ids in groups.values():
        if len(ids) < 2:
            continue
        # The representative is the card the feed would most want to show: most
        # confident, then the earliest — the one that has been quoted longest.
        ids.sort(key=lambda i: (-(by_id[i].get("confidence") or 0),
                                by_id[i].get("created_at") or 0, i))
        rep = ids[0]
        for i in ids[1:]:
            dup[i] = rep
    return dup


# ---------------------------------------------------------------------- work

def candidates(con, items=None, limit=None, unscored=False) -> list[dict]:
    q = ("SELECT c.id, c.item_id, c.claim, c.why, c.how, c.quote, c.kind, c.confidence,"
         " c.created_at, c.score FROM cards c JOIN items i ON i.id=c.item_id"
         " WHERE c.retired_at IS NULL AND i.binned_at IS NULL")
    args: list = []
    if unscored:
        q += " AND c.score IS NULL"
    if items:
        q += " AND c.item_id IN (%s)" % ",".join("?" * len(items))
        args += list(items)
    q += " ORDER BY c.item_id, c.id"
    rows = [dict(r) for r in con.execute(q, args)]
    if limit:
        rows = rows[:limit]
    return rows


def collapse(con, only_ids=None) -> int:
    """Mark duplicates of every live card (or just the given ones). Returns count."""
    cards = candidates(con)
    if only_ids is not None:
        keep = {c["id"] for c in cards if c["id"] in only_ids}
        # Compare the new cards against everything, but only write dup_of for the new.
        dup = find_duplicates(cards)
        dup = {k: v for k, v in dup.items() if k in keep}
    else:
        dup = find_duplicates(cards)
    now = int(time.time())
    con.execute("UPDATE cards SET dup_of=NULL WHERE dup_of IS NOT NULL")
    con.executemany("UPDATE cards SET dup_of=? WHERE id=?", [(v, k) for k, v in dup.items()])
    con.commit()
    return len(dup)


def score(con, cards: list[dict], dry: bool = False, log=print) -> dict:
    t0 = time.time()
    stats = {"cards": len(cards), "scored": 0, "unscored": 0, "dups": 0, "errors": 0}
    now = int(time.time())
    for start in range(0, len(cards), BATCH):
        chunk = cards[start:start + BATCH]
        got, err = score_group(chunk)
        rows = []
        for c in chunk:
            if c["id"] in got:
                sc, reason = got[c["id"]]
                rows.append((sc, reason, now, c["id"]))
                stats["scored"] += 1
            else:
                # Unscored is a fact, recorded as one: a card is never quietly binned
                # because the model was down. The floor keeps it visible for review.
                sc = FALLBACK_SCORE + (1 if (c.get("confidence") or 0) >= 0.8 else 0)
                rows.append((sc, f"unscored: {err or 'model offline'}"[:120], now, c["id"]))
                stats["unscored"] += 1
        if err:
            stats["errors"] += 1
        if not dry:
            db.retry_locked(lambda: _write_scores(con, rows))
        log(f"  scored {min(start + BATCH, len(cards))}/{len(cards)}"
            f"{'  (' + err + ')' if err else ''}")
    stats["dups"] = 0 if dry else collapse(con, only_ids={c["id"] for c in cards})
    stats["seconds"] = round(time.time() - t0, 1)
    return stats


def _write_scores(con, rows) -> None:
    con.executemany("UPDATE cards SET score=?, score_reason=?, scored_at=? WHERE id=?", rows)
    con.commit()          # one short transaction per batch, never held across a request


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Score cards and collapse duplicates.")
    ap.add_argument("--all", action="store_true", help="every live card")
    ap.add_argument("--unscored", action="store_true",
                    help="only cards with no score yet (the nightly pass)")
    ap.add_argument("--items", type=int, nargs="*", help="only these item ids")
    ap.add_argument("--limit", type=int, help="stop after this many cards")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)

    con = db.init()
    if a.all or a.unscored:
        cards = candidates(con, limit=a.limit, unscored=a.unscored and not a.all)
    elif a.items:
        cards = candidates(con, items=a.items, limit=a.limit)
    else:
        ap.error("give --all, --unscored or --items ID [ID...]")
    if not cards:
        print("nothing to score")
        return 0
    print(f"scoring {len(cards)} cards in batches of {BATCH}")
    st = score(con, cards, dry=a.dry_run)
    print(json.dumps(st, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
