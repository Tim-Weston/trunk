#!/usr/bin/env python3
"""Read a PDF in column order instead of row order.

`pdftotext -layout` keeps a multi-column page's columns side by side, so reading its
output line by line splices three articles together. Magazine and journal PDFs are
therefore unusable as a card source: the "verbatim" text is scrambled before the
extractor ever sees it.

This reads word bounding boxes (`pdftotext -bbox`) and puts each word back into the
column it was printed in, then emits columns left to right, lines top to bottom.
Single-column PDFs come out in ordinary reading order; nothing else changes.

    python3 tools/pdf_columns.py file.pdf            # -> text on stdout
    python3 tools/pdf_columns.py file.pdf --stats
"""
from __future__ import annotations

import re
import subprocess
import sys
from html import unescape

WORD = re.compile(r'<word xMin="([\d.]+)" yMin="([\d.]+)" xMax="([\d.]+)" yMax="([\d.]+)">(.*?)</word>')
PAGE = re.compile(r"<page[^>]*width=\"([\d.]+)\"[^>]*height=\"([\d.]+)\"[^>]*>(.*?)</page>", re.S)
GAP_PT = 4.0           # narrower than this and it is word spacing, not a gutter
MIN_COL_PT = 40.0      # a column narrower than this is a sidebar label, not text
LINE_TOL = 3.0         # words within this many points vertically share a line


def _columns(words, width: float) -> list[tuple[float, float]]:
    """Split the page's x-axis where word coverage collapses: those bands are gutters.

    Counting covered bins is not enough — a wide PDF can print three columns with only
    a few points between them, and dense lines bridge that gap. A gutter instead has
    very few words crossing it, so compare each bin against the page's typical density.
    """
    bins = [0] * (int(width) + 2)
    for w in words:
        for b in range(max(0, int(w[0])), min(len(bins), int(w[2]) + 1)):
            bins[b] += 1
    busy = [b for b in bins if b > 0]
    if not busy:
        return [(0.0, width)]
    typical = sorted(busy)[int(len(busy) * 0.6)]        # density of a column interior
    floor = max(2, typical * 0.10)                      # below this a bin is a gutter

    spans, start = [], None
    b = 0
    while b < len(bins):
        covered = bins[b] >= floor
        if covered and start is None:
            start = b
        elif not covered and start is not None:
            if b - start >= MIN_COL_PT:
                spans.append((start, b))
            start = None
        b += 1
    if start is not None and len(bins) - start >= MIN_COL_PT:
        spans.append((start, len(bins)))

    # a gutter narrower than GAP_PT is letter spacing inside a line, not a column break
    merged: list[tuple[float, float]] = []
    for lo, hi in spans:
        if merged and lo - merged[-1][1] < GAP_PT:
            merged[-1] = (merged[-1][0], hi)
        else:
            merged.append((float(lo), float(hi)))

    # A spread page prints two columns at different heights, so their shared gutter can be
    # crossed by enough words to look solid. A span much wider than the page's typical column
    # is two columns: cut it at its thinnest interior point.
    if len(merged) >= 2:
        typical = sorted(hi - lo for lo, hi in merged)[len(merged) // 2]
        split: list[tuple[float, float]] = []
        for lo, hi in merged:
            if hi - lo > typical * 1.55:
                a, b = int(lo + (hi - lo) * 0.25), int(hi - (hi - lo) * 0.25)
                if b > a:
                    inner = bins[a:b]
                    inside = sorted(c for c in inner if c > 0)
                    cut = min(range(a, b), key=lambda i: bins[i])
                    # a valley, not just a thin spot: a pull-quote crossing the gutter keeps
                    # its count above zero, so compare against the span's own density
                    if inside and bins[cut] < sorted(inside)[len(inside) // 2] * 0.35:
                        split += [(lo, float(cut)), (float(cut + 1), hi)]
                        continue
            split.append((lo, hi))
        merged = split
    return merged


HYPHEN_BREAK = re.compile(r"(\w)-\n(\w)")


def _heal_hyphens(text: str) -> str:
    """`ambi-\ntion` is one word the typesetter split, not a hyphenated compound."""
    for _ in range(3):                       # text may have consecutive broken words
        text = HYPHEN_BREAK.sub(r"\1\2", text)
    return text


def _word_count(cmd: list[str]) -> int:
    out = subprocess.run(cmd, capture_output=True, text=True).stdout
    return len(out.split())


def extract(path: str, mode: str = "auto") -> str:
    """Reading order for a PDF.

    `-raw` emits text in content-stream order, which for most magazine and ebook
    PDFs is already column by column — and it is the only mode that keeps inline
    pull quotes out of the flow. Column reconstruction from word boxes stays as the
    fallback for files whose stream order is scrambled (some InDesign exports):
    if `-raw` recovers under 60% of the words `-layout` sees, it dropped content.
    """
    raw = subprocess.run(["pdftotext", "-raw", path, "-"],
                         capture_output=True, text=True).stdout
    if mode == "raw":
        return _heal_hyphens(raw)
    if mode == "columns":
        return _heal_hyphens(_by_columns(path))
    layout_words = _word_count(["pdftotext", "-layout", path, "-"])
    if layout_words and len(raw.split()) >= layout_words * 0.6:
        return _heal_hyphens(raw)
    return _heal_hyphens(_by_columns(path))


def paragraphs(text: str, min_words: int = 25, max_words: int = 700) -> list[str]:
    """Paragraphs of usable length.

    `-raw` gives one line per typeset line and no blank lines between paragraphs, so a
    whole article arrives as one 3,000-word blob; distillation then sees a single chunk
    and can only afford a couple of cards. Break long blocks at sentence boundaries.
    """
    out = []
    for block in re.split(r"\n\s*\n", text):
        block = re.sub(r"\s+", " ", block).strip()
        if len(block.split()) < min_words:
            continue
        buf: list[str] = []
        for sentence in re.split(r"(?<=[.!?])\s+", block):
            buf.append(sentence)
            if len(" ".join(buf).split()) >= max_words:
                out.append(" ".join(buf).strip())
                buf = []
        if buf:
            joined = " ".join(buf).strip()
            if len(joined.split()) >= min_words:
                out.append(joined)
    return out


def _by_columns(path: str) -> str:
    xml = subprocess.run(["pdftotext", "-bbox", path, "-"],
                         capture_output=True, text=True, check=True).stdout
    out = []
    for _, _, body in PAGE.findall(xml):
        words = [(float(a), float(b), float(c), float(d), unescape(t))
                 for a, b, c, d, t in WORD.findall(body)]
        if not words:
            continue
        heights = sorted(w[3] - w[1] for w in words)
        body_h = heights[len(heights) // 2]
        prose = [w for w in words if (w[3] - w[1]) <= body_h * 1.6]
        if len(prose) < len(words) * 0.5:      # short page: headings may be most of it
            prose = words
        width = max(w[2] for w in words)
        cols = _columns(prose, width) or [(0.0, float(width))]   # cover page: no column found
        def column_index(x0: float, x1: float) -> int | None:
            """Column the word sits in; None when it lies wholly between columns."""
            mid = (x0 + x1) / 2
            for idx, (lo, hi) in enumerate(cols):
                if lo - GAP_PT / 2 <= mid <= hi + GAP_PT / 2:
                    return idx
            gap = any(cols[i][1] <= x0 and x1 <= cols[i + 1][0] for i in range(len(cols) - 1))
            if gap:
                return None                    # pull-quote text printed in the gutter
            return min(range(len(cols)),
                       key=lambda i: abs(mid - (cols[i][0] + cols[i][1]) / 2))

        buckets: dict[int, list] = {i: [] for i in range(len(cols))}
        for x0, y0, x1, y1, word in prose:
            idx = column_index(x0, x1)
            if idx is not None:
                buckets[idx].append((y0, x0, word))

        def flush(text: str) -> None:
            """Append a line, healing a word the typesetter broke on the hyphen."""
            if out and out[-1].endswith("-") and text[:1].islower() and out[-1][-2:-1].isalpha():
                head, _, tail = text.partition(" ")
                out[-1] = out[-1][:-1] + head        # "happi-" + "ness" -> "happiness"
                text = tail
                if not text:
                    return
            out.append(text)

        for idx in range(len(cols)):
            row, last_y = [], None
            for y0, x0, word in sorted(buckets[idx]):
                if last_y is not None and y0 - last_y > LINE_TOL:
                    flush(" ".join(row))
                    row = []
                row.append(word)
                last_y = y0
            if row:
                flush(" ".join(row))
            out.append("")            # also stops a hyphen heal across a column break
        out.append("")
    text = "\n".join(out)
    text = re.sub(r"[ \t]{2,}", " ", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip() + "\n"


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    mode = next((sys.argv[i + 1] for i, a in enumerate(sys.argv) if a == "--mode"), "auto")
    txt = extract(sys.argv[1], mode)
    if "--stats" in sys.argv:
        lines = txt.splitlines()
        print(f"chars {len(txt):,} · lines {len(lines):,} · words {len(txt.split()):,}", file=sys.stderr)
    else:
        sys.stdout.write(txt)
