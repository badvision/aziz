#!/usr/bin/env python3
"""Choose the embedded vendor-scene bundle: christmas + fireworks + scenes.

Reads the user-organized category folders under gallery_gifs/
animation_standard_20_20/{Christmas,Fireworks,Scenes}, dedups those groups
against each other and against the embedded 83 numeric scenes (the same
vendor pattern appears in several APK sets: standard 20x20, the seasonal
cx pack, the 16x16 catalog and the flutter_component_library frame bundle),
and writes the selection to editor/scenes.json for tools/scene_pack.py.

Dedup is content-based, not id-based: frames are hashed after quantizing to
4 bits/channel and groups are duplicates when their frame-set Jaccard
overlap is >= 0.6 (catches the frame bundle vs gif-preview pairs, whose
frame counts differ because the bundle was deduped of re-compression
noise). Keep priority: embedded numeric > S (native catalog) > C/P.
"""
import glob
import hashlib
import json
import os

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CATS = ("Christmas", "Fireworks", "Scenes")
MASTER = os.path.join(ROOT, "gallery_gifs", "scenes_master.json")
EMBED = os.path.join(ROOT, "editor", "scenes.json")
JACCARD = 0.6


def gid_of(path):
    base = os.path.basename(path)
    if base.startswith("animationcx_"):
        return "C" + base.split("_")[1].zfill(3)
    return "S" + base.split("_")[1].zfill(3)


def load_frames(b64list):
    import base64
    out = []
    for b in b64list:
        raw = np.frombuffer(base64.b64decode(b), dtype=np.uint8)
        v = (raw[0::2].astype(np.uint16) << 8) | raw[1::2]
        rgb = np.stack([(v >> 11) << 3, ((v >> 5) & 63) << 2, (v & 31) << 3],
                       axis=-1).astype(np.uint8)
        out.append(rgb.reshape(20, 20, 3))
    return np.stack(out) if out else None


def frame_hashes(f3):
    # 4 bits/channel quantized frame hashes
    return {hashlib.md5((f >> 4).tobytes()).digest() for f in f3}


def main():
    master = json.load(open(MASTER))

    whitelist = []
    for cat in CATS:
        for p in sorted(glob.glob(os.path.join(ROOT, "gallery_gifs",
                                               "animation_standard_20_20",
                                               cat, "*.gif"))):
            whitelist.append(gid_of(p))
    counts = []
    for c in CATS:
        n = len(glob.glob(os.path.join(ROOT, "gallery_gifs",
                                       "animation_standard_20_20", c, "*.gif")))
        counts.append(f"{c}={n}")
    print(f"whitelist: {len(whitelist)} groups ({'+'.join(counts)})")

    # the embedded 83 are master's numeric gids (scenes.json is write-only
    # output here, so re-runs stay idempotent)
    universe = sorted((g for g in master if g.isdigit()), key=int) \
        + [g for g in whitelist if g in master]
    frames = {g: load_frames(master[g]) for g in universe}
    hashes = {g: frame_hashes(f) for g, f in frames.items()}

    dropped = {}
    for i, a in enumerate(universe):
        for b in universe[i + 1:]:
            ha, hb = hashes[a], hashes[b]
            j = len(ha & hb) / len(ha | hb)
            if j < JACCARD:
                continue
            # keep the higher-priority gid; the other becomes a dup
            def rank(g):
                if g.isdigit():
                    return (0, 0, int(g))
                return (1, {"S": 0, "C": 1}.get(g[0], 2), g)
            keep, dup = sorted((a, b), key=rank)
            dropped[dup] = (keep, round(j, 2))

    selected = {g: master[g] for g in universe if g not in dropped}
    print(f"duplicates dropped: {len(dropped)}")
    for dup, (keep, j) in sorted(dropped.items()):
        print(f"  {dup} == {keep} (jaccard {j})")
    nf = sum(len(v) for v in selected.values())
    n_emb = sum(1 for g in selected if g.isdigit())
    print(f"selected: {len(selected)} groups, {nf} frames "
          f"({n_emb} embedded + {len(selected) - n_emb} new)")

    order = sorted(selected, key=lambda g: (0, int(g)) if g.isdigit() else (1, g))
    json.dump({g: selected[g] for g in order}, open(EMBED, "w"))


if __name__ == "__main__":
    main()