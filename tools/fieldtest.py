#!/usr/bin/env python3
"""Bench test against the real ESP32 bridge: scan, connect both curtains,
set left=blue right=green. Usage: fieldtest.py [bridge_ip]"""
import asyncio
import sys

import aiohttp

sys.path.insert(0, ".")
from curtainlib import pixels

IP = sys.argv[1] if len(sys.argv) > 1 else "192.168.4.228"


async def main() -> None:
    async with aiohttp.ClientSession() as s:
        async with s.ws_connect(f"ws://{IP}:81/", timeout=20) as ws:
            print("ws connected")
            await ws.send_json({"t": "scan"})
            devs = []
            for _ in range(12):
                try:
                    m = await ws.receive(timeout=1.5)
                except asyncio.TimeoutError:
                    continue
                if m.type != aiohttp.WSMsgType.TEXT:
                    continue
                d = m.json()
                print("<<", {k: v for k, v in d.items() if k != "devices"} or d.get("t"))
                if d.get("t") == "scan_result":
                    devs = d["devices"]
                    break
            if not devs:
                print("NO DEVICES ADVERTISING")
                return
            for i, dev in enumerate(devs[:2]):
                slot = "left" if i == 0 else "right"
                await ws.send_json({"t": "connect", "slot": slot,
                                    "address": dev["address"]})
                print(f"connect {slot} -> {dev['address']}")
            for _ in range(15):
                await ws.send_json({"t": "status"})
                try:
                    m = await ws.receive(timeout=2.0)
                except asyncio.TimeoutError:
                    m = None
                if m is None or m.type != aiohttp.WSMsgType.TEXT:
                    await asyncio.sleep(1)
                    continue
                d = m.json()
                st = d.get("devices", {})
                if st.get("left", {}).get("connected") and \
                        st.get("right", {}).get("connected"):
                    print("both connected:", st)
                    break
                await asyncio.sleep(1)
            await ws.send_json({"t": "solid", "slot": "left",
                                "pixel": pixels.rgb_to_pixel(0, 0, 255)})
            await ws.send_json({"t": "solid", "slot": "right",
                                "pixel": pixels.rgb_to_pixel(0, 255, 0)})
            print("sent solid blue=left green=right")
            for _ in range(4):
                try:
                    m = await ws.receive(timeout=1.5)
                except asyncio.TimeoutError:
                    continue
                if m.type == aiohttp.WSMsgType.TEXT:
                    print("<<", m.data[:200])


asyncio.run(main())