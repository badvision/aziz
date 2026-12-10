#!/usr/bin/env python3
"""Curtain editor server.

Serves the web editor (draw + animate + house preview) and bridges it to the
real BLE curtains (or two virtual ones in sim mode) over a WebSocket.

    .venv/bin/python editor/server.py [--port 8420] [--sim]

Then open http://localhost:8420 in a browser.

WS protocol (JSON, one message per object):
  client -> server:
    {"t":"scan"}
    {"t":"connect","slot":"left"|"right","address":"AA:..","sim":bool}
    {"t":"disconnect","slot":...}
    {"t":"upload_begin","n":int,"speed":int,"brightness":int}
    {"t":"upload_frame","i":int,"b64":str}
        one message per frame (40x20 TSV16 column-major, base64, 1600 bytes
        raw): bridges with small heaps never hold a whole timeline blob
    {"t":"upload_end"}
    {"t":"play","speed":int,"brightness":int}
    {"t":"power","on":bool}
    {"t":"effect","id":int,"speed":int,"brightness":int,"slot":"left"|"right"|omit}
    {"t":"solid","pixel":int}
    {"t":"status"}
    {"t":"ping"}
  anim_begin/anim_frame/anim_start/anim_stop and paint are handled by the
  ESP32 bridge (device-driven e2 0c paint streaming); when the server runs
  with --bridge they are relayed verbatim, together with every non-sim
  message, and the bridge's replies (anim_started/anim_stopped/anim_diag,
  progress, ...) are broadcast back to all clients.
  server -> client:
    {"t":"scan_result","devices":[...]}
    {"t":"connect_result","slot":...,"address":...,"ok":bool,"sim":bool,"error":...}
    {"t":"progress","slot":...,"i":int,"n":int}
    {"t":"upload_ready"}     accepted, validated upload_begin
    {"t":"upload_done","ok":bool,"stats":{...},"error":...}
    {"t":"done","op":...}
    {"t":"frame_ok","i":int}   per upload_frame ack (stop-and-wait)
    {"t":"status_result","devices":{...}}
    {"t":"pong"}
    {"t":"log","level":...,"msg":...}
    {"t":"error","msg":...}
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import struct
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from aiohttp import web

from curtainlib import pixels, protocol, upload
from curtainlib.device import CurtainDevice, CurtainGroup, DEFAULT_PACE
from curtainlib.sim import SimClient, VirtualCurtain

STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
SLOTS = ("left", "right")


class Hub:
    def __init__(self, default_sim: bool, bridge_url: str = ""):
        self.devices: dict[str, CurtainDevice | None] = {"left": None, "right": None}
        self.sims: dict[str, VirtualCurtain | None] = {"left": None, "right": None}
        self.default_sim = default_sim
        self.bridge_url = bridge_url
        self.bridge_ws = None          # set while the ESP32 relay is up
        self.clients: set[web.WebSocketResponse] = set()
        self.pending: dict | None = None   # in-flight chunked upload
        self.anim: dict | None = None      # in-flight anim_* stream (protocol
                                           # only; the ESP32 owns the real one)

    def group(self) -> CurtainGroup:
        return CurtainGroup(left=self.devices["left"], right=self.devices["right"])

    async def broadcast(self, msg: dict):
        data = json.dumps(msg, default=str)
        for ws in list(self.clients):
            try:
                await ws.send_str(data)
            except Exception:
                self.clients.discard(ws)

    async def log(self, msg: str, level: str = "info"):
        await self.broadcast({"t": "log", "level": level, "msg": msg})


async def bridge_relay(hub: Hub):
    """Keep one WS client to the ESP32 bridge; pipe traffic both ways so the
    editor drives the final-state architecture (ESP32 over wifi) instead of
    talking BLE from the Mac."""
    import aiohttp
    backoff = 1
    while True:
        try:
            async with aiohttp.ClientSession() as sess:
                async with sess.ws_connect(hub.bridge_url, heartbeat=30) as bws:
                    hub.bridge_ws = bws
                    await hub.log(f"bridge relay up: {hub.bridge_url}")
                    backoff = 1
                    async for msg in bws:
                        if msg.type != aiohttp.WSMsgType.TEXT:
                            continue
                        try:
                            m = json.loads(msg.data)
                        except json.JSONDecodeError:
                            continue
                        await hub.broadcast(m)
        except Exception as e:
            hub.bridge_ws = None
            await hub.log(f"bridge relay down: {e}", "error")
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30)


# ------------------------------------------------------------------ websocket

async def ws_handler(request: web.Request) -> web.WebSocketResponse:
    hub: Hub = request.app["hub"]
    ws = web.WebSocketResponse(max_msg_size=32 * 1024 * 1024)
    await ws.prepare(request)
    hub.clients.add(ws)
    await hub.log("editor connected")
    try:
        async for msg in ws:
            if msg.type != web.WSMsgType.TEXT:
                continue
            try:
                req = json.loads(msg.data)
            except json.JSONDecodeError:
                await ws.send_str(json.dumps({"t": "error", "msg": "bad json"}))
                continue
            if not isinstance(req, dict):
                await ws.send_str(json.dumps({"t": "error", "msg": "request must be a JSON object"}))
                continue
            try:
                await handle(hub, ws, req)
            except Exception as e:
                await hub.log(f"{req.get('t')}: {e}", "error")
                await ws.send_str(json.dumps({"t": "error", "msg": str(e)}))
    finally:
        hub.clients.discard(ws)
        if hub.pending is not None and hub.pending["owner"] is ws and not hub.pending["uploading"]:
            hub.pending = None
    return ws


async def handle(hub: Hub, ws: web.WebSocketResponse, req: dict):
    if not isinstance(req, dict):
        await ws.send_str(json.dumps({"t": "error", "msg": "request must be a JSON object"}))
        return
    t = req.get("t")
    pend = hub.pending
    if pend is not None and t not in ("status", "ping"):
        if (t not in ("upload_frame", "upload_end")
                or pend["owner"] is not ws or pend["uploading"]):
            await ws.send_str(json.dumps({"t": "error", "msg": "upload already in progress"}))
            return
    if hub.bridge_url and not req.get("sim"):
        if hub.bridge_ws is None:
            await ws.send_str(json.dumps({"t": "error", "msg": "bridge disconnected"}))
        else:
            await hub.bridge_ws.send_str(json.dumps(req))
        return
    if t == "scan":
        try:
            devs = await CurtainDevice.scan(timeout=float(req.get("timeout", 6)))
            await ws.send_str(json.dumps({
                "t": "scan_result",
                "devices": [{"address": d.address, "name": d.name, "rssi": d.rssi}
                            for d in devs],
            }))
        except Exception as e:
            await ws.send_str(json.dumps({
                "t": "scan_result", "devices": [],
                "error": f"{e} (macOS: allow Bluetooth for your terminal)"}))
    elif t == "connect":
        slot = req.get("slot", "left")
        if slot not in SLOTS:
            raise ValueError("slot must be left/right")
        await disconnect_slot(hub, slot)
        if req.get("sim") or hub.default_sim and not req.get("address"):
            sim = VirtualCurtain(f"IOTBT{slot[0].upper()}99")
            hub.sims[slot] = sim
            dev = CurtainDevice(address=sim.address, client=SimClient(sim), pace=0.0)
            hub.devices[slot] = dev
            try:
                await dev.connect()
            except BaseException:
                await disconnect_slot(hub, slot)
                raise
            await ws.send_str(json.dumps({"t": "connect_result", "slot": slot,
                                          "ok": True, "sim": True, "address": sim.address}))
            await hub.log(f"{slot}: virtual curtain connected")
        else:
            addr = req.get("address")
            if not addr:
                raise ValueError("address required")
            dev = CurtainDevice(address=addr, mtu=int(req.get("mtu", protocol.DEFAULT_MTU)),
                                pace=float(req.get("pace", DEFAULT_PACE)))
            hub.devices[slot] = dev
            await ws.send_str(json.dumps({"t": "connecting", "slot": slot}))
            ok, why = True, ""
            try:
                # bleak's own timeout never fires against a half-present
                # device on some stacks; cap it so the slot stays assignable
                await asyncio.wait_for(dev.connect(), timeout=20.0)
            except BaseException as e:
                await disconnect_slot(hub, slot)
                if not isinstance(e, Exception):
                    raise
                ok, why = False, str(e) or type(e).__name__
            await ws.send_str(json.dumps({"t": "connect_result", "slot": slot,
                                          "ok": ok, "sim": False, "error": why, "address": addr}))
            if ok:
                await hub.log(f"{slot}: connected to {addr}")
            else:
                await hub.log(f"{slot}: connect failed ({why})")
    elif t == "disconnect":
        slot = req.get("slot", "left")
        await disconnect_slot(hub, slot)
        await ws.send_str(json.dumps({"t": "done", "op": "disconnect"}))
    elif t in ("upload_begin", "upload_frame", "upload_end"):
        await handle_upload(hub, ws, req)
    elif t == "anim_begin":
        hub.anim = {"n": int(req.get("n", 0)), "frames": []}
    elif t == "anim_frame":
        if hub.anim is None:
            raise ValueError("anim_frame before anim_begin")
        i = int(req.get("i", -1))
        if i != len(hub.anim["frames"]):
            raise ValueError(f"anim out-of-order frame {i}")
        hub.anim["frames"].append(base64.b64decode(req.get("b64", "")))
        await ws.send_str(json.dumps({"t": "frame_ok", "i": i}))
    elif t == "anim_start":
        if hub.anim is None or len(hub.anim["frames"]) != hub.anim["n"]:
            raise ValueError("anim_start without complete timeline")
        await ws.send_str(json.dumps({"t": "anim_started",
                                      "fps": int(req.get("fps", 10))}))
    elif t == "anim_stop":
        hub.anim = None
        await ws.send_str(json.dumps({"t": "anim_stopped"}))
    elif t == "play":
        await hub.group().play(int(req.get("speed", 75)), int(req.get("brightness", 100)))
        await ws.send_str(json.dumps({"t": "done", "op": "play"}))
    elif t == "power":
        await hub.group().power(bool(req.get("on")))
        await ws.send_str(json.dumps({"t": "done", "op": "power"}))
    elif t == "effect":
        slot = req.get("slot")
        slots = [slot] if slot in ("left", "right") else ["left", "right"]
        for s in slots:
            if hub.devices[s]:
                await hub.devices[s].effect(int(req.get("id", 1)), int(req.get("speed", 80)),
                                            int(req.get("brightness", 80)))
        await ws.send_str(json.dumps({"t": "done", "op": "effect"}))
    elif t == "solid":
        for dev in hub.group().devices:
            await dev.solid_color(int(req.get("pixel", 0)))
        await ws.send_str(json.dumps({"t": "done", "op": "solid"}))
    elif t == "status":
        info = {}
        for slot in SLOTS:
            dev = hub.devices.get(slot)
            sim = hub.sims.get(slot)
            info[slot] = {
                "connected": bool(dev and dev.connected),
                "address": dev.address if dev else None,
                "sim": sim is not None,
                "notifications": len(dev.notifications) if dev else 0,
            }
            if sim:
                info[slot]["frames"] = len(sim.frames)
                info[slot]["playing"] = sim.status.playing
                info[slot]["mode"] = sim.status.mode
        await ws.send_str(json.dumps({"t": "status_result", "devices": info}))
    elif t == "ping":
        await ws.send_str(json.dumps({"t": "pong"}))
    else:
        await ws.send_str(json.dumps({"t": "error", "msg": f"unknown t: {t}"}))

async def handle_upload(hub: Hub, ws: web.WebSocketResponse, req: dict):
    """Own the timeline until BLE completion; no failed transfer can resume."""
    pend = hub.pending
    if pend is not None and (req["t"] == "upload_begin" or pend["owner"] is not ws or pend["uploading"]):
        await ws.send_str(json.dumps({"t": "error", "msg": "upload already in progress"}))
        return
    try:
        t = req["t"]
        if t == "upload_begin":
            n = int(req.get("n", 0))
            speed = int(req.get("speed", 75))
            brightness = int(req.get("brightness", 100))
            if not 1 <= n <= upload.MAX_FRAMES:
                raise ValueError(f"upload requires 1..{upload.MAX_FRAMES} frames")
            if not 0 <= speed <= 100 or not 0 <= brightness <= 100:
                raise ValueError("speed and brightness must be 0..100")
            grp = hub.group()
            devices = grp.devices
            if not devices or any(not dev.connected for dev in devices):
                raise ValueError("no devices connected or a device is disconnected")
            hub.pending = {"owner": ws, "uploading": False, "frames": [], "n": n,
                           "speed": speed, "brightness": brightness, "group": grp}
            await ws.send_str(json.dumps({"t": "upload_ready"}))
        elif t == "upload_frame":
            if pend is None:
                raise ValueError("upload_frame before upload_begin")
            i = int(req.get("i", -1))
            if i < 0 or i >= pend["n"] or i > len(pend["frames"]):
                raise ValueError(f"out-of-order frame {i}, expected {len(pend['frames'])}")
            raw = base64.b64decode(req.get("b64", ""), validate=True)
            if len(raw) != 1600:
                raise ValueError("upload frame must contain 1600 bytes (40x20 TSV16)")
            if i < len(pend["frames"]):
                if pend["frames"][i] != raw:
                    raise ValueError(f"conflicting retry of frame {i}")
            else:
                pend["frames"].append(raw)
            await ws.send_str(json.dumps({"t": "frame_ok", "i": i}))
        else:
            if pend is None:
                raise ValueError("upload_end without upload_begin")
            if len(pend["frames"]) != pend["n"]:
                raise ValueError(f"got {len(pend['frames'])} of {pend['n']} frames")
            pend["uploading"] = True
            try:
                frames = [pixels.unpack_frame(raw, 40, 20) for raw in pend["frames"]]
                grp = pend["group"]
                if not grp.devices or any(not dev.connected for dev in grp.devices):
                    raise ValueError("no devices connected or a device is disconnected")

                def prog(side, i, n, p):
                    asyncio.get_running_loop().create_task(
                        hub.broadcast({"t": "progress", "slot": side, "i": i, "n": n}))

                await grp.upload_timeline(frames, pend["speed"], pend["brightness"], progress=prog)
                st = upload.stats(upload.Animation([pixels.crop(f, 0, 0, 20, 20) for f in frames]))
                await ws.send_str(json.dumps({"t": "upload_done", "ok": True, "stats": st}))
                await hub.log(f"upload done: {st}")
            finally:
                hub.pending = None
    except Exception as e:
        hub.pending = None
        why = str(e) or type(e).__name__
        await ws.send_str(json.dumps({"t": "error", "msg": why}))
        await ws.send_str(json.dumps({"t": "upload_done", "ok": False, "error": why}))
        await hub.log(f"{req['t']}: {why}", "error")



async def disconnect_slot(hub: Hub, slot: str):
    dev = hub.devices.get(slot)
    if dev:
        try:
            await dev.disconnect()
        except Exception:
            pass
    hub.devices[slot] = None
    hub.sims[slot] = None


# --------------------------------------------------------------------- http

async def index(request: web.Request) -> web.FileResponse:
    return web.FileResponse(os.path.join(STATIC, "index.html"))


async def scenes_file(request: web.Request) -> web.FileResponse:
    return web.FileResponse(os.path.join(STATIC, "..", os.path.basename(request.path)))


@web.middleware
async def no_cache(request: "web.Request", handler) -> "web.Response":
    # the editor is a live tool, not a site: a stale cached app.js after a
    # reflash is a support nightmare, so never let the browser keep it
    resp = await handler(request)
    resp.headers["Cache-Control"] = "no-store"
    return resp


def make_app(default_sim: bool = False, bridge_url: str = "") -> web.Application:
    app = web.Application()
    app["hub"] = Hub(default_sim, bridge_url)
    app.middlewares.append(no_cache)
    app.router.add_get("/", index)
    app.router.add_get("/ws", ws_handler)

    app.router.add_get("/scenes.idx", scenes_file)
    app.router.add_get("/scenes.bin", scenes_file)
    app.router.add_get("/scenes_sheet.png", scenes_file)
    app.router.add_static("/static/", STATIC)
    if bridge_url:
        async def _relay(app):
            app["_relay_task"] = asyncio.create_task(bridge_relay(app["hub"]))
        app.on_startup.append(_relay)
    return app


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--port", type=int, default=8420)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--sim", action="store_true",
                    help="default to virtual curtains (no Bluetooth needed)")
    ap.add_argument("--bridge", default="",
                    help="ESP32 bridge WS URL (e.g. ws://192.168.4.228:80/); "
                         "device ops are relayed there instead of local BLE")
    args = ap.parse_args()
    app = make_app(args.sim, args.bridge)
    web.run_app(app, host=args.host, port=args.port, print=None)


if __name__ == "__main__":
    main()