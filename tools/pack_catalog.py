import base64, json, os, re, sys
from PIL import Image
ROOT = "gallery_gifs/animation_standard_20_20"
DENY = {"C008", "C010", "C015", "C019", "C020", "C023"}  # user-audited deletes
scenes = json.load(open("editor/scenes.json"))
PHASES, SUB = 3, 10
DUP = 12

def px20(rgb):  # rgb bytes (1200) -> 565 bytes not needed here; keep rgb
    return rgb

def rgb24(f565):
    out = bytearray()
    for o in range(0, len(f565), 2):
        v = (f565[o] << 8) | f565[o + 1]
        out += bytes(((v >> 11) * 255 // 31, ((v >> 5) & 63) * 255 // 63, (v & 31) * 255 // 31))
    return bytes(out)

def sig(frames):
    n = len(frames); out = []
    for i in range(PHASES):
        f = frames[min(n - 1, i * n // PHASES)]
        # 10x10 blocks of 2x2 px -> 300 dims
        for by in range(10):
            for bx in range(10):
                r = g = b = 0
                for y in (by * 2, by * 2 + 1):
                    for x in (bx * 2, bx * 2 + 1):
                        o = (y * 20 + x) * 3
                        r += f[o]; g += f[o + 1]; b += f[o + 2]
                out += [r / 4, g / 4, b / 4]
    return out

def sub(frames):
    n = len(frames)
    return [frames[min(n - 1, i * n // SUB)] for i in range(min(SUB, n))]

def bestdiff(A, B):
    return min(sum(abs(p[i] - q[i]) for i in range(len(p))) / (3 * 400)
               for p in A for q in B)

acc = {}
def add(gid, frames):
    acc[gid] = {"sig": sig(frames), "frames": frames}

for g, b64s in scenes.items():
    fr = []
    for b in b64s:
        raw = base64.b64decode(b)
        rgb = bytearray()
        for i in range(0, len(raw), 2):
            v = (raw[i] << 8) | raw[i + 1]
            rgb += bytes(((v >> 11) * 255 // 31, ((v >> 5) & 63) * 255 // 63, (v & 31) * 255 // 31))
        fr.append(bytes(rgb))
    add(g, fr)

groups = []
for d in sorted(os.listdir(ROOT)):
    dp = os.path.join(ROOT, d)
    if not os.path.isdir(dp): continue
    by = {}
    for f in sorted(os.listdir(dp)):
        m = re.match(r"animation(cx)?_(\d+)_", f)
        if m: by.setdefault((bool(m.group(1)), int(m.group(2))), []).append(f)
    for (cx, num), files in sorted(by.items()):
        groups.append((d, cx, num, files[0]))
print("catalog groups:", len(groups), flush=True)

added, dupes, bad = {}, [], []
for d, cx, num, fn in groups:
    path = os.path.join(ROOT, d, fn)
    im = Image.open(path)
    if im.size != (20, 20):
        bad.append((d, num, im.size)); continue
    fr = []
    try:
        while True:
            rgba = im.convert("RGBA")
            bg = Image.new("RGBA", (20, 20), (0, 0, 0, 255))
            bg.alpha_composite(rgba)
            rgb = bg.convert("RGB").tobytes()
            v16 = bytearray()
            for i in range(0, 1200, 3):
                v = (rgb[i] >> 3) << 11 | (rgb[i + 1] >> 2) << 5 | (rgb[i + 2] >> 3)
                v16 += bytes((v >> 8, v & 255))
            fr.append(bytes(v16))
            assert len(fr[-1]) == 800
            im.seek(im.tell() + 1)
    except EOFError:
        pass
    if not fr: bad.append((d, num, "noframes")); continue
    frr = [rgb24(f) for f in fr]
    try:
        sg = sig(frr)
    except Exception as e:
        print('SIGFAIL', d, cx, num, [len(x) for x in fr], [len(x) for x in frr]); raise
    best = None
    for agid, a in acc.items():
        d0 = sum((x - y) ** 2 for x, y in zip(sg, a["sig"])) ** .5
        if best is None or d0 < best[0]: best = (d0, agid)
        # collect all close ones
    close = sorted(((sum((x - y) ** 2 for x, y in zip(sg, a["sig"])) ** .5, agid)
                    for agid, a in acc.items()))[:4]
    hit = None
    for _, agid in close:
        if bestdiff(sub(frr), sub(acc[agid]["frames"])) <= DUP:
            hit = agid; break
    if hit:
        dupes.append((d, num, hit)); continue
    gid = ("C%03d" % num) if cx else ("G%d" % num)
    if gid in DENY:
        dupes.append((d, num, "DENY")); continue
    if gid in scenes or gid in added:
        dupes.append((d, num, "gid-exists")); continue
    added[gid] = [base64.b64encode(f).decode() for f in fr]
    add(gid, frr)
    print(f"  + {gid} {d} {len(fr)}f", flush=True)

json.dump(added, open("/tmp/additions.json", "w"))
print("added:", len(added), "dupes:", len(dupes), "bad:", bad)
from collections import Counter
print("dupe partners:", Counter(h for _, _, h in dupes).most_common(6))
print("added by dir:", Counter(os.path.dirname(os.path.join(ROOT, d, f)) for d, cx, num, f in groups) )
