"""Transport envelope + command payloads for IOTBT / MagicHome2 BLE curtains.

Wire framing (verified against the Surplife APK's LowerTransportLayerEncoder,
codeberg ge0rg/surplife-curtain captures, and NathStudio btsnoop decodes):

Single-packet command (payload <= mtu-9):

    01  SEQ  80 00  LL LL  NN NN  0A  <payload: N bytes>
    |   |    |     |    |    |    +-- 0x0A = app->device command marker (cmd id)
    |   |    |     |    |    +------- N+1, u16 (counts marker + payload)
    |   |    |     |    +------------- payload length, u16 big endian
    |   |    |     +------------------ fragment control: 0x8000 = last/only
    |   |    +------------------------ sequence, u8, +1 per command (all
    |   |                               fragments of one command share it)
    +--------------------------------- 0x01 = unfragmented (V1; V0 captures
                                       from codeberg used 0x00/0x40)

Fragmented command:

    first:       41  SEQ  00 00  LL LL  n+1  0A  <chunk n>     n <= mtu-9
    fragment k:  41  SEQ  CC CC  n           <chunk n>          n <= mtu-6
                 CC CC = k, with bit 0x8000 set on the last fragment

Device->app notifications use the same envelope with 0x15/0x16 in the marker
position; only complete, length-validated notification bodies are exposed.

Command payloads (marker 0x0A prepended by the framer, not shown here):

    power on/off          71 23 0F <sum> / 71 24 0F <sum>   (MagicHome legacy)
    solid colour          E2 0B <hue8> <bri8>   (hue = deg*255/360, bri 0..255)
    paint masked LEDs     E2 0C 90 <hue8> <bri8> <mask:50B>  (live stream primitive)
    built-in effect       E0 02 00 <id 1..17> <speed 0..100> <bright 0..100>
    play uploaded anim    E2 09 01 <speed 0..100> <bright 0..100> 00
    clock sync            10 14 YY MM DD hh mm ss dow 00 0F <sum>
    status query          EA 81 8A 8B 59
    enter draw mode       E0 0E 01
    draw colour layer     E2 06 <hue> <sat%> <val%> <bitmap ceil(W*H/8)>
                          bitmap bit = col*H + row, MSB-first; hue ~= deg/2
    frame upload          E2 07 frame count / E2 08 index + raw TSV16 frame,
                          then E2 09 play (captured product 0x00AC flow)
"""
from __future__ import annotations

import struct
import time
from dataclasses import dataclass

SERVICE_UUID = "0000ffff-0000-1000-8000-00805f9b34fb"
WRITE_UUID = "0000ff01-0000-1000-8000-00805f9b34fb"
NOTIFY_UUID = "0000ff02-0000-1000-8000-00805f9b34fb"
CCCD_UUID = "00002902-0000-1000-8000-00805f9b34fb"
OTA_SERVICE_UUID = "0000fe00-0000-1000-8000-00805f9b34fb"

NAME_PREFIX = "IOTBT"

# macOS CoreBluetooth negotiates MTU itself (typically 185) and bleak cannot
# set it; Linux/Windows can go to 512 (the device accepts 512 per NathStudio).
DEFAULT_MTU = 185
MAX_MTU = 512

CMD_MARKER = 0x0A


def checksum(data: bytes) -> int:
    """MagicHome legacy sum-checksum (low byte of the sum)."""
    return sum(data) & 0xFF


class Framer:
    """Turns command payloads into BLE writes, MTU-aware, with seq tracking."""

    def __init__(self, mtu: int = DEFAULT_MTU, start_seq: int = 1):
        self.mtu = max(64, min(mtu, MAX_MTU))
        self.seq = start_seq & 0xFF

    def next_seq(self) -> int:
        self.seq = (self.seq % 255) + 1
        return self.seq

    def fragments(self, payload: bytes, seq: int | None = None) -> list[bytes]:
        """All BLE writes for one command payload (V1 framing, marker added)."""
        if seq is None:
            seq = self.next_seq()
        total = len(payload)
        # V1 transport framing (verified against Surplife Android logcat):
        #   unfrag:  01 SEQ 80 00  TOT_BE16  (TOT+1)_BE16  0A <payload>
        #   frag 0:  41 SEQ 00 00  TOT_BE16  (CHK+1)_BE16  0A <chunk>
        #   frag k:  41 SEQ CTL_16           CHK_BE16         <chunk>
        first_max = min(max(self.mtu - 9, 55), 499)
        cont_max = min(max(self.mtu - 6, 58), 500)
        if total <= first_max:
            return [self._single(seq, payload)]
        out = []
        chunk = payload[:first_max]
        out.append(bytes([0x41, seq, 0x00, 0x00])
                   + struct.pack(">HH", total, len(chunk) + 1)
                   + bytes([CMD_MARKER]) + chunk)
        pos = len(chunk)
        k = 1
        while pos < total:
            chunk = payload[pos:pos + cont_max]
            pos += len(chunk)
            last = pos >= total
            ctl = k | (0x8000 if last else 0)
            out.append(bytes([0x41, seq]) + struct.pack(">HH", ctl, len(chunk)) + chunk)
            k += 1
        return out

    def _single(self, seq: int, payload: bytes) -> bytes:
        total = len(payload)
        return bytes([0x01, seq, 0x80, 0x00]) \
            + struct.pack(">HH", total, total + 1) \
            + bytes([CMD_MARKER]) + payload

    def frame(self, payload: bytes) -> list[bytes]:
        """Convenience: next_seq + fragments."""
        return self.fragments(payload)


# --------------------------------------------------------------------------
# payload builders (no 0x0A marker; Framer adds it)
# --------------------------------------------------------------------------

def cmd_power(on: bool, legacy_sum: bool = True) -> bytes:
    body = bytes([0x71, 0x23 if on else 0x24])
    if legacy_sum:
        body += bytes([0x0F])
        return body + bytes([checksum(body)])
    return body


def cmd_solid(pixel16: int) -> bytes:
    # e2 0b: hue byte = degrees * 255/360 (marcelrv gist, source-code derived),
    # brightness 0x00..0xFF. pixel16 word keeps the 7-bit hue / 5-bit val wheel.
    hue = (pixel16 >> 9) & 0x7F
    val = pixel16 & 0x1F
    hue_byte = round(hue * 3 * 255 / 360) & 0xFF
    bri = round(val * 255 / 31)
    return bytes([0xE2, 0x0B, hue_byte, bri])


def cmd_effect(effect_id: int, speed: int = 80, brightness: int = 80) -> bytes:
    return bytes([0xE0, 0x02, 0x00, effect_id & 0xFF,
                  clamp(speed), clamp(brightness)])


def cmd_play(speed: int = 75, brightness: int = 100) -> bytes:
    """Start looping the uploaded animation at the given speed/brightness."""
    return bytes([0xE2, 0x09, 0x01, clamp(speed), clamp(brightness), 0x00])


def cmd_paint(hue: int, brightness: int, mask: bytes) -> bytes:
    """e2 0c: paint one color onto masked pixels (1=apply, 0=leave).

    hue/brightness 0x00 erase. mask = 1 bit per LED, MSB-first.
    """
    return bytes([0xE2, 0x0C, 0x90, hue & 0xFF, brightness & 0xFF]) + mask


def time_payload(lt: time.struct_time) -> bytes:
    """Clock sync body for a struct_time: 10 14 YY MM DD hh mm ss dow 00 0F sum."""
    body = bytes([0x10, 0x14,
                  lt.tm_year % 100, lt.tm_mon, lt.tm_mday,
                  lt.tm_hour, lt.tm_min, lt.tm_sec,
                  (lt.tm_wday + 1) % 7,  # tm_wday: Mon=0 .. Sun=6 -> Sun=0
                  0x00, 0x0F])
    return body + bytes([checksum(body)])


def cmd_time(t: float | None = None) -> bytes:
    return time_payload(time.localtime(t if t is not None else time.time()))


HANDSHAKE_PAYLOAD = bytes.fromhex("10141a09180f2a1b04000fc6")  # NathStudio fixed variant
QUERY_PAYLOAD = bytes.fromhex("ea818a8b59")


def cmd_enter_draw_mode() -> bytes:
    return bytes([0xE0, 0x0E, 0x01])


def cmd_draw_layer(hue_deg: float, sat_pct: int, val_pct: int, bitmap: bytes) -> bytes:
    """Paint all set bits of `bitmap` with one colour (live draw mode).

    hue is ~degrees/2 (red=0x00, green=0x3C, blue=0x78); sat/val are 0..100.
    bitmap bit index = col*H + row, MSB-first within each byte.
    """
    hue = int(round(hue_deg / 2)) & 0xFF
    return bytes([0xE2, 0x06, hue, clamp(sat_pct), clamp(val_pct)]) + bitmap


def bitmap_for_mask(w: int, h: int, mask) -> bytes:
    """mask: iterable of (col, row) or flat list of indices col*h+row."""
    out = bytearray((w * h + 7) // 8)
    for item in mask:
        idx = item if isinstance(item, int) else item[1] * w + item[0]
        out[idx >> 3] |= 0x80 >> (idx & 7)
    return bytes(out)


def clamp(v: int, lo: int = 0, hi: int = 100) -> int:
    return max(lo, min(hi, int(v)))


# --------------------------------------------------------------------------
# notification parsing
# --------------------------------------------------------------------------

@dataclass
class Notification:
    raw: bytes
    ctrl: int = 0
    seq: int = 0
    frag_ctrl: int = 0
    total_len: int = 0
    marker: int = 0
    payload: bytes = b""

    @property
    def kind(self) -> str:
        return {0x15: "response", 0x16: "status"}.get(self.marker, f"0x{self.marker:02x}")


def parse_notification(data: bytes) -> Notification:
    """Decode a complete V0/V1 notification or a bare EA/E2 response.

    Invalid/truncated envelopes retain their raw bytes but expose no payload.
    Fragmented bodies need reassembly before they can be interpreted as acks.
    """
    n = Notification(raw=bytes(data))
    if not data:
        return n
    if data[0] in (0xEA, 0xE2):
        body = bytes(data)
    else:
        ctrl = data[0]
        if ctrl not in (0x00, 0x01, 0x04, 0x05):
            return n
        offset = 9 if ctrl & 1 else 8
        if len(data) < offset:
            return n
        n.ctrl, n.seq = ctrl, data[1]
        n.frag_ctrl, n.total_len = struct.unpack(">HH", data[2:6])
        chunk_len = int.from_bytes(data[6:offset - 1], "big")
        n.marker = data[offset - 1]
        if (n.frag_ctrl != 0x8000 or chunk_len != n.total_len + 1
                or len(data) != offset + n.total_len):
            return n
        body = bytes(data[offset:])
    if body and body[0] in (0xEA, 0xE2) and len(body) < 2:
        return n
    if body and body[0] == 0xE2 and body[1] == 7:
        if len(body) != 3:
            return n
    n.payload = body
    return n