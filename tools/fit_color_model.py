#!/usr/bin/env python3
"""Fit the vendor app's RGB -> TSV16-word conversion from the swatch frames.

reference.json: per-frame 20x20 [r,g,b] grids (my known video content).
frames_recon.json: recovered E2 08 words, app idx 1..20 -> my frames 0..19
  (1-based app index; verified via the snowfall content match).

For each swatch: known RGB (mine) vs recovered word -> derive the mapping.
Also validates geometry: swatches must land as 5x4 blocks at the expected
grid positions (col-major, index = col*20 + row).
"""
import json, math
from collections import Counter

CAP = "/Users/brobert/Documents/code/personal/aziz/capture_video"
ref = json.load(open(f"{CAP}/reference.json"))["frames"]
sw = json.load(open(f"{CAP}/swatches.json"))
recon = json.load(open("/tmp/cap/frames_recon.json"))
words = recon["frames"]

print("recovered app indices:", sorted(int(k) for k in words))

def words_of_frame(app_idx):
    return words.get(str(app_idx)) or words.get(str(int(app_idx) + 1))

# Geometry + color mapping from the two swatch charts (app idx 1,2 = my f0,f1)
for app_idx, sw_name in ((1, "frame0"), (2, "frame1")):
    w = words.get(str(app_idx))
    if w is None:
        print(f"app idx {app_idx} MISSING"); continue
    ws = list(w)
    # expected: 5 cols x 4 rows, swatch (r,c) occupies cols 4c..4c+3, rows 5r..5r+4
    # (swatch width 4 x height 5 in a 20x20)
    print(f"\n=== app idx {app_idx} vs {sw_name} ===")
    seen = Counter()
    for r in range(4):
        for c in range(5):
            # sample the center pixel of the swatch block
            x, y = c * 4 + 2, r * 5 + 2
            i = x * 20 + y  # column-major hypothesis
            word = ws[i]
            rgb = sw[sw_name][f"{r},{c}"]
            seen[word] += 1
            # decode word under TSV16
            hue = ((word >> 9) & 0x7F) * 3
            sat = (word >> 5) & 0xF
            val = word & 0x1F
            print(f"  sw[{r},{c}] rgb{str(tuple(rgb)):<18} idx={i:3d} word=0x{word:04x} "
                  f"-> hue{hue:3d} sat{sat:2d} val{val:2d}")
    distinct = len(seen)
    print(f"  distinct words sampled: {distinct} (expect 20 if geometry+1:1)")

# Word histogram for a scene frame vs my reference (sanity: which words dominate)
def hsv(rgb):
    r, g, b = (v / 255 for v in rgb)
    mx, mn = max(r, g, b), min(r, g, b)
    d = mx - mn
    if d == 0:
        h = 0
    elif mx == r:
        h = 60 * (((g - b) / d) % 6)
    elif mx == g:
        h = 60 * ((b - r) / d + 2)
    else:
        h = 60 * ((r - g) / d + 4)
    s = 0 if mx == 0 else d / mx
    return h, s, mx

# full-frame mapping for frame 3 (app idx 4, snowfall on navy)
w = words.get("4")
if w:
    ws = list(w)
    grid = ref[3]
    print("\n=== app idx 4 (my frame 3, snowfall on NAVY(0,64,128) + white dots) ===")
    pairs = Counter()
    for i in range(400):
        x, y = i // 20, i % 20
        word = ws[i]
        rgb = tuple(grid[y][x])
        pairs[(rgb, word)] += 1
    for (rgb, word), n in pairs.most_common(8):
        h, s, v = hsv(rgb)
        thue = ((word >> 9) & 0x7F) * 3
        tsat = (word >> 5) & 0xF
        tval = word & 0x1F
        print(f"  rgb{str(rgb):<18} h{s:2.0%}v{v:2.0%} -> word 0x{word:04x} "
              f"(hue {thue:3d} sat {tsat:2d} val {tval:2d})  x{n}")
