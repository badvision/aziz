#!/usr/bin/env python3
"""End-to-end WS protocol test against the editor server (sim mode)."""
import asyncio, base64, json, sys

sys.path.insert(0, ".")
from curtainlib import pixels, patterns

import aiohttp

URL = sys.argv[1] if len(sys.argv) > 1 else "ws://127.0.0.1:8420/ws"

async def main():
    async with aiohttp.ClientSession() as sess:
        async with sess.ws_connect(URL, max_msg_size=32 << 20) as ws:
            async def recv_until(pred, timeout=30):
                while True:
                    m = json.loads((await asyncio.wait_for(ws.receive(), timeout)).data)
                    if pred(m):
                        return m

            async def send(**kw):
                await ws.send_str(json.dumps(kw))

            # connect two virtual curtains
            await send(t="connect", slot="left", sim=True)
            await recv_until(lambda m: m["t"] == "connect_result" and m["slot"] == "left")
            await send(t="connect", slot="right", sim=True)
            await recv_until(lambda m: m["t"] == "connect_result" and m["slot"] == "right")
            print("connect: ok")

            # upload 8 heart frames (40x20 master, column-major wire bytes)
            grids = patterns.heart_frames(8)
            payload = [base64.b64encode(pixels.pack_frame(g)).decode() for g in grids]
            await send(t="upload_begin", n=len(payload), speed=75, brightness=100)
            await recv_until(lambda m: m["t"] == "upload_ready")
            for i, b in enumerate(payload):
                await send(t="upload_frame", i=i, b64=b)
                await recv_until(lambda m: m["t"] == "frame_ok" and m["i"] == i)
            await send(t="upload_end")
            prog = await recv_until(lambda m: m["t"] == "progress")
            done = await recv_until(lambda m: m["t"] == "upload_done")
            assert done["ok"] is True, done
            print(f"upload: ok  progress={prog['i']}/{prog['n']}  stats={done['stats']}")

            # status should show 8 stored frames per sim, playing
            await send(t="status")
            st = await recv_until(lambda m: m["t"] == "status_result")
            for slot, info in st["devices"].items():
                assert info["connected"] and info["sim"], info
                assert info["frames"] == 8, info
                assert info["playing"], info
            print("status: ok", {k: (v["frames"], v["mode"], v["playing"]) for k, v in st["devices"].items()})

            # device commands
            for cmd in [dict(t="solid", pixel=0xBEEF),
                        dict(t="effect", id=5, speed=80, brightness=80),
                        dict(t="play", speed=75, brightness=100),
                        dict(t="power", on=True),
                        dict(t="power", on=False)]:
                await send(**cmd)
                await recv_until(lambda m: m["t"] == "done")
            print("device cmds: ok")

            # disconnect
            await send(t="disconnect", slot="left")
            await recv_until(lambda m: m["t"] == "done")
            await send(t="status")
            st = await recv_until(lambda m: m["t"] == "status_result")
            assert not st["devices"]["left"]["connected"]
            print("disconnect: ok")

    print("ALL BRIDGE TESTS PASSED")

asyncio.run(main())