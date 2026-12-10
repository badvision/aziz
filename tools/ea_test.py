#!/usr/bin/env python3
"""Concept test: does our 0xAC controller accept the EA 01..04 saved-animation
protocol (the 128-255 frame path) instead of the 19-frame-capped E2 07/08?

Uploads a 2-frame animation (solid red -> solid blue) using the French/IOTBT
EA layout, through the ESP32 `raw` WS passthrough (no reflash). If the LEFT
curtain flashes red<->blue in a loop, EA 01..04 works on this controller and
the 19-frame cap is specific to the E2 07/08 RAM-buffer path.

Usage: .venv/bin/python tools/ea_test.py [slot] [speed]
"""
import asyncio
import json
import os
import struct
import sys

import websockets

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from curtainlib import lz4block

WS = "ws://192.168.4.228:81/"


def frame_solid(px: int) -> bytes:
    """800 B = 20x20 column-major BE u16, one color (orientation-independent)."""
    return bytes([(px >> 8) & 0xFF, px & 0xFF]) * 400


def build_ea(images, speed=30, bright=100):
    comp = [lz4block.compress(im) for im in images]
    total = sum(len(im) for im in images)
    # EA 01 header (French layout): EA 01 01 | total u32 BE | 17*00 | N | 0x0F
    ea01 = (bytes([0xEA, 0x01, 0x01]) + struct.pack(">I", total)
            + bytes(17) + bytes([len(comp)]) + bytes([0x0F]))
    # EA 02 table: EA 02 | N * (offset u32 BE + length u16 BE)
    ea02 = bytearray([0xEA, 0x02])
    off = 0
    for c in comp:
        ea02 += struct.pack(">IH", off, len(c))
        off += len(c)
    # EA 03 frames: EA 03 | index u16 BE (1-based) | compressed bytes
    ea03 = [bytes([0xEA, 0x03]) + struct.pack(">H", k) + c
            for k, c in enumerate(comp, 1)]
    # EA 04 end-of-frames, then E2 09 play (mode 01 = loop)
    ea04 = bytes([0xEA, 0x04, 0x00])
    e209 = bytes([0xE2, 0x09, 0x01, speed & 0xFF, bright & 0xFF, 0x00])
    return [ea01, bytes(ea02)] + ea03 + [ea04, e209]


async def run(slot: str, speed: int) -> None:
    cmds = build_ea([frame_solid(0x01FF), frame_solid(0xA1FF)], speed=speed)
    print(f"== EA 01..04 test: 2 frames (red->blue) -> {slot}, speed={speed} ==")
    async with websockets.connect(WS, max_size=None) as ws:
        for i, c in enumerate(cmds):
            if len(c) > 256:
                print(f"cmd {i} too long for raw buffer: {len(c)} B")
                return
            await ws.send(json.dumps({"t": "raw", "slot": slot, "hex": c.hex()}))
            while True:
                m = json.loads(await ws.recv())
                t = m.get("t")
                if t == "notify":
                    print(f"  notify[{m.get('slot')}]: {m.get('hex')}")
                elif t == "done" and m.get("op") == "raw":
                    break
                elif t == "error":
                    print("  ERR:", m)
                    return
            print(f"  sent[{i}] {c[:4].hex()}.. {len(c)}B")
            await asyncio.sleep(0.06)
    print("done — watch the", slot, "curtain for red<->blue flashing")


if __name__ == "__main__":
    slot = sys.argv[1] if len(sys.argv) > 1 else "left"
    speed = int(sys.argv[2]) if len(sys.argv) > 2 else 30
    asyncio.run(run(slot, speed))