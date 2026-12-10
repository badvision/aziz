#!/usr/bin/env python3
"""Deterministic upload regressions, without BLE: .venv/bin/python tools/uploadtest.py."""
import asyncio
import base64
import json
import os
import struct
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from curtainlib import pixels, protocol, upload
from curtainlib.device import CurtainDevice, CurtainGroup
from curtainlib.sim import SimClient, VirtualCurtain
from editor.server import Hub, handle


def envelope(body, ctrl=5, seq=13, marker=0x15):
    lengths = struct.pack(">HH", len(body), len(body) + 1) if ctrl & 1 else struct.pack(">HB", len(body), len(body) + 1)
    return bytes([ctrl, seq, 0x80, 0]) + lengths + bytes([marker]) + body


class ParserTests(unittest.TestCase):
    def test_versions_preserve_metadata(self):
        body = bytes.fromhex("e20703")
        for ctrl in (0, 1, 4, 5):
            with self.subTest(ctrl=ctrl):
                n = protocol.parse_notification(envelope(body, ctrl))
                self.assertEqual((n.ctrl, n.seq, n.frag_ctrl, n.total_len, n.marker, n.payload),
                                 (ctrl, 13, 0x8000, len(body), 0x15, body))
        n = protocol.parse_notification(envelope(b"\x71", marker=0x77))
        self.assertEqual((n.marker, n.payload), (0x77, b"\x71"))

    def test_bare_echo_and_status(self):
        for body in (bytes.fromhex("e20703"), bytes.fromhex("ea8101e20703")):
            self.assertEqual(protocol.parse_notification(body).payload, body)

    def test_invalid_envelopes_do_not_expose_echo(self):
        valid = envelope(bytes.fromhex("e20703"))
        packets = [valid[:end] for end in range(len(valid))]
        packets += [valid + b"\x00", valid[:4] + b"\x00\x04" + valid[6:],
                    valid[:6] + b"\x00\x03" + valid[8:],
                    b"\x85" + valid[1:], valid[:2] + b"\x00\x00" + valid[4:],
                    envelope(bytes.fromhex("e207")), bytes.fromhex("e20703ff")]
        for packet in packets:
            with self.subTest(packet=packet.hex()):
                self.assertEqual(protocol.parse_notification(packet).payload, b"")
        for ctrl in (0x40, 0x41, 0x44, 0x45):
            self.assertEqual(protocol.parse_notification(envelope(bytes.fromhex("e20703"), ctrl)).payload, b"")

    def test_status_body_is_not_an_echo(self):
        packet = envelope(bytes.fromhex("ea8101e20801"))
        self.assertEqual(protocol.parse_notification(packet).payload, bytes.fromhex("ea8101e20801"))

    def test_observed_live_begin_echo(self):
        n = protocol.parse_notification(bytes.fromhex("051680000003000415e20703"))
        self.assertEqual((n.seq, n.marker, n.payload), (0x16, 0x15, bytes.fromhex("e20703")))

    def test_truncated_contract_status_is_rejected(self):
        raw = bytes.fromhex("050d8000001a001b15ea810100ac0323740132f00000000000010190000001020300")
        n = protocol.parse_notification(raw)
        self.assertEqual((n.ctrl, n.seq, n.total_len, n.marker, n.payload),
                         (5, 13, 26, 0x15, b""))

    def test_synthetic_v1_status_has_consistent_lengths(self):
        # Synthetic body25 fixture, not a complete live capture.
        raw = bytes.fromhex("050d80000019001a15ea810100ac0323740132f00000000000010190000001020300")
        n = protocol.parse_notification(raw)
        self.assertEqual((n.ctrl, n.seq, n.total_len, n.marker, n.payload),
                         (5, 13, 25, 0x15, raw[9:]))

    def test_unknown_notification_markers_cannot_ack_upload(self):
        dev = CurtainDevice()
        dev._expected_ack = (7, 3)
        dev._on_notify(None, envelope(bytes.fromhex("e20703"), marker=0x77))
        self.assertIsNone(dev._up_ack)
        for marker in (0x15, 0x16):
            dev._on_notify(None, envelope(bytes.fromhex("e20703"), marker=marker))
            self.assertEqual(dev._up_ack, (7, 3))
            dev._up_ack = None


class FaultClient(SimClient):
    def __init__(self, sim, fault):
        super().__init__(sim)
        self.fault = fault

    def _emit(self, sender, data):
        n = protocol.parse_notification(data)
        if n.payload[:2] == b"\xe2\x07":
            body = n.payload
            if self.fault == "timeout":
                return
            if self.fault == "status":
                body = b"\xea\x81\x01\xe2\x07\x01"
            elif self.fault == "wrong_count":
                body = b"\xe2\x07\x02"
            elif self.fault == "truncated":
                body = body[:2]
            elif self.fault == "stale":
                body = b"\xea\x01\x00"
            return super()._emit(sender, envelope(body))
        super()._emit(sender, data)

    async def write_gatt_char(self, uuid, data, response=False, write_char=None):
        if self.fault in ("write", "write_timeout") and data[9:11] == b"\xe2\x08":
            if self.fault == "write_timeout":
                raise TimeoutError("frame GATT write timed out")
            raise OSError("frame GATT write failed")
        await super().write_gatt_char(uuid, data, response, write_char)


class FrameWriteClient(SimClient):
    """Require acknowledged frame writes, with injectable fragment failure."""
    def __init__(self, sim, fail_at=None):
        super().__init__(sim)
        self.fail_at = fail_at
        self.frame_writes = 0
        self._frame = False

    async def write_gatt_char(self, uuid, data, response=False, write_char=None):
        frag = int.from_bytes(data[2:4], "big")
        if frag & 0x7fff == 0:
            self._frame = data[9:11] == b"\xe2\x08"
        if self._frame:
            if not response:
                raise OSError("frame requires acknowledged GATT writes")
            self.frame_writes += 1
            if self.frame_writes == self.fail_at:
                raise OSError("frame GATT write failed")
        await super().write_gatt_char(uuid, data, response, write_char)
        if frag & 0x8000:
            self._frame = False


class DeviceTests(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_frame_dimensions_never_reach_device(self):
        sim = VirtualCurtain()
        dev = CurtainDevice(client=SimClient(sim), pace=0)
        for frame in ([[0] * 19 for _ in range(20)], [[0] * 20 for _ in range(19)],
                      [[0] * 20] * 19 + [[0] * 21]):
            with self.assertRaisesRegex(ValueError, "20x20"):
                await dev.upload_animation(upload.Animation([frame]))
        self.assertEqual(sim.writes, [])

    async def test_failure_never_plays(self):
        for fault in ("write", "write_timeout", "timeout", "status", "wrong_count", "truncated", "stale"):
            with self.subTest(fault=fault):
                sim = VirtualCurtain()
                dev = CurtainDevice(client=FaultClient(sim, fault), pace=0, do_handshake=False)
                dev._up_ack = (7, 1)  # A queued prior upload must not authorize this send.
                await dev._client.start_notify(protocol.NOTIFY_UUID, dev._on_notify)
                original = dev._wait_upload_ack
                async def fast(payload, timeout):
                    return await original(payload, 0)
                dev._wait_upload_ack = fast
                with self.assertRaises((RuntimeError, OSError)):
                    await dev.upload_animation(upload.Animation([[[0] * 20 for _ in range(20)]]))
                self.assertFalse(sim.status.playing)
                self.assertFalse(any(p.startswith(b"\xe2\x09") for p in sim.commands))

    async def test_begin_wait_ignores_wrong_count_then_accepts_matching_count(self):
        dev = CurtainDevice()
        dev._expected_ack = (7, 1)
        dev._on_notify(None, envelope(bytes.fromhex("e20702")))
        self.assertIsNone(dev._up_ack)
        async def matching():
            await asyncio.sleep(0)
            dev._on_notify(None, envelope(bytes.fromhex("e20701")))
        task = asyncio.create_task(matching())
        self.assertTrue(await dev._wait_upload_ack(bytes.fromhex("e20701"), 0.1))
        await task

    async def test_stale_echo_before_send_and_obsolete_ack_cannot_authorize(self):
        dev = CurtainDevice()
        dev._on_notify(None, bytes.fromhex("e20701"))
        self.assertIsNone(dev._up_ack)
        dev._expected_ack = (7, 1)
        dev._on_notify(None, bytes.fromhex("ea0100"))
        dev._on_notify(None, envelope(bytes.fromhex("ea8101e20701")))
        self.assertFalse(await dev._wait_upload_ack(bytes.fromhex("e20701"), 0))
        dev._expected_ack = (8, 1)
        dev._on_notify(None, envelope(bytes.fromhex("e20801")))
        self.assertIsNone(dev._up_ack)

    async def test_frame_writes_complete_without_app_echo(self):
        sim = VirtualCurtain()
        client = FrameWriteClient(sim)
        dev = CurtainDevice(client=client, pace=0, write_response=False)
        await client.start_notify(protocol.NOTIFY_UUID, dev._on_notify)
        anim = upload.Animation([pixels.solid(20, 20, px) for px in (0x01ff, 0x51ff, 0)])
        await dev.upload_animation(anim)
        self.assertEqual(sim.frames, anim.raw_frames())
        self.assertTrue(sim.status.playing)
        self.assertFalse(any(n.payload[:2] == b"\xe2\x08" for n in dev.notifications))

    async def test_first_middle_last_fragment_failure_never_plays(self):
        anim = upload.Animation([pixels.solid(20, 20, px) for px in (0x01ff, 0x51ff, 0)])
        payloads = upload.build_payloads(anim, with_play=False)[1:]
        count = sum(len(protocol.Framer().fragments(p)) for p in payloads)
        for fail_at in (1, count // 2, count):
            with self.subTest(fail_at=fail_at):
                sim = VirtualCurtain()
                client = FrameWriteClient(sim, fail_at)
                dev = CurtainDevice(client=client, pace=0)
                dev.connected = True
                await client.start_notify(protocol.NOTIFY_UUID, dev._on_notify)
                with self.assertRaisesRegex(OSError, "GATT write failed"):
                    await dev.upload_animation(anim)
                self.assertFalse(sim.status.playing)
                self.assertFalse(any(p[:2] == b"\xe2\x09" for p in sim.commands))
                self.assertFalse(dev.connected)

    async def test_first_curtain_does_not_play_when_second_fails(self):
        left, right = VirtualCurtain(), VirtualCurtain()
        good = CurtainDevice(client=SimClient(left), pace=0)
        bad = CurtainDevice(client=FaultClient(right, "write"), pace=0)
        for dev in (good, bad):
            await dev._client.start_notify(protocol.NOTIFY_UUID, dev._on_notify)
        with self.assertRaises(OSError):
            await CurtainGroup(good, bad).upload_timeline([[[0] * 40 for _ in range(20)]])
        self.assertFalse(left.status.playing)
        self.assertFalse(right.status.playing)

    async def test_settle_after_both_uploads_before_either_play(self):
        events = []
        class ObservedClient(SimClient):
            def __init__(self, sim, side):
                super().__init__(sim)
                self.side = side
            async def write_gatt_char(self, *args, **kwargs):
                before = len(self.sim.commands)
                await super().write_gatt_char(*args, **kwargs)
                if len(self.sim.commands) == before:
                    return
                command = self.sim.commands[-1]
                if command[:2] == b"\xe2\x08":
                    events.append("stored " + self.side)
                elif command[:2] == b"\xe2\x09":
                    events.append("play " + self.side)
        devices = []
        for side in ("A", "B"):
            client = ObservedClient(VirtualCurtain(), side)
            dev = CurtainDevice(client=client, pace=0.001)
            await client.start_notify(protocol.NOTIFY_UUID, dev._on_notify)
            devices.append(dev)
        async def sleep(delay):
            if delay == upload.UPLOAD_SETTLE_SECONDS:
                events.append("settled")
        with patch("curtainlib.device.asyncio.sleep", sleep):
            await CurtainGroup(*devices).upload_timeline([[[0] * 40 for _ in range(20)]])
        self.assertEqual(events[:3], ["stored A", "stored B", "settled"])
        self.assertCountEqual(events[3:], ["play A", "play B"])

    async def test_notification_failure_disconnects_client(self):
        class FailedNotify(SimClient):
            async def start_notify(self, uuid, callback):
                raise OSError("notifications unavailable")
        client = FailedNotify(VirtualCurtain())
        dev = CurtainDevice(client=client, do_handshake=False)
        with self.assertRaisesRegex(OSError, "notifications unavailable"):
            await dev.connect()
        self.assertFalse(client.is_connected)
        self.assertFalse(dev.connected)


class Socket:
    def __init__(self):
        self.messages = []
    async def send_str(self, data):
        self.messages.append(json.loads(data))


class ServerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.hub = Hub(False)
        self.ws = Socket()
        self.sim = VirtualCurtain()
        self.dev = CurtainDevice(client=SimClient(self.sim), pace=0)
        self.dev.connected = True
        self.hub.devices["left"] = self.dev
        self.raw = pixels.pack_frame([[0] * 40 for _ in range(20)])
        self.frame = {"t": "upload_frame", "i": 0, "b64": base64.b64encode(self.raw).decode()}

    async def begin(self, n=1):
        await handle(self.hub, self.ws, {"t": "upload_begin", "n": n})

    async def test_ready_duplicate_and_success(self):
        await self.dev._client.start_notify(protocol.NOTIFY_UUID, self.dev._on_notify)
        await self.begin()
        self.assertEqual(self.ws.messages[-1]["t"], "upload_ready")
        await handle(self.hub, self.ws, self.frame)
        await handle(self.hub, self.ws, self.frame)
        await handle(self.hub, self.ws, {"t": "upload_end"})
        self.assertEqual(len(self.sim.frames), 1)
        self.assertTrue(self.sim.status.playing)
        self.assertEqual(self.ws.messages[-1]["ok"], True)
        self.assertEqual([m for m in self.ws.messages if m["t"] == "frame_ok"],
                         [{"t": "frame_ok", "i": 0}] * 2)

    async def test_invalid_transfer_cannot_resume(self):
        invalid = [{"t": "upload_frame", "i": 1, "b64": self.frame["b64"]},
                   {"t": "upload_frame", "i": 0, "b64": "@@@"},
                   {"t": "upload_frame", "i": 0, "b64": "AA=="},
                   {"t": "upload_end"}]
        for req in invalid:
            with self.subTest(req=req):
                await self.begin()
                await handle(self.hub, self.ws, req)
                self.assertTrue(any(m["t"] == "upload_done" and m["ok"] is False for m in self.ws.messages))
                self.assertIsNone(self.hub.pending)
                await handle(self.hub, self.ws, {"t": "upload_end"})
                self.assertFalse(self.sim.status.playing)
                self.assertFalse(any(m["t"] == "upload_done" and m["ok"] for m in self.ws.messages))

    async def test_conflicting_duplicate_aborts(self):
        await self.begin()
        await handle(self.hub, self.ws, self.frame)
        raw = pixels.pack_frame([[0x01ff] * 40 for _ in range(20)])
        await handle(self.hub, self.ws, dict(self.frame, b64=base64.b64encode(raw).decode()))
        self.assertIsNone(self.hub.pending)
        self.assertEqual(self.ws.messages[-1]["ok"], False)

    async def test_invalid_begin_and_no_devices(self):
        for n in (0, -1, 129):
            await self.begin(n)
            self.assertIsNone(self.hub.pending)
            self.assertNotEqual(self.ws.messages[-1]["t"], "upload_ready")
        self.hub.devices["left"] = None
        await self.begin()
        self.assertIsNone(self.hub.pending)
        self.assertNotEqual(self.ws.messages[-1]["t"], "upload_ready")

    async def test_concurrent_upload_cannot_replace_consumed_timeline(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def blocked(*args, **kwargs):
            entered.set()
            await release.wait()
            raise OSError("link lost")
        self.dev.upload_animation = blocked
        await self.begin()
        await handle(self.hub, self.ws, self.frame)
        task = asyncio.create_task(handle(self.hub, self.ws, {"t": "upload_end"}))
        await entered.wait()
        pending = self.hub.pending
        other = Socket()
        await handle(self.hub, other, {"t": "upload_begin", "n": 1})
        await handle(self.hub, other, self.frame)
        self.assertIs(self.hub.pending, pending)
        release.set()
        await task
        self.assertFalse(self.sim.status.playing)
        self.assertEqual(self.ws.messages[-1]["ok"], False)
        self.assertIn("link lost", self.ws.messages[-1]["error"])

    async def test_mutators_blocked_while_receiving_and_uploading(self):
        await self.begin()
        pending = self.hub.pending
        self.assertIs(pending["group"].left, self.dev)
        for uploading in (False, True):
            pending["uploading"] = uploading
            for ws in (self.ws, Socket()):
                for t in ("connect", "disconnect", "power", "play", "effect", "solid",
                          "scan", "anim_begin", "anim_frame", "anim_start", "anim_stop", "upload_begin"):
                    with self.subTest(uploading=uploading, t=t):
                        await handle(self.hub, ws, {"t": t, "slot": "left", "sim": True, "n": 1})
                        self.assertEqual(ws.messages[-1]["t"], "error")
                        self.assertIs(self.hub.devices["left"], self.dev)
                        self.assertIs(self.hub.pending, pending)
                for t, response in (("ping", "pong"), ("status", "status_result")):
                    await handle(self.hub, ws, {"t": t})
                    self.assertEqual(ws.messages[-1]["t"], response)
        self.assertEqual(self.sim.commands, [])

    async def test_websocket_rejects_primitives_and_keeps_serving(self):
        from types import SimpleNamespace
        from editor.server import ws_handler
        from aiohttp import WSMsgType
        class Response(Socket):
            async def prepare(self, request):
                pass
            def __aiter__(self):
                async def messages():
                    for data in ("true", "null", "[]", "1", '"text"', '{"t":"ping"}'):
                        yield SimpleNamespace(type=WSMsgType.TEXT, data=data)
                return messages()
        response = Response()
        with patch("editor.server.web.WebSocketResponse", return_value=response):
            await ws_handler(SimpleNamespace(app={"hub": self.hub}))
        self.assertEqual([m["t"] for m in response.messages if m["t"] != "log"],
                         ["error", "error", "error", "error", "error", "pong"])

    async def test_failed_connect_releases_slot_and_device(self):
        held = []
        class FailedDevice(CurtainDevice):
            def __init__(self, **kwargs):
                super().__init__(client=SimClient(VirtualCurtain()), **kwargs)
                held.append(self)
            async def connect(self):
                raise OSError("connect failed")
        with patch("editor.server.CurtainDevice", FailedDevice):
            await handle(self.hub, self.ws, {"t": "connect", "slot": "right", "address": "test"})
        self.assertIsNone(self.hub.devices["right"])
        self.assertFalse(held[0]._client.is_connected)
        result = self.ws.messages[-1]
        self.assertEqual((result["t"], result["ok"], result["address"]), ("connect_result", False, "test"))

    async def test_disconnected_bridge_does_not_fall_back_to_local_upload(self):
        self.hub.bridge_url = "ws://bridge/ws"
        await self.begin()
        self.assertIsNone(self.hub.pending)
        self.assertEqual(self.ws.messages[-1]["t"], "error")


if __name__ == "__main__":
    unittest.main(verbosity=2)
