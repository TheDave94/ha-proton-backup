#!/usr/bin/env python3
"""Draw the Proton Drive Backup brand assets.

Four files are written, all from the same geometry:

    addon/icon.png                            256x256  Supervisor, app list and app page
    addon/logo.png                            512x512  Supervisor, app page
    custom_components/proton_backup/brand/icon.png   256x256  HACS and Marketplace
    custom_components/proton_backup/brand/logo.png   512x512  HACS and Marketplace

The mark is a cloud with an upward arrow cut out of it: a copy leaving this
machine for somewhere else. It is a single flat colour on a transparent
background, so it reads on the light and on the dark Home Assistant theme
without a second variant. It carries no Proton marks; this project uses
Proton's CLI and service but is not published by Proton.

Usage:
    python3 scripts/make_brand_assets.py            write the four files
    python3 scripts/make_brand_assets.py --preview  also write a review sheet
                                                    to $TMPDIR/brand-preview.png

Needs Pillow. The wordmark on the logo uses the first font found in FONT_CANDIDATES,
so a machine without Helvetica or DejaVu produces a logo whose letterforms differ
slightly. The committed PNGs are the ones that ship; regenerate only when the
design changes.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

# One colour plus transparency. 4.2:1 against white, 4.5:1 against #111111.
INK = (30, 130, 190, 255)
TRANSPARENT = (*INK[:3], 0)

# Drawn at 8x and averaged down, so the edges are smooth at every shipped size.
SUPERSAMPLE = 8

FONT_CANDIDATES = (
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
)

REPO = Path(__file__).resolve().parent.parent

# Mark geometry in a unit square, top-left origin. The drawing spans 0.09 to
# 0.91 of the width: at the 32px size a tile is built at, every wasted margin
# comes off the arrow. The two side lobes are sized to end level with the bar's
# underside, so the silhouette has a single flat base.
CLOUD_BAR = (0.085, 0.544, 0.915, 0.751)  # x0, y0, x1, y1
CLOUD_BAR_RADIUS = 0.104  # half the bar's height, so the ends are round
CLOUD_LOBES = (
    (0.274, 0.562, 0.189),  # left
    (0.500, 0.465, 0.226),  # crown
    (0.726, 0.562, 0.189),  # right
)
ARROW_SHAFT = (0.445, 0.477, 0.555, 0.666)  # x0, y0, x1, y1
ARROW_HEAD = ((0.500, 0.336), (0.369, 0.477), (0.631, 0.477))  # apex, left, right


def _px(value: float, size: int) -> int:
    return round(value * size)


def mark_mask(size: int) -> Image.Image:
    """Return an L-mode mask of the mark, `size` pixels square."""
    big = size * SUPERSAMPLE
    mask = Image.new("L", (big, big), 0)
    draw = ImageDraw.Draw(mask)

    x0, y0, x1, y1 = CLOUD_BAR
    draw.rounded_rectangle(
        (_px(x0, big), _px(y0, big), _px(x1, big), _px(y1, big)),
        radius=_px(CLOUD_BAR_RADIUS, big),
        fill=255,
    )
    for cx, cy, radius in CLOUD_LOBES:
        r = _px(radius, big)
        draw.ellipse(
            (_px(cx, big) - r, _px(cy, big) - r, _px(cx, big) + r, _px(cy, big) + r),
            fill=255,
        )

    # The arrow is a hole: the background shows through it, which is why the
    # mark needs no second colour.
    draw.polygon([(_px(x, big), _px(y, big)) for x, y in ARROW_HEAD], fill=0)
    x0, y0, x1, y1 = ARROW_SHAFT
    draw.rectangle((_px(x0, big), _px(y0, big), _px(x1, big), _px(y1, big)), fill=0)

    return mask.resize((size, size), Image.LANCZOS)


def mark(size: int) -> Image.Image:
    """Return the mark as RGBA, `size` pixels square."""
    image = Image.new("RGBA", (size, size), TRANSPARENT)
    image.putalpha(mark_mask(size))
    return image


def find_font(size: int) -> ImageFont.FreeTypeFont:
    for path in FONT_CANDIDATES:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                continue
    # Pillow ships a usable outline font from 10.1 on; before that this raises
    # TypeError and the caller reports a missing font instead of drawing.
    return ImageFont.load_default(size=size)


def tracked_width(text: str, font: ImageFont.FreeTypeFont, tracking: int) -> float:
    return sum(font.getlength(char) for char in text) + tracking * (len(text) - 1)


def tracked_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont,
    tracking: int,
    centre_x: int,
    top_y: int,
) -> None:
    """Draw letter-spaced text centred on `centre_x`, starting at `top_y`."""
    x = centre_x - tracked_width(text, font, tracking) / 2
    for char in text:
        draw.text((x, top_y), char, font=font, fill=INK)
        x += font.getlength(char) + tracking


def icon(size: int) -> Image.Image:
    return mark(size)


WORDMARK = "PROTON DRIVE BACKUP"


def logo(size: int) -> Image.Image:
    """The mark, with the product name under it."""
    canvas = Image.new("RGBA", (size, size), TRANSPARENT)
    mark_size = round(size * 0.54)
    canvas.alpha_composite(mark(mark_size), (round((size - mark_size) / 2), round(size * 0.07)))

    # Fit the name to the full width regardless of which font was found, so the
    # lockup keeps its margins on a machine with a different typeface.
    tracking = round(size * 0.005)
    target = size * 0.86
    font_size = round(size * 0.075)
    font = find_font(font_size)
    while font_size > 8 and tracked_width(WORDMARK, font, tracking) > target:
        font_size -= 1
        font = find_font(font_size)

    draw = ImageDraw.Draw(canvas)
    tracked_text(
        draw,
        WORDMARK,
        font,
        tracking,
        centre_x=size // 2,
        top_y=round(size * 0.76),
    )
    return canvas


TARGETS = (
    ("addon/icon.png", icon, 256),
    ("addon/logo.png", logo, 512),
    ("custom_components/proton_backup/brand/icon.png", icon, 256),
    ("custom_components/proton_backup/brand/logo.png", logo, 512),
)


def write_preview(path: Path) -> None:
    """A review sheet: the icon and the logo at their shipped sizes and at 32px,
    on the dark and on the light Home Assistant theme."""
    pad = 24
    row_height = 256 + 64 + pad * 2
    width = pad + 256 + pad + 256 + pad
    sheet = Image.new("RGBA", (width, row_height * 2), (245, 245, 245, 255))
    sheet.paste((17, 17, 17, 255), (0, 0, width, row_height))

    small = mark(32)
    for index in range(2):
        top = index * row_height + pad
        sheet.alpha_composite(icon(256), (pad, top))
        sheet.alpha_composite(logo(512).resize((256, 256), Image.LANCZOS), (pad + 256 + pad, top))
        baseline = index * row_height + row_height - pad - 32
        sheet.alpha_composite(small, (pad, baseline))
        sheet.alpha_composite(small, (pad + 256 + pad, baseline))

    sheet.save(path)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--preview",
        action="store_true",
        help="also write a review sheet to $TMPDIR/brand-preview.png",
    )
    args = parser.parse_args()

    for relative, render, size in TARGETS:
        path = REPO / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        render(size).save(path)
        print(f"wrote {relative} ({size}x{size})")

    if args.preview:
        preview = Path(os.environ.get("TMPDIR", "/tmp")) / "brand-preview.png"
        write_preview(preview)
        print(f"wrote {preview}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
