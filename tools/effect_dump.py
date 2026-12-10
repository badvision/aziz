#!/usr/bin/env python3
"""Behavioral dump of the curtain controller's effect-id catalog.

The pattern table lives inside a masked MCU (the PCB has no external flash),
so it cannot be read directly. But the controller echoes the *running* effect
id in byte 8 of its `EA 81` state notification and notifies after most
writes; the ESP32 bridge already relays those notifications verbatim as
{"t":"notify","hex":...} over its WebSocket.

  sweep  send E0 02 <id> ... for each id, record which ids stick
         (echo comes back as the requested id) vs which are rejected
         (echo stays on the previous id) -> the supported range.
  watch  just log echoed effect ids as they arrive; press the IR remote's
         "next sequence" button a few times to capture the true cycle,
         including ids the vendor app never exposes.

usage:
  .venv/bin/python tools/effect_dump.py sweep [--from 0 --to 63] [--ws ws://IP:81/]
  .venv/bin/python tools/effect_dump.py watch [--secs 90]
"""
import argparse
import asyncio
import json
import time

import aiohttp


def echo_effect(hexstr: str):
    """Running effect id from an EA 81 state notification, or None."""
    try:
        b = bytes.fromhex(hexstr.replace(" ", ""))
    except ValueError:
        return None
    if len(b) > 8 and b[0] == 0xEA and b[1] == 0x81:
        return b[8]
    return None


async def recv_notify(ws, pred, deadline):
    while time.monotonic() < deadline:
        try:
            m = json.loads((await asyncio.wait_for(ws.receive(), 2)).data)
        except asyncio.TimeoutError:
            continue
        if pred(m):
            return m
    return None


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["sweep", "watch"])
    ap.add_argument("--ws", default="ws://192.168.4.228:81/")
    ap.add_argument("--from", dest="lo", type=int, default=0)
    ap.add_argument("--to", dest="hi", type=int, default=63)
    ap.add_argument("--secs", type=float, default=90)
    a = ap.parse_args()

    async with aiohttp.ClientSession() as s, s.ws_connect(a.ws, timeout=10) as ws:
        if a.mode == "watch":
            print(f"watching {a.ws} for {a.secs}s — press remote 'next' ...")
            end = time.monotonic() + a.secs
            seen = []
            while time.monotonic() < end:
                m = await recv_notify(ws, lambda m: m.get("t") == "notify",
                                      time.monotonic() + 2)
                if not m:
                    continue
                eff = echo_effect(m.get("hex", ""))
                if eff is not None:
                    seen.append(eff)
                    print(f"  t={time.strftime('%H:%M:%S')} running effect id={eff}")
            print("cycle:", seen)
            return

        # sweep
        print(f"sweeping ids {a.lo}..{a.hi} on {a.ws}")
        accepted, rejected, silent = [], [], []
        prev = None
        for i in range(a.lo, a.hi + 1):
            await ws.send_str(json.dumps(
                {"t": "effect", "id": i, "speed": 80, "brightness": 80}))
            m = await recv_notify(ws, lambda m: m.get("t") == "notify",
                                  time.monotonic() + 1.5)
            eff = echo_effect(m["hex"]) if m else None
            if eff is None:
                silent.append(i)
            elif eff == i:
                accepted.append(i)
            else:
                rejected.append((i, eff))
            prev = eff if eff is not None else prev
            print(f"  id={i:2d} echo={eff if eff is not None else '--'}")
        print("accepted:", accepted)
        print("rejected (id, echo):", rejected)
        print("no notify:", silent)


if __name__ == "__main__":
    asyncio.run(main())