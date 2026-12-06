#!/usr/bin/env python3
"""Render the Trunk app icons from the same elephant as icon.svg.

The SVG is the source of truth; iOS and some Android launchers will not use an
SVG icon, so the PNG set is generated from the same shape rather than drawn twice.

    python3 tools/make_icons.py
"""
from __future__ import annotations

import os
import sys

from PIL import Image, ImageDraw, ImageFont

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(os.path.dirname(HERE), "static")

BG = (47, 109, 95, 255)          # --teal in the app: #2f6d5f
EMOJI = "\U0001F418"             # 🐘
EMOJI_FONT = "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf"
STRIKE = 109                     # NotoColorEmoji ships one bitmap strike


def emoji_layer(px: int) -> Image.Image:
    """The elephant as an RGBA layer `px` wide, transparent elsewhere."""
    font = ImageFont.truetype(EMOJI_FONT, STRIKE)
    cell = Image.new("RGBA", (STRIKE * 2, STRIKE * 2), (0, 0, 0, 0))
    d = ImageDraw.Draw(cell)
    d.text((STRIKE // 2, STRIKE // 2), EMOJI, font=font, embedded_color=True)
    box = cell.getbbox()
    if not box:
        raise SystemExit("emoji did not render — font missing?")
    glyph = cell.crop(box)
    scale = px / max(glyph.size)
    glyph = glyph.resize((max(1, round(glyph.width * scale)),
                          max(1, round(glyph.height * scale))), Image.LANCZOS)
    out = Image.new("RGBA", (px, px), (0, 0, 0, 0))
    out.paste(glyph, ((px - glyph.width) // 2, (px - glyph.height) // 2), glyph)
    return out


def icon(size: int, *, rounded: bool, inset: float) -> Image.Image:
    """A square mark: teal field (rounded for 'any', full bleed for 'maskable')."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    if rounded:
        d.rounded_rectangle((0, 0, size - 1, size - 1), radius=round(size * 0.1875), fill=BG)
    else:
        d.rectangle((0, 0, size, size), fill=BG)
    art = emoji_layer(round(size * inset))
    img.paste(art, ((size - art.width) // 2, (size - art.height) // 2), art)
    return img


def main() -> int:
    targets = [
        ("icon-32.png", 32, True, 0.72),
        ("icon-180.png", 180, True, 0.66),      # apple-touch-icon
        ("icon-192.png", 192, True, 0.66),
        ("icon-512.png", 512, True, 0.66),
        ("icon-512-maskable.png", 512, False, 0.54),   # safe zone inside 80%
    ]
    for name, size, rounded, inset in targets:
        path = os.path.join(STATIC, name)
        icon(size, rounded=rounded, inset=inset).save(path, "PNG", optimize=True)
        print(f"{name:26} {size:>4}px  {os.path.getsize(path):>6} bytes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
