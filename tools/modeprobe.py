#!/usr/bin/env python3
"""Probe: which commands move the device's status mode byte (ea81 byte5)?"""
import asyncio, base64, json

import aiohttp

WS = "ws://192.168.4.228:80/"
RIGHT = "08:65:F0:6D:F1:59"


def half(word):
    return b"".join(word.to_bytes(2, "big") for _ in range(400))


async def main():
    stats = []
    async with aiohttp.ClientSession() as s:
        async with s.ws_connect(WS, timeout=60) as ws:
            await ws.send_json({"t": "disconnect", "slot": "right"})
            await asyncio.sleep(3)
            await ws.send_json({"t": "connect", "slot": "right", "address": RIGHT})
            while True:
                m = json.loads((await asyncio.wait_for(ws.receive(), 30)).data)
                if m["t"] == "connect_result":
                    print("connect:", m)
                    break

            async def step(label, msg, wait=2.5):
                stats.append((label, []))
                await ws.send_json(msg)
                end = asyncio.get_event_loop().time() + wait
                while asyncio.get_event_loop().time() < end:
                    try:
                        m = json.loads(
                            (await asyncio.wait_for(ws.receive(), 1)).data)
                        if m["t"] == "notify":
                            b = bytes.fromhex(m["hex"])
                            # envelope(8) + cmd(1) + ea 81 + res + meshH/L | mode pwr br r g b
                            if len(b) > 18 and b[8] == 0xEA and b[9] == 0x81:
                                stats[-1][1].append(
                                    f"cmd={b[7]:02x} mode={b[13]:02x} "
                                    f"pwr={b[14]:02x} br={b[15]:02x} "
                                    f"rgb={b[16]:02x}{b[17]:02x}{b[18]:02x}")
                            else:
                                stats[-1][1].append(m["hex"])
                    except asyncio.TimeoutError:
                        pass

            await step("baseline", {"t": "status"})
            await step("solid-red", {"t": "solid", "slot": "right",
                                     "pixel": 0x01FF})
            await step("effect-5", {"t": "effect", "slot": "right", "id": 5,
                                    "speed": 80, "brightness": 80})
            await step("play", {"t": "play", "slot": "right", "speed": 50,
                                "brightness": 100})
            frame = half(0x01FF) + half(0x01FF)  # both halves white
            await ws.send_json({"t": "upload_begin", "raw": True, "n": 1,
                                "speed": 50, "brightness": 100})
            await ws.send_json({"t": "upload_frame", "i": 0,
                                "b64": base64.b64encode(frame).decode()})
            await step("upload+play", {"t": "upload_end"}, wait=5)
            await step("post", {"t": "status"})

    for label, acks in stats:
        print(f"{label:12s} " + (" | ".join(acks) if acks else "(no ack)"))

asyncio.run(main())
