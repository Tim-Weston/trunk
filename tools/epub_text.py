#!/usr/bin/env python3
"""Read an EPUB in spine order and give back chapters as plain text.

Used for two things:
  * cards — the text has to be the published text, chapter by chapter, so a
    quote can be checked against it;
  * the reader — chapter boundaries are the coarsest honest resume position.

Everything comes from the file itself: container.xml -> package.opf -> spine.
No assumptions about layout, no library dependency.

  python3 tools/epub_text.py book.epub          # summary
  python3 tools/epub_text.py book.epub --dump 2 # chapter 2 to stdout
"""
from __future__ import annotations

import posixpath
import re
import sys
import zipfile
from html import unescape
from html.parser import HTMLParser
from xml.etree import ElementTree as ET

BLOCK = {"p", "div", "br", "h1", "h2", "h3", "h4", "h5", "h6", "li", "tr",
         "blockquote", "section", "article", "header", "footer", "figcaption",
         "pre", "dt", "dd", "td", "th", "hr", "aside"}
SKIP = {"script", "style", "nav", "head", "svg", "math"}


class _Text(HTMLParser):
    """HTML -> paragraphs. Block tags break paragraphs; nav/script never count."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.buf: list[str] = []
        self.depth_skip = 0
        self.h1 = ""
        self._in_h = 0
        self._hbuf: list[str] = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in SKIP or (a.get("epub:type") or "").endswith("toc") or a.get("role") == "doc-toc":
            self.depth_skip += 1
            return
        if self.depth_skip:
            return
        if tag in ("h1", "h2") and not self.h1:
            self._in_h += 1
        if tag in BLOCK:
            self._flush()

    def handle_endtag(self, tag):
        if tag in SKIP or tag == "nav":
            if self.depth_skip:
                self.depth_skip -= 1
            return
        if self.depth_skip:
            return
        if tag in ("h1", "h2") and self._in_h:
            self._in_h -= 1
            if not self.h1:
                self.h1 = " ".join("".join(self._hbuf).split())
            self._hbuf = []
        if tag in BLOCK:
            self._flush()

    def handle_data(self, data):
        if self.depth_skip:
            return
        self.buf.append(data)
        if self._in_h:
            self._hbuf.append(data)

    def _flush(self):
        t = re.sub(r"[ \t\r\f\v]+", " ", "".join(self.buf))
        t = re.sub(r"\s*\n\s*", " ", t).strip()
        if len(t) >= 2:
            self.out.append(t)
        self.buf = []

    def text(self) -> str:
        self._flush()
        merged: list[str] = []
        for p in self.out:
            if merged and len(p) < 40 and p.endswith((".", "!", "?", ":")) is False and len(merged[-1]) < 60:
                merged[-1] = merged[-1] + " " + p      # split mid-sentence by inline markup
            else:
                merged.append(p)
        return "\n\n".join(merged)


def _ns(tag: str) -> str:
    return tag.split("}", 1)[1] if "}" in tag else tag


def _find(root, name: str):
    for el in root.iter():
        if _ns(el.tag) == name:
            return el
    return None


def _meta(root, name: str) -> str:
    for el in root.iter():
        if _ns(el.tag) == "meta" and (el.get("name") or el.get("property")) == name:
            return (el.text or "").strip()
    return ""


def read(path: str) -> dict:
    """-> {title, author, language, chapters: [{index,title,href,text,words}], words}"""
    z = zipfile.ZipFile(path)
    container = ET.fromstring(z.read("META-INF/container.xml"))
    opf_path = _find(container, "rootfile").get("full-path")
    base = posixpath.dirname(opf_path)
    opf = ET.fromstring(z.read(opf_path))

    meta = {}
    for el in opf.iter():
        if _ns(el.tag) in ("title", "creator", "language") and _ns(el.tag) not in meta:
            meta[_ns(el.tag)] = (el.text or "").strip()

    manifest = {}
    for el in opf.iter():
        if _ns(el.tag) == "item":
            manifest[el.get("id")] = (el.get("href"), (el.get("media-type") or ""))

    spine = [el.get("idref") for el in opf.iter() if _ns(el.tag) == "itemref"]

    chapters = []
    for i, idref in enumerate(spine):
        href, mtype = manifest.get(idref, (None, ""))
        if not href or "html" not in mtype:
            continue
        full = posixpath.normpath(posixpath.join(base, href))
        try:
            raw = z.read(full).decode("utf-8", "replace")
        except KeyError:
            continue
        p = _Text()
        p.feed(raw)
        text = p.text()
        if len(text.split()) < 20:            # cover images, title pages, colophons
            continue
        title = p.h1 or _chapter_title_from_html(raw) or f"Chapter {len(chapters) + 1}"
        chapters.append({
            "index": len(chapters),
            "title": unescape(title)[:160],
            "href": href,
            "spine_pos": i,
            "words": len(text.split()),
            "text": text,
        })

    total = sum(c["words"] for c in chapters)
    return {
        "title": meta.get("title") or posixpath.basename(path),
        "author": meta.get("creator") or "",
        "language": meta.get("language") or "",
        "chapters": chapters,
        "words": total,
    }


def _chapter_title_from_html(raw: str) -> str:
    m = re.search(r"<title[^>]*>(.*?)</title>", raw, re.S | re.I)
    return unescape(re.sub(r"\s+", " ", m.group(1))).strip() if m else ""


def body_of(book: dict) -> str:
    """Plain-text body with chapter headings, ready for the verbatim gate."""
    parts = []
    for c in book["chapters"]:
        parts.append(f"## {c['title']}\n\n{c['text']}")
    return "\n\n".join(parts)


def chapter_html(path: str, index: int, asset_url) -> str | None:
    """One chapter as displayable HTML, with its images/links pointed at asset_url().

    The book is never modified: this is a view built from the zip at read time.
    """
    book = read(path)
    if index < 0 or index >= len(book["chapters"]):
        return None
    ch = book["chapters"][index]
    z = zipfile.ZipFile(path)
    container = ET.fromstring(z.read("META-INF/container.xml"))
    opf_path = _find(container, "rootfile").get("full-path")
    base = posixpath.dirname(opf_path)
    full = posixpath.normpath(posixpath.join(base, ch["href"]))
    raw = z.read(full).decode("utf-8", "replace")
    chap_dir = posixpath.dirname(full)

    m = re.search(r"<body[^>]*>(.*?)</body>", raw, re.S | re.I)
    html = m.group(1) if m else raw

    # scripts and styles inside a book are noise here (and a way to run code)
    html = re.sub(r"<(script|style)\b.*?</\1>", "", html, flags=re.S | re.I)
    html = re.sub(r"\son\w+\s*=\s*(\"[^\"]*\"|'[^']*')", "", html, flags=re.I)

    def asset(mo):
        attr, quote, ref = mo.group(1), mo.group(2), mo.group(3)
        if ref.startswith(("http://", "https://", "data:", "mailto:")):
            return mo.group(0)
        target = posixpath.normpath(posixpath.join(chap_dir, ref.split("#")[0]))
        frag = "#" + ref.split("#", 1)[1] if "#" in ref else ""
        return f'{attr}={quote}{asset_url(target)}{frag}{quote}'

    html = re.sub(r'\b(src|href)=(["\'])([^"\']+)\2', asset, html, flags=re.I)
    return html


def chapter_list(path: str) -> dict:
    """Titles and sizes only — what a reader needs to build its table of contents."""
    book = read(path)
    return {"title": book["title"], "author": book["author"], "words": book["words"],
            "chapters": [{"n": c["index"], "title": c["title"], "words": c["words"]}
                         for c in book["chapters"]]}


def asset_bytes(path: str, href: str) -> tuple[bytes, str]:
    """Pull one file out of the zip (image, css, font) by its path inside the book."""
    import mimetypes
    z = zipfile.ZipFile(path)
    data = z.read(href)
    return data, (mimetypes.guess_type(href)[0] or "application/octet-stream")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    book = read(sys.argv[1])
    if "--dump" in sys.argv:
        idx = int(sys.argv[sys.argv.index("--dump") + 1])
        print(book["chapters"][idx]["text"])
        sys.exit(0)
    print(f"{book['title']} — {book['author']}  ({book['language']})")
    print(f"{len(book['chapters'])} chapters, {book['words']:,} words")
    for c in book["chapters"]:
        print(f"  [{c['index']:2}] {c['words']:5,}w  {c['title'][:70]}")
