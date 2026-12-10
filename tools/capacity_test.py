#!/usr/bin/env python3
"""Measure the controller's frame-buffer cap by uploading unmodified prefixes
of the 3D Present project over the ESP32 bridge WS API.

Usage: .venv/bin/python tools/capacity_test.py N [speed] [brightness]

Reproduces the editor's exact wire bytes: project frames are stored canonical
(column-major big-endian TSV16, 1600 B = both 20x20 halves); the editor applies
a per-side horizontal mirror (flipSides) before upload, which on the wire is
equivalent to reversing the 40-byte column blocks within each half.
"""
import asyncio
import base64
import json
import sys
import time

import websockets

WS = "ws://192.168.4.228:81/"
PROJ = "/Users/brobert/Downloads/3D Present.json"


def mirror(wire: bytes) -> bytes:
    """flipSides equivalent on a 1600 B column-major BE wire.

    Column x occupies bytes [40x, 40x+40). Left half (x<20) maps to 19-x,
    right half (x>=20) maps to 59-x  =>  reverse each half's column blocks.
    """
    assert len(wire) == 1600, f"expected 1600 B wire, got {len(wire)}"
    blocks = [wire[40 * i:40 * (i + 1)] for i in range(40)]
    blocks[0:20] = blocks[0:20][::-1]
    blocks[20:40] = blocks[20:40][::-1]
    return b"".join(blocks)


async def run(n: int, speed: int, bright: int) -> None:
    d = json.load(open(PROJ))
    frames = d["frames"][:n]
    assert len(frames) == n, f"project has only {len(frames)} frames"
    print(f"== uploading {n}-frame prefix (speed={speed} bright={bright}) ==")
    async with websockets.connect(WS, max_size=None) as ws:
        await ws.send(json.dumps(
            {"t": "upload_begin", "n": n, "speed": speed, "brightness": bright}))
        while True:
            m = json.loads(await ws.recv())
            if m.get("t") == "upload_ready":
                break
            if m.get("t") == "error":
                print("BEGIN ERR:", m)
                return
        for i, b64 in enumerate(frames):
            wire = mirror(base64.b64decode(b64))
            await ws.send(json.dumps(
                {"t": "upload_frame", "i": i,
                 "b64": base64.b64encode(wire).decode()}))
            while True:
                m = json.loads(await ws.recv())
                if m.get("t") == "frame_ok" and m.get("i") == i:
                    break
                if m.get("t") == "error":
                    print(f"FRAME {i} ERR:", m)
                    return
            print(f"  frame {i+1}/{n} staged")
        await ws.send(json.dumps({"t": "upload_end"}))
        t0 = time.time()
        while time.time() - t0 < 90:
            m = json.loads(await ws.recv())
            if m.get("t") in ("progress",):
                continue
            print("  <", m)
            if m.get("t") == "upload_done":
                print(f"RESULT N={n}: ok={m.get('ok')} targets={m.get('targets')} "
                      f"uploaded={m.get('uploaded')} frames={m.get('frames')}")
                return
            if m.get("t") == "error":
                print("END ERR:", m)
                return
        print("timeout waiting for upload_done")


if __name__ == "__main__":
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 20
    speed = int(sys.argv[2]) if len(sys.argv) > 2 else 75
    bright = int(sys.argv[3]) if len(sys.argv) > 3 else 100
    asyncio.run(run(n, speed, bright))