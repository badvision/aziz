"""Procedural animation generators + a 5x7 bitmap font.

Used by tools/send.py (CLI) and the source of truth for the editor's font.
All generators produce frames as pixels[y][x] = TSV16 word grids.
"""
from __future__ import annotations

import colorsys
import math

from . import pixels

# --------------------------------------------------------------------------
# 5x7 font: each glyph = 7 rows, bit 4 = leftmost column.
# --------------------------------------------------------------------------
FONT = {
    "A": [0x0E, 0x11, 0x11, 0x1F, 0x11, 0x11, 0x11],
    "B": [0x1E, 0x11, 0x11, 0x1E, 0x11, 0x11, 0x1E],
    "C": [0x0E, 0x11, 0x10, 0x10, 0x10, 0x11, 0x0E],
    "D": [0x1E, 0x11, 0x11, 0x11, 0x11, 0x11, 0x1E],
    "E": [0x1F, 0x10, 0x10, 0x1E, 0x10, 0x10, 0x1F],
    "F": [0x1F, 0x10, 0x10, 0x1E, 0x10, 0x10, 0x10],
    "G": [0x0E, 0x11, 0x10, 0x17, 0x11, 0x11, 0x0F],
    "H": [0x11, 0x11, 0x11, 0x1F, 0x11, 0x11, 0x11],
    "I": [0x0E, 0x04, 0x04, 0x04, 0x04, 0x04, 0x0E],
    "J": [0x07, 0x02, 0x02, 0x02, 0x02, 0x12, 0x0C],
    "K": [0x11, 0x12, 0x14, 0x18, 0x14, 0x12, 0x11],
    "L": [0x10, 0x10, 0x10, 0x10, 0x10, 0x10, 0x1F],
    "M": [0x11, 0x1B, 0x15, 0x15, 0x11, 0x11, 0x11],
    "N": [0x11, 0x11, 0x19, 0x15, 0x13, 0x11, 0x11],
    "O": [0x0E, 0x11, 0x11, 0x11, 0x11, 0x11, 0x0E],
    "P": [0x1E, 0x11, 0x11, 0x1E, 0x10, 0x10, 0x10],
    "Q": [0x0E, 0x11, 0x11, 0x11, 0x15, 0x12, 0x0D],
    "R": [0x1E, 0x11, 0x11, 0x1E, 0x14, 0x12, 0x11],
    "S": [0x0F, 0x10, 0x10, 0x0E, 0x01, 0x01, 0x1E],
    "T": [0x1F, 0x04, 0x04, 0x04, 0x04, 0x04, 0x04],
    "U": [0x11, 0x11, 0x11, 0x11, 0x11, 0x11, 0x0E],
    "V": [0x11, 0x11, 0x11, 0x11, 0x11, 0x0A, 0x04],
    "W": [0x11, 0x11, 0x11, 0x15, 0x15, 0x1B, 0x11],
    "X": [0x11, 0x11, 0x0A, 0x04, 0x0A, 0x11, 0x11],
    "Y": [0x11, 0x11, 0x0A, 0x04, 0x04, 0x04, 0x04],
    "Z": [0x1F, 0x01, 0x02, 0x04, 0x08, 0x10, 0x1F],
    "0": [0x0E, 0x11, 0x13, 0x15, 0x19, 0x11, 0x0E],
    "1": [0x04, 0x0C, 0x04, 0x04, 0x04, 0x04, 0x0E],
    "2": [0x0E, 0x11, 0x01, 0x02, 0x04, 0x08, 0x1F],
    "3": [0x1F, 0x02, 0x04, 0x02, 0x01, 0x11, 0x0E],
    "4": [0x02, 0x06, 0x0A, 0x12, 0x1F, 0x02, 0x02],
    "5": [0x1F, 0x10, 0x1E, 0x01, 0x01, 0x11, 0x0E],
    "6": [0x06, 0x08, 0x10, 0x1E, 0x11, 0x11, 0x0E],
    "7": [0x1F, 0x01, 0x02, 0x04, 0x08, 0x08, 0x08],
    "8": [0x0E, 0x11, 0x11, 0x0E, 0x11, 0x11, 0x0E],
    "9": [0x0E, 0x11, 0x11, 0x0F, 0x01, 0x02, 0x0C],
    " ": [0, 0, 0, 0, 0, 0, 0],
    "!": [0x04, 0x04, 0x04, 0x04, 0x04, 0x00, 0x04],
    "?": [0x0E, 0x11, 0x01, 0x02, 0x04, 0x00, 0x04],
    ".": [0, 0, 0, 0, 0, 0x0C, 0x0C],
    ",": [0, 0, 0, 0, 0x0C, 0x04, 0x08],
    "'": [0x04, 0x04, 0x08, 0, 0, 0, 0],
    "-": [0, 0, 0, 0x1F, 0, 0, 0],
    ":": [0, 0x0C, 0x0C, 0, 0x0C, 0x0C, 0],
    "&": [0x0C, 0x12, 0x14, 0x08, 0x15, 0x12, 0x0D],
    "+": [0, 0x04, 0x04, 0x1F, 0x04, 0x04, 0],
    "/": [0x01, 0x02, 0x02, 0x04, 0x08, 0x08, 0x10],
    "(": [0x02, 0x04, 0x08, 0x08, 0x08, 0x04, 0x02],
    ")": [0x08, 0x04, 0x02, 0x02, 0x02, 0x04, 0x08],
    "*": [0, 0x0A, 0x04, 0x1F, 0x04, 0x0A, 0],
    "<3": [0x0A, 0x15, 0x11, 0x0A, 0x04, 0, 0],  # heart glyph hack
}


def glyph_width(ch: str) -> int:
    return 6  # 5px + 1 spacing


def text_width(text: str) -> int:
    return len(text) * glyph_width(text and text[0] or "A") - 1


def draw_char(grid, ch: str, x0: int, y0: int, px: int, w: int, h: int):
    rows = FONT.get(ch.upper(), FONT.get(ch))
    if rows is None:
        rows = FONT["?"] if ch != " " else FONT[" "]
    if ch == " ":
        return
    for ry in range(7):
        for rx in range(5):
            if rows[ry] & (0x10 >> rx):
                x, y = x0 + rx, y0 + ry
                if 0 <= x < w and 0 <= y < h:
                    grid[y][x] = px


def text_frame(text: str, w: int, h: int, offset: int = 0,
               color=(255, 40, 40), bg=0) -> list[list[int]]:
    """One frame of `text` scrolled by `offset` px (text drawn once, wrapping)."""
    grid = [[bg] * w for _ in range(h)]
    px = pixels.rgb_to_pixel(*color)
    y0 = (h - 7) // 2
    total = text_width(text) + 1
    for i, ch in enumerate(text):
        x = i * glyph_width(ch) - offset
        # wrap
        for wrap in (-total, 0, total):
            draw_char(grid, ch, x + wrap, y0, px, w, h)
    return grid


# --------------------------------------------------------------------------
# generators
# --------------------------------------------------------------------------

def hsv_pixel(hue_deg: float, sat: float = 1.0, val: float = 1.0) -> int:
    r, g, b = colorsys.hsv_to_rgb((hue_deg % 360) / 360, sat, val)
    return pixels.rgb_to_pixel(round(r * 255), round(g * 255), round(b * 255))


HEART_20 = [
    "....................", "....................", "....................", "....................",
    "....XXXX....XXXX....", "...XXXXXX..XXXXXX...", "..XXXXXXXXXXXXXXXX..", "..XXXXXXXXXXXXXXXX..",
    "..XXXXXXXXXXXXXXXX..", "...XXXXXXXXXXXXXX...", "....XXXXXXXXXXXX....", ".....XXXXXXXXXX.....",
    "......XXXXXXXX......", ".......XXXXXX.......", "........XXXX........", ".........XX.........",
    "....................", "....................", "....................", "....................",
]


def heart_frames(n: int = 8, w: int = 40, h: int = 20, hue0: float = 350) -> list:
    """Beat-ing color-cycling heart centered on the w x h grid."""
    frames = []
    for i in range(n):
        phase = i / max(1, n)
        scale = 0.75 + 0.25 * math.sin(phase * 2 * math.pi)
        cx, cy = w / 2, h / 2
        grid = []
        for y in range(h):
            row = []
            for x in range(w):
                sx = int((x - cx) / scale + 10)
                sy = int((y - cy) / scale + 10)
                if 0 <= sx < 20 and 0 <= sy < 20 and HEART_20[sy][sx] == "X":
                    row.append(hsv_pixel(hue0 + i * (360 / n) + x * 3))
                else:
                    row.append(0)
            grid.append(row)
        frames.append(grid)
    return frames


def rainbow_frames(n: int = 16, w: int = 40, h: int = 20, radial: bool = False) -> list:
    frames = []
    cx, cy = w / 2, h / 2
    for i in range(n):
        grid = []
        for y in range(h):
            row = []
            for x in range(w):
                if radial:
                    d = math.hypot(x - cx, y - cy)
                    hue = d * 18 - i * (360 / n)
                else:
                    hue = x * (360 / w) * 2 - i * (360 / n) + y * 6
                row.append(hsv_pixel(hue))
            grid.append(row)
        frames.append(grid)
    return frames


def sparkle_frames(n: int = 12, w: int = 40, h: int = 20, density: float = 0.06,
                   seed: int = 1) -> list:
    import random
    rnd = random.Random(seed)
    pts = [(rnd.randrange(w), rnd.randrange(h)) for _ in range(int(w * h * density))]
    frames = []
    for i in range(n):
        grid = [[0] * w for _ in range(h)]
        for (x, y) in pts:
            if (x * 7 + y * 13 + i * 5) % 3 == 0:
                grid[y][x] = hsv_pixel((x * 9 + y * 5 + i * 30) % 360, 0.4, 1.0)
        frames.append(grid)
    return frames


def scroll_frames(src: list[list[int]], direction: str, steps: int,
                  w: int | None = None, h: int | None = None) -> list:
    """Scroll an existing frame (wrap-around). direction: left/right/up/down."""
    h = h or len(src)
    w = w or len(src[0])
    frames = []
    for s in range(steps):
        grid = [[0] * w for _ in range(h)]
        for y in range(h):
            for x in range(w):
                if direction == "left":
                    sy, sx = y, (x + s) % w
                elif direction == "right":
                    sy, sx = y, (x - s) % w
                elif direction == "up":
                    sy, sx = (y + s) % h, x
                else:  # down
                    sy, sx = (y - s) % h, x
                grid[y][x] = src[sy][sx]
        frames.append(grid)
    return frames


def fade_frames(src: list[list[int]], n: int = 8, to_black: bool = True) -> list:
    frames = []
    for i in range(n):
        f = i / max(1, n - 1)
        if not to_black:
            f = 1 - f
        grid = []
        for row in src:
            grow = []
            for px in row:
                hue, sat, val = pixels.pixel_to_hsv(px)
                grow.append(pixels.rgb_to_pixel(*_scale_rgb(px, f)))
            grid.append(grow)
        frames.append(grid)
    return frames


def _scale_rgb(px: int, f: float):
    r, g, b = pixels.pixel_to_rgb(px)
    return round(r * f), round(g * f), round(b * f)


def pulse_frames(src: list[list[int]], n: int = 10) -> list:
    frames = []
    for i in range(n):
        f = 0.35 + 0.65 * abs(math.sin(i / n * math.pi))
        grid = [list(_scale_rgb_row(row, f)) for row in src]
        frames.append(grid)
    return frames


def _scale_rgb_row(row, f):
    out = []
    for px in row:
        r, g, b = pixels.pixel_to_rgb(px)
        out.append(pixels.rgb_to_pixel(round(r * f), round(g * f), round(b * f)))
    return out