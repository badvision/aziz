#!/usr/bin/env python3
"""End-to-end dry run against the virtual curtains — no hardware needed.

Exercises the full pipeline exactly as the editor/CLI would:
  scan-less connect (SimClient) -> handshake -> 40x20 timeline upload
  -> split across two virtual devices -> synchronized play -> verify the
  frames the "device" stored == the frames we started with. Also exercises
  live draw-mode streaming and prints an ASCII preview.

Run:  .venv/bin/python tools/simtest.py
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from curtainlib import pixels, protocol, upload
from curtainlib.device import CurtainDevice, CurtainGroup
from curtainlib.sim import SimClient, VirtualCurtain

PASS = FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok   {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name} {detail}")


def heart_frames(w=40, h=20, n=6):
    """A beat-ing heart animation across the 40x20 master grid."""
    heart = [
        "....................", "....................", "....................", "....................",
        "....XXXX....XXXX....", "...XXXXXX..XXXXXX...", "..XXXXXXXXXXXXXXXX..", "..XXXXXXXXXXXXXXXX..",
        "..XXXXXXXXXXXXXXXX..", "...XXXXXXXXXXXXXX...", "....XXXXXXXXXXXX....", ".....XXXXXXXXXX.....",
        "......XXXXXXXX......", ".......XXXXXX.......", "........XXXX........", ".........XX.........",
        "....................", "....................", "....................", "....................",
    ]
    frames = []
    for i in range(n):
        scale = 0.6 + 0.4 * ((i % 3) / 2)
        cx, cy = w / 2, h / 2
        grid = []
        for y in range(h):
            row = []
            for x in range(w):
                # map into the 20x20 heart template with scaling
                sx = int((x - cx) / scale + 10)
                sy = int((y - cy) / scale + 10)
                on = 0 <= sx < 20 and 0 <= sy < 20 and heart[sy][sx] == "X"
                if on:
                    hue = (i * 30 + x * 4) % 360
                    import colorsys
                    r, g, b = colorsys.hsv_to_rgb(hue / 360, 1.0, 1.0)
                    row.append(pixels.rgb_to_pixel(round(r * 255), round(g * 255), round(b * 255)))
                else:
                    row.append(0)
            grid.append(row)
        frames.append(grid)
    return frames


async def main():
    print("[sim] building two virtual curtains + driver")
    sim_l = VirtualCurtain("IOTBT111", "11:22:33:44:55:66")
    sim_r = VirtualCurtain("IOTBT222", "AA:BB:CC:DD:EE:FF")
    dev_l = CurtainDevice(address=sim_l.address, client=SimClient(sim_l), pace=0)
    dev_r = CurtainDevice(address=sim_r.address, client=SimClient(sim_r), pace=0)
    grp = CurtainGroup(left=dev_l, right=dev_r)

    await dev_l.connect()
    await dev_r.connect()
    check("handshake sent (time sync)", any(c[0] == 0x10 for c in sim_l.commands))
    check("status query sent", any(c[:5] == bytes.fromhex("ea818a8b59") for c in sim_l.commands))
    check("notifications received", len(dev_l.notifications) >= 1,
          f"{len(dev_l.notifications)}")

    print("[sim] uploading 40x20 heart animation")
    frames = heart_frames()
    progress_log = []
    await grp.upload_timeline(frames, speed=75, brightness=100,
                              progress=lambda side, i, n, p: progress_log.append((side, i, n)))
    check("progress reported for both sides",
          {s for s, _, _ in progress_log} == {"left", "right"})

    for side, sim in (("left", sim_l), ("right", sim_r)):
        up = sim.upload
        check(f"{side}: upload complete", up.get("done") is True)
        check(f"{side}: frame count == {len(frames)}", len(sim.frames) == len(frames),
              f"got {len(sim.frames)}")
        check(f"{side}: declared frame count", up.get("count") == len(frames))
        # Verify raw stored frames equal the expected TSV16 half.
        expected = [pixels.pack_frame([row[:20] for row in f]) if side == "left"
                    else pixels.pack_frame([row[20:] for row in f]) for f in frames]
        check(f"{side}: frames byte-exact", sim.frames == expected)

    check("play command reached both", sim_l.status.playing and sim_r.status.playing)
    check("play speed/brightness", (sim_l.status.speed, sim_l.status.brightness) == (75, 100))

    print("[sim] power + solid + effect commands")
    await grp.power(True)
    check("powered on", sim_l.status.powered and sim_r.status.powered)
    await dev_l.solid_color(0x01FF)
    check("solid red applied", sim_l.current_frame()[0][0] == 0x01FF)
    await dev_l.effect(5, 80, 80)
    check("effect set", sim_l.status.effect == 5)

    print("[sim] live draw-mode streaming (e0 0e / e2 06)")
    await dev_l.enter_draw_mode()
    check("draw mode entered", sim_l.status.draw_mode)
    # paint a plus sign in two colour layers
    grid = [[0] * 20 for _ in range(20)]
    red_idx, blue_idx = [], []
    for y in range(20):
        for x in range(20):
            if x == 10 or y == 10:
                (red_idx if (x + y) % 2 == 0 else blue_idx).append((x, y))
    await dev_l.live_frame(grid, [
        (0, 100, 100, red_idx),      # red
        (240, 100, 100, blue_idx),   # blue
    ])
    canvas = sim_l.draw_canvas
    check("draw layer painted", canvas is not None and
          sum(1 for row in canvas for p in row if p) == len(red_idx) + len(blue_idx))
    print("  live canvas:")
    for line in sim_l.render_ascii(on="*", off=".").splitlines()[8:13]:
        print("   ", line)

    print("[sim] ASCII preview of uploaded animation (frame 0, left curtain)")
    print(sim_l.render_ascii(0))

    print("[sim] frame stats")
    st = upload.stats(upload.Animation([[r[:20] for r in fr] for fr in frames]))
    print("   ", st)
    check("raw frame byte count", st["raw_bytes"] == len(frames) * 800)

    print(f"\n{PASS} passed, {FAIL} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))