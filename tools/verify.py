#!/usr/bin/env python3
"""Protocol self-tests — no hardware needed.

Verifies curtainlib against every independent ground-truth source we have:
  * NathStudio pixel table (red/white/violet/black) and reference asserts
  * codeberg ge0rg/surplife-curtain wire dumps (framing, time sync, uploads)
  * bitmap.md captured frame payloads (LZ4 decompression to expected pixels)
  * cross-implementation LZ4 interop (our compressor -> their decompressor)
  * full upload pipeline round-trip through the packet layer

Run:  .venv/bin/python tools/verify.py
"""
import os
import random
import struct
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from curtainlib import lz4block, pixels, protocol, upload

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok   {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name} {detail}")


def eq(name, got, want):
    check(name, got == want, f"\n       got  {got!r}\n       want {want!r}")


# ---------------------------------------------------------------- pixels
def test_pixels():
    print("[pixels] TSV16 encoding vs NathStudio table")
    eq("red", pixels.rgb_to_pixel(255, 0, 0), 0x01FF)
    eq("white", pixels.rgb_to_pixel(255, 255, 255), 0x001F)
    eq("violet (158,54,224)", pixels.rgb_to_pixel(158, 54, 224), 0xB97B)
    eq("black/off", pixels.rgb_to_pixel(0, 0, 0), 0x0000)
    eq("black gamma", pixels.rgb_to_pixel(0, 0, 0, gamma=2.2), 0x0000)
    eq("black decode", pixels.pixel_to_rgb(0x0000), (0, 0, 0))
    eq("RGB black frame stays off", pixels.pack_frame(pixels.rgb_grid(20, 20, lambda x, y: (0, 0, 0))),
       bytes(800))
    # codeberg dump labels
    eq("green 0x51ff", pixels.rgb_to_pixel(0, 255, 0), 0x51FF)
    eq("blue 0xa1ff", pixels.rgb_to_pixel(0, 0, 255), 0xA1FF)
    # round trip through decode
    for rgb in [(0, 0, 0), (255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 255), (12, 200, 90)]:
        px = pixels.rgb_to_pixel(*rgb)
        back = pixels.pixel_to_rgb(px)
        err = max(abs(a - b) for a, b in zip(rgb, back))
        check(f"roundtrip {rgb} (err<24)", err < 24, f"err={err}")
    # column-major packing: pixel (x=1,y=0) sits at byte offset 2*H
    grid = pixels.blank(3, 4)
    grid[0][1] = 0xBEEF
    data = pixels.pack_frame(grid)
    eq("col-major offset", struct.unpack(">H", data[2 * 4:2 * 4 + 2])[0], 0xBEEF)
    eq("pack length", len(data), 3 * 4 * 2)
    # pack/unpack round trip (rows[y][x] preserved, non-square)
    import random as _rnd
    _rnd.seed(7)
    for (w, h) in [(20, 20), (3, 4), (40, 20), (7, 13)]:
        g = [[_rnd.getrandbits(16) for _ in range(w)] for _ in range(h)]
        eq(f"pack/unpack roundtrip {w}x{h}", pixels.unpack_frame(pixels.pack_frame(g), w, h), g)


# ---------------------------------------------------------------- LZ4
def test_lz4():
    print("[lz4] decompression of captured bitmap.md payloads")
    samples = {
        "white 20x20": ("2F001F0200FFFFFF09501F001F001F",
                        lambda d: d == bytes([0x00, 0x1F]) * 400),
        "green 20x20": ("2F51FF0200FFFFFF0950FF51FF51FF",
                        lambda d: d == bytes([0x51, 0xFF]) * 400),
        "red 20x20": ("2F01FF0200FFFFFF0950FF01FF01FF",
                      lambda d: d == bytes([0x01, 0xFF]) * 400),
        "blue 20x20": ("2FA1FF0200FFFFFF0950FFA1FFA1FF",
                       lambda d: d == bytes([0xA1, 0xFF]) * 400),
        "1col red->green": ("2F01FF0200131F510200FFFFE150FF51FF51FF",
                            lambda d: d == bytes([0x01, 0xFF]) * 20 + bytes([0x51, 0xFF]) * 380),
        "1col black->green": ("1F000100142F51FF0200FFFFE050FF51FF51FF",
                              lambda d: len(d) == 800 and d[:40] == bytes(40)
                              and d[40:] == bytes([0x51, 0xFF]) * 380),
        "flag 2-color": ("110001002801FF020029001F02000122000202000826000F2800FFFFD0500000000000",
                         lambda d: len(d) == 800),
        "flag 3-color": ("110001002FA1FF0200070121000302000F2600070F2800C32F001F020008031401"
                         "0102000F2800B42F01FF02000701E8000302000F2600070F2800B8500000000000",
                         lambda d: len(d) == 800),
    }
    for name, (hexdata, pred) in samples.items():
        try:
            out = lz4block.decompress(bytes.fromhex(hexdata))
            check(f"decompress {name}", pred(out), f"len={len(out)}")
        except Exception as e:
            check(f"decompress {name}", False, str(e))

    print("[lz4] cross-interop: our compressor -> NathStudio decompressor")
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..",
                                    "prior-protocole-ble-rideaux-led", "reference"))
    try:
        from protocole_rideau import lz4_decompresser as nath_decompress
        have_nath = True
    except Exception:
        have_nath = False
    random.seed(42)
    cases = {
        "solid 800B": bytes([0x00, 0x1F]) * 400,
        "columns": bytes([0x01, 0xFF]) * 20 + bytes([0x51, 0xFF]) * 380,
        "random": bytes(random.getrandbits(8) for _ in range(4096)),
        "text-ish": (b"The quick brown fox jumps over the lazy dog. " * 40),
        "gradient": bytes((i * 7) & 0xFF for i in range(1600)),
        "empty": b"",
        "tiny": b"\x01\x02",
    }
    for name, raw in cases.items():
        comp = lz4block.compress(raw)
        rt = lz4block.decompress(comp)
        check(f"roundtrip {name}", rt == raw, f"{len(raw)}B -> {len(comp)}B")
        if have_nath:
            try:
                check(f"nath-decodes ours {name}", nath_decompress(comp) == raw)
            except Exception as e:
                check(f"nath-decodes ours {name}", False, str(e))

    print("[lz4] compression actually compresses solid frames")
    comp = lz4block.compress(bytes([0x51, 0xFF]) * 400)
    check("solid green < 64B", len(comp) < 64, f"{len(comp)}B")
    # the captured white frame was 15 bytes; we should be in the same ballpark
    check("solid white <= 24B (capture was 15B)", len(lz4block.compress(bytes([0x00, 0x1F]) * 400)) <= 24)


# ---------------------------------------------------------------- framing
def test_framing():
    print("[framing] single-packet V1 shape (codeberg dumps were V0 0x00)")
    f = protocol.Framer(mtu=255, start_seq=3)
    # dump #0004: seq 4, red-ish solid e20b57ff
    out = f.fragments(bytes.fromhex("e20b57ff"), seq=4)
    eq("red solid frame", out[0].hex(), "01048000000400050ae20b57ff")
    # dump #0002: seq 2, query
    out = f.fragments(bytes.fromhex("ea818a8b59"), seq=2)
    eq("query frame", out[0].hex(), "01028000000500060aea818a8b59")
    # dump #0001 shape: time sync 12-byte payload
    body = bytes.fromhex("1014190b040d1e1702000f")
    out = f.fragments(body + bytes([protocol.checksum(body)]), seq=1)
    eq("time sync frame", out[0].hex(), "01018000000c000d0a1014190b040d1e1702000f9f")

    print("[framing] time sync matches captured bytes exactly")
    # codeberg capture: 2025-11-04 13:30:23 Tuesday -> 10 14 19 0b 04 0d 1e 17 02 00 0f 9f
    lt = time.struct_time((2025, 11, 4, 13, 30, 23, 1, 308, 1))  # tm_wday=1 (Tue)
    eq("time payload 2025-11-04", protocol.time_payload(lt).hex(),
       "1014190b040d1e1702000f9f")
    # NathStudio fixed handshake: 2026-09-24 15:42:27 Thursday -> ...04 00 0f c6
    lt = time.struct_time((2026, 9, 24, 15, 42, 27, 3, 267, 3))  # tm_wday=3 (Thu)
    eq("time payload 2026-09-24", protocol.time_payload(lt).hex(),
       "10141a09180f2a1b04000fc6")

    print("[framing] V1 fragmentation reassembles (NathStudio ref is V0, not comparable)")
    for size in (247, 248, 500, 502, 1000, 2000):
        payload = bytes((i * 31 + 7) & 0xFF for i in range(size))
        frags = protocol.Framer(mtu=255, start_seq=0).fragments(payload, seq=0x4F)
        assert frags[0][0] == 0x41 and len(frags) > 1
        data = frags[0][9:]  # 0x41 seq 00 00 total(2) len(2) 0A
        for c in frags[1:]:
            data += c[6:]  # 0x41 seq ctl(2) len(2)
        eq(f"fragmentation {size}B reassembles", data, payload)

    print("[framing] small-MTU fragmentation reassembles")
    for mtu in (23, 64, 185, 255):
        payload = bytes(random.getrandbits(8) for _ in range(1234))
        fr = protocol.Framer(mtu=mtu, start_seq=9)
        frags = fr.fragments(payload)
        # reassemble: first frag has 9-byte header (with 0A marker), cont 6-byte
        assert frags[0][0] == 0x41
        data = frags[0][9:]
        for c in frags[1:]:
            assert c[0] == 0x41
            data += c[6:]
        check(f"mtu={mtu} reassemble", data == payload and len(frags) > 1)
        assert frags[-1][2] & 0x80  # last-fragment bit set on final frag_ctrl


# ---------------------------------------------------------------- upload
def test_upload():
    print("[upload] captured AC E207/E208 raw TSV16 flow")
    # build a 3-frame animation: solid white, solid red, columns
    f1 = pixels.solid(20, 20, 0x001F)
    f2 = pixels.solid(20, 20, 0x01FF)
    f3 = [[0x51FF if x >= 10 else 0x0000 for x in range(20)] for _ in range(20)]
    anim = upload.Animation([f1, f2, f3])
    payloads = upload.build_payloads(anim, speed=75, brightness=100)
    raws = anim.raw_frames()
    eq("payload count", len(payloads), 5)
    eq("begin frame count", payloads[0], bytes.fromhex("e20703"))
    for i, (p, raw) in enumerate(zip(payloads[1:4], raws), start=1):
        eq(f"raw frame {i} prefix", p[:3], bytes([0xE2, 0x08, i]))
        eq(f"raw frame {i} body", p[3:], raw)
        eq(f"raw frame {i} length", len(p), 803)
    eq("play cmd", payloads[4].hex(), "e209014b6400")
    eq("without premature play", upload.build_payloads(anim, with_play=False), payloads[:-1])
    # Original vendor capture: begin N20, first frame index1 at MTU512.
    eq("captured begin write", protocol.Framer(mtu=512).fragments(bytes.fromhex("e20714"), seq=3)[0].hex(),
       "01038000000300040ae20714")
    first = protocol.Framer(mtu=512).fragments(payloads[1], seq=4)
    eq("captured first fragment prefix", first[0][:12].hex(), "41040000032301f40ae20801")
    eq("captured continuation prefix", first[1][:6].hex(), "410480010130")

    print("[upload] full packet-level round trip (framer + reassembly)")
    fr = protocol.Framer(mtu=185, start_seq=1)
    writes = []
    for p in payloads:
        writes.extend(fr.fragments(p))
    # reassemble commands from writes (V1 framing)
    cmds, cur = [], None
    for w in writes:
        ctrl, seq = w[0], w[1]
        frag = struct.unpack(">H", w[2:4])[0]
        if ctrl == 0x01:  # single packet
            cmds.append(w[9:])
        elif frag == 0:  # first fragment of a fragmented message
            cur = bytearray(w[9:])
        else:  # continuation
            cur += w[6:]
            if frag & 0x8000:  # last fragment
                cmds.append(bytes(cur))
                cur = None
    eq("reassembled command count", len(cmds), len(payloads))
    eq("reassembled == payloads", cmds, payloads)
    for i, c in enumerate(cmds[1:4]):
        eq(f"frame{i + 1} raw round trip", c[3:], pixels.pack_frame([f1, f2, f3][i]))

    print("[upload] 40x20 split")
    master = [pixels.hstack([pixels.blank(20, 20), pixels.solid(20, 20, 0x01FF)])
              for _ in range(2)]
    left, right = upload.split_40x20(master)
    eq("split sizes", (len(left.frames[0][0]), len(left.frames)), (20, 2))
    eq("left half off", left.frames[0][0][0], 0x0000)
    eq("right half color", right.frames[0][0][0], 0x01FF)

    print("[upload] limits")
    try:
        upload.build_payloads(upload.Animation([pixels.solid(20, 20, 0)] * 256))
        check("256 frames rejected", False)
    except ValueError:
        check("256 frames rejected", True)
    try:
        upload.build_payloads(upload.Animation([]))
        check("empty rejected", False)
    except ValueError:
        check("empty rejected", True)


def main():
    t0 = time.time()
    test_pixels()
    test_lz4()
    test_framing()
    test_upload()
    print(f"\n{PASS} passed, {FAIL} failed  ({time.time()-t0:.1f}s)")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())