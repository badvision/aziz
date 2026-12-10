#!/usr/bin/env python3
"""Upload a scrolling-text animation to the curtains via the bridge WS.

Left half stays a static 'L' (red bg, white glyph); right half scrolls TEXT.
Frames are 40x20 TSV16 column-major raw words; the bridge lz4-compresses and
sends them with the vendor ea01/ea02/ea03/ea04 sequence.

usage: marquee.py [TEXT] [SPEED 0-75]
"""
import asyncio
import base64
import sys
import time

sys.path.insert(0, ".")
import aiohttp

from curtainlib import pixels

WS = "ws://192.168.4.228:80/"

# 5x7 font, rows left-aligned in 8 bits (bit7 = leftmost pixel column)
FONT = {
    "K": [0x88, 0x90, 0xA0, 0xC0, 0xA0, 0x90, 0x88],
    "A": [0x70, 0x88, 0x88, 0xF8, 0x88, 0x88, 0x88],
    "I": [0x70, 0x20, 0x20, 0x20, 0x20, 0x20, 0x70],
    "R": [0xF0, 0x88, 0x88, 0xF0, 0xA0, 0x90, 0x88],
    "O": [0x70, 0x88, 0x88, 0x88, 0x88, 0x88, 0x70],
    "S": [0x78, 0x80, 0x80, 0x70, 0x08, 0x08, 0xF0],
    "L": [0x80, 0x80, 0x80, 0x80, 0x80, 0x80, 0xF0],
    " ": [0] * 7,
}
RED = 0x01FF  # vendor-capture words
WHITE = 0x001F
ADV = 6  # glyph advance in columns
TOP = 6  # text top row (7 rows -> 6..12)


def glyph_grid(ch, x0):
    """yield (row, col) lit pixels for ch placed at column x0 (may be <0)."""
    rows = FONT.get(ch, FONT[" "])
    for r in range(7):
        for c in range(5):
            if rows[r] & (0x80 >> c):
                col = x0 + c
                if 0 <= col < 20:
                    yield TOP + r, col


def build_frames(text):
    width = len(text) * ADV
    loop = width + 20  # seamless wrap: text width + curtain width
    frames = []
    for k in range(loop):
        px = [[RED] * 40 for _ in range(20)]
        for r, c in glyph_grid("L", 8):  # static left half
            px[r][c] = WHITE
        for i, ch in enumerate(text):
            pos = (i * ADV - k) % loop
            for r, c in glyph_grid(ch, pos - 20):  # right half starts at col 20
                px[r][c + 20] = WHITE
        frames.append(px)
    return frames


async def main():
    text = (sys.argv[1] if len(sys.argv) > 1 else "KAIROS").upper()
    speed = int(sys.argv[2]) if len(sys.argv) > 2 else 30
    frames = build_frames(text)
    print(f"{len(frames)} frames, text={text!r} speed={speed}")
    async with aiohttp.ClientSession() as s:
        async with s.ws_connect(WS, timeout=180) as ws:
            await ws.send_json({"t": "upload_begin", "n": len(frames),
                                "speed": speed, "brightness": 100})
            for i, px in enumerate(frames):
                await ws.send_json({"t": "upload_frame", "i": i,
                                    "b64": base64.b64encode(pixels.pack_frame(px)).decode()})
            await ws.send_json({"t": "upload_end"})
            t0 = time.time()
            while time.time() - t0 < 120:
                try:
                    m = await ws.receive(timeout=5.0)
                except asyncio.TimeoutError:
                    continue
                if m.type != aiohttp.WSMsgType.TEXT:
                    continue
                d = m.data
                if "upload_done" in d or "error" in d:
                    print("<<", d[:200])
                    if "upload_done" in d:
                        break
    print("elapsed %.1fs" % (time.time() - t0))


if __name__ == "__main__":
    asyncio.run(main())
