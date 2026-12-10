#!/usr/bin/env python3
"""Live draw-scrolling marquee via the e2 06 draw path (no upload).

The vendor ea-upload frame payload uses an un-reversed RLE (bitmap.md chunks),
so uploaded lz4 blobs crash the controller; e2 06 draw is the hardware-verified
live path (same one the HA bridge project uses). Per frame: redraw red
background, then white glyph mask. 54B per command = one BLE write.

usage: scroll.py [TEXT] [FPS] [SLOTS]
"""
import asyncio
import sys
import time

sys.path.insert(0, ".")
import aiohttp

from marquee import FONT, ADV, TOP, RED, WHITE, glyph_grid

WS = "ws://192.168.4.228:80/"


def white_mask(text, k):
    bits = bytearray(50)
    width = len(text) * ADV
    loop = width + 20
    for i, ch in enumerate(text):
        pos = (i * ADV - k) % loop
        for r, c in glyph_grid(ch, pos - 20):
            col = c + 20  # right half column inside 40-wide grid
            b = (col - 20) * 20 + r
            bits[b // 8] |= 1 << (7 - b % 8)
    return bits.hex().upper()


FULL = "FF" * 50


async def main():
    text = (sys.argv[1] if len(sys.argv) > 1 else "KAIROS").upper()
    fps = float(sys.argv[2]) if len(sys.argv) > 2 else 5
    slots = (sys.argv[3] if len(sys.argv) > 3 else "right").split(",")
    loop = len(text) * ADV + 20
    async with aiohttp.ClientSession() as s:
        async with s.ws_connect(WS, timeout=600) as ws:
            # e2 06 draws only accumulate inside draw mode (E0 0E 01); without
            # it the device commits each draw standalone (symptom: sparse dots).
            for slot in slots:
                await ws.send_json({"t": "raw", "slot": slot, "hex": "E00E01"})
            await asyncio.sleep(0.2)
            k = 0
            t0 = time.time()
            while time.time() - t0 < 600:
                for slot in slots:
                    hx = "E206006464" + FULL  # red bg
                    await ws.send_json({"t": "raw", "slot": slot, "hex": hx})
                    await ws.send_json({"t": "raw", "slot": slot,
                                        "hex": "E206000064" + white_mask(text, k)})  # white glyph
                k = (k + 1) % loop
                await asyncio.sleep(1.0 / fps)


if __name__ == "__main__":
    asyncio.run(main())
