#!/usr/bin/env python3
"""Extract the vendor app's stock-gallery GIF previews into editor scenes.

The APK bundles per-curtain-size animated previews under
magichome2_control_page/assets/images/animation_*: the same pattern id is
rendered at every supported curtain size (16x16 is the full 335-pattern
catalog; animation_standard_20_20 / animation_40_20 are the native-size
renders for our hardware; animationcx is a 30-pattern seasonal pack;
ids 260-335 exist only in the 16x16 set).

Merges with the existing 83 full-resolution frame-bundle scenes (ids 1-84,
kept in editor/scenes.json as the embedded set) under prefixed gids in
gallery_gifs/scenes_master.json:
  S###  animation_standard_20_20, native 20x20
  W###  animation_40_20 left half  (A-side of the 40x20 wide set)
  X###  animation_40_20 right half (B-side)
  C###  animationcx
  P###  16x16-only ids 260-335, nearest-upscaled to 20x20

Also copies the raw GIFs to gallery_gifs/ and renders one contact sheet
per set (middle frame, labelled) for review. The bridge's embedded scene
bundle is NOT regenerated: 4 MB flash cannot hold ~940 groups; add chosen
groups to the embedded bundle with tools/scene_pack.py + a flash when you
want them on-device.
"""
import base64
import glob
import json
import os
import re
import shutil

from PIL import Image, ImageDraw, ImageFont

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "apk/extracted/assets/flutter_assets/packages/"
                         "magichome2_control_page/assets/images")
OUT_DIR = os.path.join(ROOT, "gallery_gifs")

COLS = 10
TILE, GAP, LABEL = 96, 6, 16


def rgb565(r, g, b):
    return ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)


def frames_to_b64(im_iter):
    """Yield base64 800-byte row-major RGB565 BE frames of one 20x20 image."""
    out = []
    for im in im_iter:
        buf = bytearray(800)
        px = im.load()
        o = 0
        for y in range(20):
            for x in range(20):
                r, g, b = px[x, y][:3]
                w = rgb565(r, g, b)
                buf[o] = w >> 8
                buf[o + 1] = w & 0xFF
                o += 2
        out.append(base64.b64encode(bytes(buf)).decode())
    return out


def gif_frames_20x20(path, crop=None):
    """All GIF frames as 20x20 RGB images; GIF transparency = black/off."""
    im = Image.open(path)
    n = getattr(im, "n_frames", 1)
    size = im.size
    for i in range(n):
        im.seek(i)
        fr = im.convert("RGBA")
        bg = Image.new("RGBA", size, (0, 0, 0, 255))
        bg.alpha_composite(fr)
        rgb = bg.convert("RGB")
        if crop:
            rgb = rgb.crop(crop)
        if rgb.size != (20, 20):
            rgb = rgb.resize((20, 20), Image.NEAREST)
        yield rgb


def sheet(images, gids, path):
    rows = (len(gids) + COLS - 1) // COLS
    sh = Image.new("RGB", (COLS * (TILE + GAP),
                           rows * (TILE + GAP + LABEL)), (16, 16, 16))
    d = ImageDraw.Draw(sh)
    try:
        font = ImageFont.load_default(size=12)
    except TypeError:
        font = ImageFont.load_default()
    for i, im in enumerate(images):
        cx, cy = (i % COLS) * (TILE + GAP), (i // COLS) * (TILE + GAP + LABEL)
        sh.paste(im.resize((TILE, TILE), Image.NEAREST), (cx, cy))
        d.text((cx + 2, cy + TILE + 1), gids[i], fill=(255, 255, 120), font=font)
    sh.save(path, optimize=True)


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    scenes_path = os.path.join(ROOT, "editor", "scenes.json")
    scenes = json.load(open(scenes_path))
    before = len(scenes)

    sets = {
        "S": ("animation_standard_20_20", "animation*_%s_*.gif"),
        "W": ("animation_40_20", "animation40x20_%s_*.gif"),
        "X": ("animation_40_20", "animation40x20_%s_*.gif"),
        "C": ("animationcx", "animationcx_%s_*.gif"),
        "P": ("animation_16_16", "animation16x16_%s_*.gif"),
    }
    for prefix, (dirname, name_pat) in sets.items():
        outd = os.path.join(OUT_DIR, dirname)
        os.makedirs(outd, exist_ok=True)
        files = sorted(glob.glob(os.path.join(SRC, dirname, "*.gif")))
        # P set: only ids absent from the native-size sets
        if prefix == "P":
            have = set()
            for d2 in ("animation_standard_20_20", "animation_40_20"):
                for f in glob.glob(os.path.join(SRC, d2, "*.gif")):
                    m = re.search(r"_(\d+)_\d{5}\.gif$", f)
                    if m:
                        have.add(int(m.group(1)))
            keep = []
            for f in files:
                m = re.search(r"_(\d+)_\d{5}\.gif$", f)
                if m and int(m.group(1)) not in have:
                    keep.append(f)
            files = keep
        imgs, gids = [], []
        for f in files:
            m = re.search(r"_(\d+)_\d{5}\.gif$", f)
            gid = f"{prefix}{int(m.group(1)):03d}"
            shutil.copy(f, os.path.join(outd, os.path.basename(f)))
            crop = None
            if prefix == "W":
                crop = (0, 0, 20, 20)
            elif prefix == "X":
                crop = (20, 0, 40, 20)
            frs = list(gif_frames_20x20(f, crop))
            if not frs:
                continue
            scenes[gid] = frames_to_b64(iter(frs))
            imgs.append(frs[len(frs) // 2])
            gids.append(gid)
        sheet(imgs, gids, os.path.join(OUT_DIR, f"sheet_{prefix}.png"))
        print(f"{dirname}: {len(files)} gifs -> {len(gids)} groups "
              f"({sum(len(v) for v in scenes.values()) - before} frames total)")
        before = sum(len(v) for v in scenes.values())

    # editor/scenes.json stays the EMBEDDED set (numeric gids only: it feeds
    # scene_pack.py -> scenes.bin/scenes_data.h, and 4 MB flash cannot hold
    # ~940 groups); the full catalog lives in gallery_gifs/scenes_master.json
    master = os.path.join(OUT_DIR, "scenes_master.json")
    json.dump(scenes, open(master, "w"))
    json.dump({k: v for k, v in scenes.items() if k.isdigit()},
              open(scenes_path, "w"))
    print(f"master: {before} frames in {len(scenes)} groups "
          f"({len(scenes) - 83} new) -> {master}")


if __name__ == "__main__":
    main()