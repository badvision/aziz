"""Virtual curtain device — implements the device side of the protocol so the
whole pipeline (framer -> upload -> playback) can be exercised without
hardware, and so the editor can run in simulator mode.

SimClient mimics the slice of the bleak BleakClient API that CurtainDevice
uses, so the same driver code runs against real devices and the sim.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass

from . import protocol, upload
from .pixels import unpack_frame


@dataclass
class SimStatus:
    powered: bool = False
    effect: int | None = None
    playing: bool = False
    speed: int = 0
    brightness: int = 0
    draw_mode: bool = False
    mode: str = "idle"  # idle | solid | effect | anim | draw
    firmware: str = "sim-00AC"


def _paint_px(hue8: int, bri8: int) -> int:
    """Inverse of protocol.cmd_solid/cmd_paint: hue/bri bytes -> TSV16 word.

    The wire carries hue (deg*255/360, 7-bit wheel) and brightness only — no
    saturation — so sim reconstructs a full-saturation wheel word.
    """
    hue7 = round(hue8 * 120 / 255) % 120
    val = round(bri8 * 31 / 255)
    return (hue7 << 9) | (15 << 5) | val


class VirtualCurtain:
    def __init__(self, name: str = "IOTBT999", address: str = "AA:BB:CC:DD:EE:FF"):
        self.name = name
        self.address = address
        self.status = SimStatus()
        self.writes: list[bytes] = []          # every BLE write received
        self.commands: list[bytes] = []        # reassembled command payloads
        self.frames: list[bytes] = []          # raw TSV16 frames (800B)
        self.upload: dict = {}                 # current E207 frame count
        self.draw_canvas: list[list[int]] | None = None
        self.paint_canvas: list[list[int]] | None = None
        self.solid_px = 0
        self.notifications: list[bytes] = []   # queued device->app notifications
        self.on_notify = None                  # callback set by SimClient
        self._frag: bytearray | None = None
        self._frag_total = 0

    # ------------------------------------------------------------- transport
    def write(self, data: bytes) -> None:
        """Receive one BLE write to 0xFF01 (device-side envelope parsing)."""
        self.writes.append(bytes(data))
        if len(data) < 8:
            return
        ctrl, seq = data[0], data[1]
        frag_ctrl = struct.unpack(">H", data[2:4])[0]
        v1 = (ctrl & 0x01) != 0
        first_hdr = 9 if v1 else 8
        cont_hdr = 6 if v1 else 5
        if (ctrl & 0x40) == 0:  # single packet (0x00 V0 or 0x01 V1)
            self._command(data[first_hdr:])
        elif frag_ctrl == 0x0000:  # first fragment (0x40 V0 or 0x41 V1)
            self._frag = bytearray(data[first_hdr:])
            self._frag_total = struct.unpack(">H", data[4:6])[0]
        else:  # continuation
            if self._frag is None:
                return
            self._frag += data[cont_hdr:]
            if frag_ctrl & 0x8000:
                cmd = bytes(self._frag)
                self._frag = None
                self._command(cmd)

    # ----------------------------------------------------------- interpreter
    def _command(self, payload: bytes) -> None:
        if not payload:
            return
        self.commands.append(payload)
        m0 = payload[0]
        if m0 == 0x71 and len(payload) >= 2:  # power
            self.status.powered = payload[1] == 0x23
        elif m0 == 0xE2 and len(payload) >= 4 and payload[1] == 0x0B:  # solid
            self._set_solid(_paint_px(payload[2], payload[3]))
        elif m0 == 0xE2 and len(payload) >= 55 and payload[1] == 0x0C:  # paint
            self._paint(payload[3], payload[4], payload[5:55])
        elif m0 == 0xE0 and len(payload) >= 6 and payload[1] == 0x02:  # effect
            self.status.effect = payload[3]
            self.status.speed = payload[4]
            self.status.brightness = payload[5]
            self.status.playing = False
            self.status.mode = "effect"
        elif m0 == 0xE2 and len(payload) >= 5 and payload[1] == 0x09:  # play
            self.status.playing = True
            self.status.speed = payload[3]
            self.status.brightness = payload[4]
            self.status.mode = "anim"
        elif m0 == 0x10 and len(payload) >= 12:  # clock sync
            pass
        elif m0 == 0xEA and len(payload) >= 5 and payload[1] == 0x81:  # query
            self._notify_status()
        elif m0 == 0xE2 and len(payload) == 3 and payload[1] == 0x07:
            self._start_upload(payload)
        elif m0 == 0xE2 and len(payload) == 803 and payload[1] == 0x08:
            self._store_frame(payload)
        elif m0 == 0xE0 and len(payload) >= 3 and payload[1] == 0x0E:  # draw mode
            self.status.draw_mode = payload[2] == 0x01
            self.status.mode = "draw" if self.status.draw_mode else self.status.mode
            if self.status.draw_mode and self.draw_canvas is None:
                self.draw_canvas = [[0] * 20 for _ in range(20)]
        elif m0 == 0xE2 and len(payload) >= 6 and payload[1] == 0x06:  # draw layer
            self._draw_layer(payload)

    def _set_solid(self, px: int) -> None:
        self.solid_px = px
        self.status.mode = "solid"
        self.status.playing = False
        self.status.draw_mode = False
        if self.draw_canvas is not None:
            self.draw_canvas = [[px] * 20 for _ in range(20)]

    def _start_upload(self, payload: bytes) -> None:
        count = payload[2]
        if not 1 <= count <= upload.MAX_FRAMES:
            return
        self.upload = {"count": count, "done": False}
        self.frames = []
        self.status.playing = False
        self._notify_upload(7, count)

    def _store_frame(self, payload: bytes) -> None:
        idx = payload[2]
        if not 1 <= idx <= self.upload.get("count", 0):
            raise OSError("frame index outside active upload")
        raw = payload[3:]
        if idx == len(self.frames) + 1:
            self.frames.append(raw)
        elif idx > len(self.frames) or self.frames[idx - 1] != raw:
            raise OSError("out-of-order or conflicting upload frame")
        self.upload["done"] = len(self.frames) == self.upload["count"]

    def _draw_layer(self, payload: bytes) -> None:
        hue, sat, val = payload[2], payload[3], payload[4]
        bmp = payload[5:]
        if self.draw_canvas is None:
            self.draw_canvas = [[0] * 20 for _ in range(20)]
        # map device colour space (hue~deg/2, sat/val %) back to TSV16
        from . import pixels
        import colorsys
        r, g, b = colorsys.hsv_to_rgb((hue * 2 % 360) / 360, sat / 100, val / 100)
        px = pixels.rgb_to_pixel(round(r * 255), round(g * 255), round(b * 255))
        for idx in range(400):
            if bmp[idx >> 3] & (0x80 >> (idx & 7)):
                x, y = idx // 20, idx % 20
                self.draw_canvas[y][x] = px

    def _paint(self, hue8: int, bri8: int, mask: bytes) -> None:
        """e2 0c: live paint primitive — 1 bit per LED, MSB-first, column-major."""
        px = _paint_px(hue8, bri8)
        if self.paint_canvas is None:
            self.paint_canvas = [[0] * 20 for _ in range(20)]
        for idx in range(400):
            if mask[idx >> 3] & (0x80 >> (idx & 7)):
                x, y = idx // 20, idx % 20
                self.paint_canvas[y][x] = px
        self.status.mode = "paint"
        self.status.playing = False

    def _notify_upload(self, step: int, value: int) -> None:
        body = bytes([0xE2, step, value])
        n = bytes([0x05, 0x0F, 0x80, 0x00]) + struct.pack(">HH", len(body), len(body) + 1) \
            + bytes([0x15]) + body
        self.notifications.append(n)
        if self.on_notify:
            self.on_notify(None, n)

    def _notify_status(self) -> None:
        # Synthetic AC status, not an exact firmware/capture claim.
        body = bytes([0xEA, 0x81, 0x01, 0x00, 0xAC, 0x03, 0x23, 0x72,
                      0x05, 0x50, 0xF0] + [0] * 14)
        n = bytes([0x04, 0x0F, 0x80, 0x00]) + struct.pack(">H", len(body)) \
            + bytes([len(body) + 1, 0x15]) + body
        self.notifications.append(n)
        if self.on_notify:
            self.on_notify(None, n)

    # -------------------------------------------------------------- render
    def current_frame(self) -> list[list[int]] | None:
        if self.status.mode == "draw" and self.draw_canvas is not None:
            return self.draw_canvas
        if self.paint_canvas is not None:
            return self.paint_canvas
        if self.status.mode == "solid":
            return [[self.solid_px] * 20 for _ in range(20)]
        if self.frames:
            return unpack_frame(self.frames[-1], 20, 20)
        return None

    def render_ascii(self, idx: int | None = None, on: str = "#", off: str = ".") -> str:
        grid = None
        if idx is not None and idx < len(self.frames):
            grid = unpack_frame(self.frames[idx], 20, 20)
        else:
            grid = self.current_frame()
        if grid is None:
            return "(no frame)"
        lines = []
        for y in range(20):
            lines.append("".join(on if grid[y][x] else off for x in range(20)))
        return "\n".join(lines)


class SimClient:
    """Drop-in stand-in for bleak.BleakClient backed by a VirtualCurtain."""

    def __init__(self, sim: VirtualCurtain):
        self.sim = sim
        self.is_connected = False
        self._cb = None
        sim.on_notify = self._emit

    def _emit(self, _sender, data: bytes):
        if self._cb:
            self._cb(_sender, bytearray(data))

    async def connect(self):
        self.is_connected = True

    async def start_notify(self, uuid, callback):
        self._cb = callback

    async def write_gatt_char(self, uuid, data, response=False, write_char=None):
        self.sim.write(bytes(data))
        while self.sim.notifications:
            self._emit(None, self.sim.notifications.pop(0))

    async def disconnect(self):
        self.is_connected = False