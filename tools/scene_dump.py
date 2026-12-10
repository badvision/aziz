#!/usr/bin/env python3
"""Dump the vendor app's bundled pattern previews into editor-ready frames.

The Surplife APK ships each gallery pattern as a 20x20 pixel-art animation
(`flutter_component_library/assets/images/animation[_2]/animation_NN_FFFFF.png`),
one frame per LED of a single 400-LED curtain. This extracts every group into
a JSON the editor can play back through the normal anim_* streaming path.

Output frames are row-major RGB565 big-endian, 800 bytes (400 px) per frame,
base64 — the editor converts row-major to the controller's column-major wire
order on send.

usage: .venv/bin/python tools/scene_dump.py [--max-frames 60] [--out PATH]
"""
import argparse
import base64
import json
import os
import struct

from PIL import Image

ASSET = ("apk/extracted/assets/flutter_assets/packages/"
         "flutter_component_library/assets/images")


def rgb565(r, g, b):
    return ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)


# APK gallery previews bundle the animation twice; the second repetition is
# recompressed and its "off" pixels stop being pure black. Count dark-but-
# nonzero pixels per frame: clean art sits at a stable baseline, the corrupted
# repetition jumps. Baseline comes from the first half so the corrupted tail
# cannot poison it.
TRIM = {5: 24}  # visual verdict: group 5 frame 24 is a transition frame


def _darknonz(im):
    n = 0
    for r, g, b in im.getdata():
        rr, gg, bb = r >> 3, g >> 2, b >> 3
        if (rr or gg or bb) and max(rr, gg, bb) <= 2:
            n += 1
    return n


def _mean(im):
    s = 0
    for r, g, b in im.getdata():
        s += r + g + b
    return s / (400 * 3)


def _bright_cut(raw, cut):
    """Cut at a persistent bright run only when it is rep-1 re-compressed
    with an inverted background (group 9's white-field tail). Legitimately
    bright phases (group 32's zoom-to-fill) show new content and fail the
    inverted-self-similarity test, so they survive."""
    means = [r[3] for r in raw]
    hb = len(raw) // 2
    bmean = sorted(means[:hb])[hb // 2]
    epsb = max(60, 4 * bmean + 20)
    start = None
    for i in range(len(raw) - 2):
        if all(means[i + k] > epsb for k in range(3)):
            start = i
            break
    if start is None or start < 6:
        return cut
    first = _unpack(base64.b64decode(raw[start][1]))
    for L in range(6, start + 1):
        if start - L < 0:
            break
        ref = _unpack(base64.b64decode(raw[start - L][1]))
        bad = 0
        for p, q in zip(first, ref):
            if (abs(255 - p[0] - q[0]) + abs(255 - p[1] - q[1]) +
                    abs(255 - p[2] - q[2])) > 48:
                bad += 1
        if bad < 40:
            return start if cut is None else min(cut, start)
    return cut


def _unpack(buf):
    """800-byte BE RGB565 frame -> list of (r, g, b) 0..255."""
    out = []
    for o in range(0, len(buf), 2):
        v = (buf[o] << 8) | buf[o + 1]
        out.append(((v >> 11) * 255 // 31, ((v >> 5) & 63) * 255 // 63,
                    (v & 31) * 255 // 31))
    return out


def _pack(rgb):
    r, g, b = (max(0, min(255, int(round(c)))) for c in rgb)
    return struct.pack(">H", rgb565(r, g, b))


def smooth_motion(frames, passes=3):
    """Iterate _smooth_once until step sizes converge (ratio ~3.6 -> ~1.35)."""
    for _ in range(passes):
        frames = _smooth_once(frames)
    return frames


def _smooth_once(frames):
    """Resample onto equally-spaced visual steps.

    Source art holds still then jumps; played at a uniform fps that reads as
    jerking. Walk the cycle by cumulative per-step pixel change and emit m
    frames at equal motion increments, lerping between source frames - every
    output step then moves the same amount, and the loop seam is continuous
    because the last step lands on the first frame's phase.
    """
    px = [_unpack(base64.b64decode(f)) for f in frames]
    n = len(px)
    d = [sum(1 for p, q in zip(px[i], px[(i + 1) % n]) if p != q)
         for i in range(n)]
    total = sum(d)
    med = sorted(d)[n // 2]
    m = min(max(2, round(total / med)), n)
    cum = [0] * (n + 1)
    for i in range(n):
        cum[i + 1] = cum[i] + d[i]
    out = []
    for j in range(m):
        t = j * total / m
        i = 0
        while cum[i + 1] <= t:
            i += 1
        f = (t - cum[i]) / (d[i] or 1)
        a, b = px[i], px[(i + 1) % n]
        buf = bytearray()
        for pa, pb in zip(a, b):
            buf += _pack((pa[0] + (pb[0] - pa[0]) * f,
                          pa[1] + (pb[1] - pa[1]) * f,
                          pa[2] + (pb[2] - pa[2]) * f))
        out.append(base64.b64encode(bytes(buf)).decode())
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-frames", type=int, default=60)
    ap.add_argument("--out", default="editor/scenes.json")
    ap.add_argument("--groups", default="")
    ap.add_argument("--smooth", default="69,70",
                    help="group ids to motion-resample (empty = none)")
    a = ap.parse_args()
    smooth_set = {int(x) for x in a.smooth.split(",") if x.strip()}

    scenes = {}
    for sub in ("animation", "animation2"):
        d = os.path.join(ASSET, sub)
        if not os.path.isdir(d):
            continue
        groups = {}
        for f in sorted(os.listdir(d)):
            if not f.endswith(".png"):
                continue
            gid, fi = f.split("_")[1], int(f.split("_")[2][:5])
            groups.setdefault(gid, []).append((fi, f))
        for gid in sorted(groups):
            if a.groups and int(gid) not in [int(x) for x in a.groups.split(",")]:
                continue
            raw = []
            for fi, f in sorted(groups[gid])[:a.max_frames]:
                im = Image.open(os.path.join(d, f)).convert("RGB")
                if im.size != (20, 20):
                    continue
                buf = bytearray()
                for r in range(20):
                    for c in range(20):
                        p = im.getpixel((c, r))
                        buf += struct.pack(">H", rgb565(*p))
                raw.append((fi, base64.b64encode(bytes(buf)).decode(),
                            _darknonz(im), _mean(im)))
            half = raw[:len(raw) // 2]
            base = sorted(r[2] for r in half)[len(half) // 2]
            eps = max(20, 3 * base + 8)
            cut = None
            for i in range(len(raw) - 2):
                if all(raw[i + k][2] > eps for k in range(3)):
                    cut = i
                    break
            cut = _bright_cut(raw, cut)
            if int(gid) in TRIM:
                cut = TRIM[int(gid)] if cut is None else min(cut, TRIM[int(gid)])
            if cut is not None:
                print(f"  group {gid}: trimming frames {cut}+ "
                      f"({len(raw)} -> {cut}, baseline {base})", flush=True)
                raw = raw[:cut]
            frames = []
            for _, b64, _, _ in raw:
                if frames and frames[-1] == b64:
                    continue  # vendor hold frames: identical pixels, dead weight
                frames.append(b64)
            if len(frames) > 1 and frames[0] == frames[-1]:
                frames.pop()  # wrap duplicate: the loop would hold a tick
            n0 = len(frames)
            if int(gid) in smooth_set:
                frames = smooth_motion(frames)
            if frames:
                scenes[str(int(gid))] = frames
            extra = f" smoothed from {n0}" if int(gid) in smooth_set else ""
            print(f"group {gid}: {len(frames)} frames{extra}", flush=True)

    os.makedirs(os.path.dirname(a.out), exist_ok=True)
    with open(a.out, "w") as fh:
        json.dump(scenes, fh, separators=(",", ":"))
    print("wrote", a.out, os.path.getsize(a.out), "bytes,", len(scenes), "groups")


if __name__ == "__main__":
    main()