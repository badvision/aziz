#!/usr/bin/env python3
"""Send an image or animation to IOTBT LED curtain(s) from the command line.

Examples:
  # scan first
  .venv/bin/python tools/scan.py

  # built-in beating heart on one curtain
  .venv/bin/python tools/send.py --address AA:BB:CC:DD:EE:FF --pattern heart

  # scrolling text across a 40x20 pair (two curtains)
  .venv/bin/python tools/send.py --address AA:... --address2 BB:... \
      --pattern "text:MERRY CHRISTMAS" --speed 60

  # your own picture / gif (resized to 20x20 or 40x20)
  .venv/bin/python tools/send.py --address AA:... --file photo.png
  .venv/bin/python tools/send.py --address AA:... --file fun.gif --frames 60

  # rainbow wave, 16 frames
  .venv/bin/python tools/send.py --address AA:... --pattern rainbow

  # dry run: encode + report sizes, no device
  .venv/bin/python tools/send.py --pattern heart --dry-run
"""
import argparse
import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from curtainlib import pixels, patterns, protocol, upload
from curtainlib.device import CurtainDevice, CurtainGroup, DEFAULT_PACE


# ---------------------------------------------------------------- input ----

def load_file_frames(path: str, w: int, h: int, max_frames: int | None):
    """PNG/JPG -> 1 frame; GIF/WebP -> animation frames. Resized to w x h."""
    from PIL import Image
    im = Image.open(path)
    frames = []
    try:
        while True:
            frame = im.convert("RGB").resize((w, h), Image.LANCZOS)
            frames.append(grid_from_rgb(frame))
            im.seek(im.tell() + 1)
    except EOFError:
        pass
    if max_frames:
        frames = frames[:max_frames]
    return frames


def grid_from_rgb(rgb_image) -> list[list[int]]:
    w, h = rgb_image.size
    px = rgb_image.load()
    return [[pixels.rgb_to_pixel(*px[x, y]) for x in range(w)] for y in range(h)]


def pattern_frames(spec: str, w: int, h: int) -> list:
    """Parse a --pattern spec into frames."""
    if spec == "heart":
        return patterns.heart_frames(8, w, h)
    if spec == "rainbow":
        return patterns.rainbow_frames(16, w, h)
    if spec == "rainbow-radial":
        return patterns.rainbow_frames(16, w, h, radial=True)
    if spec == "sparkle":
        return patterns.sparkle_frames(12, w, h)
    if spec.startswith("text:"):
        text = spec[5:]
        n = max(20, text_width_px(text) + w)
        return [patterns.text_frame(text, w, h, offset=i) for i in range(n)]
    raise SystemExit(f"unknown pattern: {spec!r} "
                     "(heart|rainbow|rainbow-radial|sparkle|text:...)")


def text_width_px(text: str) -> int:
    return patterns.text_width(text)


# ----------------------------------------------------------------- main ----

async def run(args) -> int:
    two = bool(args.address2)
    w = 40 if two else 20

    if args.file:
        frames = load_file_frames(args.file, w, 20, args.frames)
        print(f"loaded {len(frames)} frame(s) from {args.file} ({w}x20)")
    elif args.pattern:
        frames = pattern_frames(args.pattern, w, 20)
        print(f"pattern {args.pattern!r}: {len(frames)} frame(s) ({w}x20)")
    else:
        frames = patterns.heart_frames(8, w, 20)
        print(f"no --file/--pattern given, using heart: {len(frames)} frame(s)")

    if len(frames) > upload.MAX_FRAMES:
        print(f"trimming {len(frames)} -> {upload.MAX_FRAMES} frames (application buffer limit)")
        frames = frames[:upload.MAX_FRAMES]

    anim_preview = upload.Animation(frames)
    st = upload.stats(anim_preview)
    print(f"stats: {st}")

    if args.dry_run:
        print("dry run — not sending")
        return 0

    devs = []
    for addr, side in ((args.address, "left"), (args.address2, "right")):
        if not addr:
            continue
        dev = CurtainDevice(address=addr, mtu=args.mtu, pace=args.pace)
        print(f"connecting {side} {addr} ...")
        await dev.connect()
        print(f"  connected (notifications: {len(dev.notifications)})")
        devs.append((side, dev))

    if not devs:
        raise SystemExit("no --address given (and no --dry-run)")

    try:
        if len(devs) == 2:
            grp = CurtainGroup(left=devs[0][1], right=devs[1][1])
            print(f"uploading {len(frames)} frames to both curtains ...")

            def prog(side, i, n, p):
                if i % 10 == 0 or i == n:
                    print(f"  [{side}] {i}/{n}")

            await grp.upload_timeline(frames, args.speed, args.brightness, progress=prog)
        else:
            dev = devs[0][1]
            if two:
                # single device but 40-wide source: send the chosen half
                frames = [[row[:20] if args.half == "left" else row[20:]
                           for row in f] for f in frames]
            anim = upload.Animation(frames)
            print(f"uploading {len(anim.frames)} frames ...")
            await dev.upload_animation(anim, args.speed, args.brightness,
                                       progress=lambda i, n, p: None)
        print("upload done — playing")
        if args.power_off_first:
            for _, d in devs:
                await d.power(False)
        for _, d in devs:
            await d.play(args.speed, args.brightness)
        print(f"playing at speed={args.speed} brightness={args.brightness}")
        if args.keepalive:
            print("keeping connection alive (ctrl-c to stop); device loops on its own")
            while True:
                await asyncio.sleep(5)
                for _, d in devs:
                    await d.keepalive()
    finally:
        for _, d in devs:
            await d.disconnect()
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--address", help="BLE address of left/only curtain (AA:BB:CC:DD:EE:FF)")
    ap.add_argument("--address2", help="BLE address of right curtain (40x20 mode)")
    ap.add_argument("--file", help="PNG/JPG/GIF/WebP to send (resized to grid)")
    ap.add_argument("--pattern", help="heart|rainbow|rainbow-radial|sparkle|text:HELLO")
    ap.add_argument("--frames", type=int, help="max frames to take from a file")
    ap.add_argument("--speed", type=int, default=75, help="playback speed 0-100 (default 75)")
    ap.add_argument("--brightness", type=int, default=100, help="brightness 0-100")
    ap.add_argument("--mtu", type=int, default=protocol.DEFAULT_MTU,
                    help=f"BLE MTU for fragmentation (default {protocol.DEFAULT_MTU}; "
                         "macOS negotiates ~185 automatically)")
    ap.add_argument("--pace", type=float, default=DEFAULT_PACE,
                    help="seconds between BLE writes (default 0.007)")
    ap.add_argument("--half", choices=("left", "right"), default="left",
                    help="which half to send when one device gets a 40-wide source")
    ap.add_argument("--power-off-first", action="store_true",
                    help="send power-off before uploading (some firmware needs it)")
    ap.add_argument("--keepalive", action="store_true",
                    help="stay connected after upload (device loops the animation on its own)")
    ap.add_argument("--dry-run", action="store_true", help="encode only, don't send")
    args = ap.parse_args()
    sys.exit(asyncio.run(run(args)))


if __name__ == "__main__":
    main()