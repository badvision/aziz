"""Pixel format for IOTBT / Zengge / MagicHome2 LED curtains ("TSV 16 bits").

Each LED is one 16-bit big-endian word on the wire:

     15            9 8      5 4        0
    +---------------+--------+----------+
    | hue (7 bits)  | sat(4) | val (5)  |
    +---------------+--------+----------+
      0..119 (x3deg)  0..15    0..31

Frames are stored column-major: column 0 top->bottom, then column 1, ...
(a 20x20 frame is 400 pixels = 800 bytes; a 40x20 pair is 1600 bytes).

Verified against NathStudio's reference table (red=01FF, white=001F,
violet=B97B, black=0000) and 17998/18000 pixel match on captured app data.
"""
from __future__ import annotations

import colorsys
import struct
from typing import Iterable, Sequence

HUE_STEPS = 120  # hue is 0..119 in 3 degree steps
SAT_MAX = 15
VAL_MAX = 31


def rgb_to_pixel(r: int, g: int, b: int, gamma: float = 1.0) -> int:
    """sRGB 0-255 -> TSV16 word. gamma>1 perceptually boosts dark mixes."""
    if gamma != 1.0:
        # apply gamma to the ratios before HSV quantisation (NathStudio hint:
        # LEDs have a linear response; low components read too strong)
        r = int(round(255 * (r / 255) ** gamma))
        g = int(round(255 * (g / 255) ** gamma))
        b = int(round(255 * (b / 255) ** gamma))
    h, s, v = colorsys.rgb_to_hsv(r / 255, g / 255, b / 255)
    hue = int(round(h * HUE_STEPS)) % HUE_STEPS
    sat = int(round(s * SAT_MAX))
    val = int(round(v * VAL_MAX))
    return (hue << 9) | (sat << 5) | val


def pixel_to_rgb(px: int) -> tuple[int, int, int]:
    """TSV16 word -> approximate sRGB 0-255 (for preview rendering)."""
    hue = ((px >> 9) & 0x7F) / HUE_STEPS
    sat = ((px >> 5) & 0xF) / SAT_MAX
    val = (px & 0x1F) / VAL_MAX
    r, g, b = colorsys.hsv_to_rgb(hue, sat, val)
    return round(r * 255), round(g * 255), round(b * 255)


def pixel_to_hsv(px: int) -> tuple[float, float, float]:
    """TSV16 word -> (hue_deg, sat 0..1, val 0..1) for renderers."""
    return (((px >> 9) & 0x7F) * 3.0, ((px >> 5) & 0xF) / SAT_MAX, (px & 0x1F) / VAL_MAX)


def pack_frame(pixels: Sequence[Sequence[int]]) -> bytes:
    """pixels[y][x] = TSV16 word, any WxH -> column-major wire bytes."""
    h = len(pixels)
    w = len(pixels[0]) if h else 0
    out = bytearray(w * h * 2)
    i = 0
    for x in range(w):
        for y in range(h):
            struct.pack_into(">H", out, i, pixels[y][x])
            i += 2
    return bytes(out)


def unpack_frame(data: bytes, w: int, h: int) -> list[list[int]]:
    """column-major wire bytes -> pixels[y][x] (rows of pixels)."""
    px = list(struct.unpack(f">{w * h}H", data[: w * h * 2]))
    return [[px[x * h + y] for x in range(w)] for y in range(h)]


def solid(w: int, h: int, px: int) -> list[list[int]]:
    return [[px for _ in range(w)] for _ in range(h)]


def blank(w: int, h: int) -> list[list[int]]:
    return solid(w, h, 0)


def crop(frame: Sequence[Sequence[int]], x0: int, y0: int, w: int, h: int):
    return [row[x0:x0 + w] for row in frame[y0:y0 + h]]


def hstack(frames: Iterable[Sequence[Sequence[int]]]):
    """side-by-side (40x20 = two 20x20 curtains)."""
    frames = [list(f) for f in frames]
    h = len(frames[0])
    return [sum((list(row) for f in frames for row in [f[y]]), []) for y in range(h)]


def vstack(frames: Iterable[Sequence[Sequence[int]]]):
    frames = [list(f) for f in frames]
    return [row for f in frames for row in f]


def rgb_grid(w: int, h: int, color_fn) -> list[list[int]]:
    """Build a frame from a callable(x, y) -> (r, g, b)."""
    return [[rgb_to_pixel(*color_fn(x, y)) for x in range(w)] for y in range(h)]


def hsv_grid(w: int, h: int, hue_fn) -> list[list[int]]:
    """Build a frame from a callable(x, y) -> hue_deg (full sat/val)."""
    out = []
    for y in range(h):
        row = []
        for x in range(w):
            r, g, b = colorsys.hsv_to_rgb((hue_fn(x, y) % 360) / 360, 1.0, 1.0)
            row.append(rgb_to_pixel(round(r * 255), round(g * 255), round(b * 255)))
        out.append(row)
    return out