#!/usr/bin/env python3
"""FPS ceiling probe, ack-rate variant: alternates full-frame GREEN/RED on the
right curtain at increasing fps and counts device notify acks per second.
Each accepted e2 0c paint answers with one notify, so acks/s is the rate at
which the controller actually consumes paints.

Usage: .venv/bin/python tools/fps_ladder.py [fps...]   (default 2 5 10 15 20)
"""
import asyncio
import base64
import json
import sys
import time

import aiohttp

WS = "ws://192.168.4.228:80/"
ADDR_RIGHT = "08:65:F0:6D:F1:59"
GREEN = (40 << 9) | (15 << 5) | 31
RED = (0 << 9) | (15 << 5) | 31


def half(w):
    return b"".join(w.to_bytes(2, "big") for c in range(400))


F0 = half(GREEN) * 2
F1 = half(RED) * 2


async def recv_text(ws, timeout):
    m = await asyncio.wait_for(ws.receive(), timeout)
    if m.type != aiohttp.WSMsgType.TEXT:
        return None
    return json.loads(m.data)


async def until(ws, pred, to=60):
    while True:
        m = await recv_text(ws, to)
        if m and pred(m):
            return m


async def main():
    fps_list = [float(a) for a in sys.argv[1:]] or [2, 5, 10, 15, 20]
    async with aiohttp.ClientSession() as s:
        async with s.ws_connect(WS, timeout=60) as ws:
            await ws.send_json({"t": "disconnect", "slot": "right"})
            await asyncio.sleep(3)
            await ws.send_json({"t": "connect", "slot": "right",
                                "address": ADDR_RIGHT})
            await until(ws, lambda m: m["t"] == "connect_result"
                        and m["slot"] == "right")
            await asyncio.sleep(2)
            for fps in fps_list:
                await ws.send_json({"t": "anim_stop"})
                await asyncio.sleep(0.5)
                await ws.send_json({"t": "anim_begin", "n": 2})
                await ws.send_json({"t": "anim_frame", "i": 0,
                                    "b64": base64.b64encode(F0).decode()})
                await ws.send_json({"t": "anim_frame", "i": 1,
                                    "b64": base64.b64encode(F1).decode()})
                await ws.send_json({"t": "anim_start", "fps": fps})
                await until(ws, lambda m: m["t"] == "anim_started", 20)
                # drain stale acks, then measure
                while True:
                    try:
                        await recv_text(ws, 0.2)
                    except asyncio.TimeoutError:
                        break
                t0 = time.time()
                acks = 0
                while time.time() - t0 < 5.0:
                    try:
                        m = await recv_text(ws, 0.5)
                    except asyncio.TimeoutError:
                        continue
                    if m and m.get("t") == "notify":
                        acks += 1
                dt = time.time() - t0
                print(f"fps={fps}: acks/s={acks / dt:.1f} "
                      f"(paints/s expected {fps})", flush=True)
                await ws.send_json({"t": "anim_stop"})
                await asyncio.sleep(0.3)


asyncio.run(main())