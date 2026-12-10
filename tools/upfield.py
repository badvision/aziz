#!/usr/bin/env python3
"""Field-test the corrected ea01/ea02/ea03 upload path: one raw frame."""
import asyncio, base64, json, sys

import aiohttp

WS = "ws://192.168.4.228:81/"
LEFT = "08:65:F0:6D:EF:75"
RIGHT = "08:65:F0:6D:F1:59"

# pixel16 word: hue(7)<<9 | sat(4)<<5 | val(5)
RED = 0x01FF
GREEN = ((16 << 9) | (15 << 5) | 31) & 0xFFFF  # hue 16*3=48deg? use wheel green: hue 42 -> 126deg
GREEN = (42 << 9) | (15 << 5) | 31


def half(word: int) -> bytes:
    return b"".join(word.to_bytes(2, "big") for _ in range(400))


async def main():
    async with aiohttp.ClientSession() as s:
        async with s.ws_connect(WS, timeout=60) as ws:
            async def until(pred, timeout=90):
                while True:
                    m = json.loads((await asyncio.wait_for(ws.receive(), timeout)).data)
                    print("<", m.get("t"), str(m)[:160])
                    if pred(m):
                        return m

            await ws.send_json({"t": "disconnect", "slot": "right"})
            await asyncio.sleep(3)
            await ws.send_json({"t": "connect", "slot": "right", "address": RIGHT})
            await until(lambda m: m["t"] == "connect_result" and m["slot"] == "right")
            # exit effect mode first: solid color command (proven to work)
            await ws.send_json({"t": "solid", "slot": "right", "pixel": 0x01FF})
            await asyncio.sleep(2)
            frame = half(GREEN) + half(RED)  # left half, then right half
            await ws.send_json({"t": "upload_begin", "raw": True, "n": 1,
                                "speed": 50, "brightness": 100})
            await ws.send_json({"t": "upload_frame", "i": 0,
                                "b64": base64.b64encode(frame).decode()})
            await ws.send_json({"t": "upload_end"})
            await until(lambda m: m["t"] in ("upload_done", "error"))
            end = asyncio.get_event_loop().time() + 8
            while asyncio.get_event_loop().time() < end:
                try:
                    m = json.loads((await asyncio.wait_for(ws.receive(), 2)).data)
                    print("<", m.get("t"), str(m)[:200])
                except asyncio.TimeoutError:
                    pass

asyncio.run(main())
