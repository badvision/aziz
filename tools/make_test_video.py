#!/usr/bin/env python3
"""Generate the known-content capture video for the Surplife app's video import.

20x20 per curtain (10x-scaled to 200x200 px), 30 frames @ 10 fps = 3 s.
Frames 0-1 are 40-color swatch charts (exact color->word mapping).
Frames 2-29 are recognizable Christmas scenes.

Outputs:
  out/christmas_test.mp4   the video to import in the app
  out/reference.json       per-frame 20x20 [r,g,b] grids (ground truth)
  out/swatches.json        the 40 chart colors with frame/row/col ids
"""
import json, os, subprocess, random

W = H = 20
SCALE = 10
FPS = 10
OUT = os.path.join(os.path.dirname(__file__), "..", "capture_video")

RED = (255, 0, 0)
GREEN = (0, 255, 0)
YELLOW = (255, 255, 0)
BLUE = (0, 0, 255)
WHITE = (255, 255, 255)
CYAN = (0, 255, 255)
MAGENTA = (255, 0, 255)
PURPLE = (128, 0, 255)
ORANGE = (255, 128, 0)
AZURE = (0, 128, 255)
PINK = (255, 0, 128)
MINT = (0, 255, 128)
SALMON = (255, 128, 128)
LIME = (128, 255, 0)
CREAM = (255, 255, 128)
INDIGO = (64, 0, 128)
NAVY = (0, 64, 128)
MAROON = (128, 0, 64)
OLIVE = (64, 128, 0)
DKBLUE = (0, 0, 64)
GOLD = (255, 215, 0)
BROWN = (128, 64, 0)
DARKRED = (192, 0, 0)
DARKGREEN = (0, 192, 0)
DARKYELLOW = (192, 192, 0)
DARKBLUE = (0, 0, 192)
GRAY = (192, 192, 192)
LTCYAN = (192, 255, 255)
LTMAGENTA = (255, 192, 255)
LTPURPLE = (192, 0, 255)
LTORANGE = (255, 192, 0)
LTLIME = (192, 255, 0)
VDKRED = (64, 0, 0)
VDKGREEN = (0, 64, 0)
DODGER = (0, 165, 255)
VIOLET = (165, 0, 255)
HOTPINK = (255, 0, 165)
CHARTREUSE = (165, 255, 0)
MIDGRAY = (128, 128, 128)
BLACK = (0, 0, 0)
FIREORANGE = (255, 140, 0)
FIREYELLOW = (255, 230, 0)
FIRERED = (200, 30, 0)
FIREBROWN = (90, 40, 10)
SKY = (128, 192, 255)


def grid():
    return [[BLACK] * W for _ in range(H)]


def setpx(g, x, y, c):
    if 0 <= x < W and 0 <= y < H:
        g[y][x] = c


def rect(g, x0, y0, x1, y1, c):
    for y in range(y0, y1 + 1):
        for x in range(x0, x1 + 1):
            setpx(g, x, y, c)


def disc(g, cx, cy, r, c):
    for y in range(cy - r, cy + r + 1):
        for x in range(cx - r, cx + r + 1):
            if (x - cx) ** 2 + (y - cy) ** 2 <= r * r:
                setpx(g, x, y, c)


def triangle(g, cx, y_top, y_bot, c):
    for y in range(y_top, y_bot + 1):
        half = int((y - y_top) * (W // 2 - 1) / max(1, (y_bot - y_top)))
        for x in range(cx - half, cx + half + 1):
            setpx(g, x, y, c)


def chart(colors, rowcol):
    g = grid()
    cw, ch = W // 5, H // 4
    for r in range(4):
        for c in range(5):
            col = colors[r * 5 + c]
            rect(g, c * cw, r * ch, c * cw + cw - 1, r * ch + ch - 1, col)
            rowcol[f"{r},{c}"] = col
    return g


CHART_A = [RED, GREEN, YELLOW, BLUE, WHITE,
           CYAN, MAGENTA, PURPLE, ORANGE, AZURE,
           PINK, MINT, SALMON, LIME, CREAM,
           INDIGO, NAVY, MAROON, OLIVE, DKBLUE]
CHART_B = [DARKRED, DARKGREEN, DARKYELLOW, DARKBLUE, GRAY,
           LTCYAN, LTMAGENTA, LTPURPLE, LTORANGE, LTLIME,
           BROWN, VDKRED, VDKGREEN, DARKBLUE, GOLD,
           DODGER, VIOLET, HOTPINK, CHARTREUSE, MIDGRAY]


def build_frames():
    fs = []
    fs.append(chart(CHART_A, {}))
    fs.append(chart(CHART_B, {}))
    swatches = {}
    for name, colors in (("frame0", CHART_A), ("frame1", CHART_B)):
        swatches[name] = {f"{r},{c}": list(colors[r * 5 + c])
                          for r in range(4) for c in range(5)}

    # f02-04: snowfall on navy
    rnd = random.Random(42)
    for f in range(3):
        g = grid()
        rect(g, 0, 0, W - 1, H - 1, NAVY)
        for i in range(14):
            x = (i * 3 + f * 2 + rnd.randrange(3)) % W
            y = (i * 5 + f * 3) % H
            disc(g, x, y, 1, WHITE)
        fs.append(g)

    # f05-07: tree with star on dark blue
    for f in range(3):
        g = grid()
        rect(g, 0, 0, W - 1, H - 1, DARKBLUE)
        triangle(g, 10, 3, 15, (0, 150, 0))
        rect(g, 9, 16, 10, 18, BROWN)
        rect(g, 9, 2, 11, 3, GOLD)
        if f == 1:
            for i, y in enumerate(range(5, 15, 2)):
                setpx(g, 10 - i // 2, y, GOLD)
                setpx(g, 10 + i // 2, y, GOLD)
        if f == 2:
            for i, y in enumerate(range(5, 15, 2)):
                setpx(g, 10 - i // 2, y, RED)
                setpx(g, 10 + i // 2, y, WHITE)
        fs.append(g)

    # f08-10: candy cane stripes, shifting right
    for f in range(3):
        g = grid()
        for y in range(H):
            for x in range(W):
                s = (x + (2 * y) - f * 2) // 3
                setpx(g, x, y, RED if (s % 2 == 0) else WHITE)
        fs.append(g)

    # f11-13: snowman on sky
    for f in range(3):
        g = grid()
        rect(g, 0, 0, W - 1, H - 1, SKY)
        disc(g, 10, 14, 4, WHITE)
        disc(g, 10, 7, 3, WHITE)
        disc(g, 10, 2, 2, WHITE)
        for y in (12, 14, 16):
            setpx(g, 10, y, BLACK)
        rect(g, 8, 9, 12, 10, RED)
        setpx(g, 11, 2, ORANGE)
        if f:
            for i in range(14):
                setpx(g, (i * 3 + f * 2) % W, (i * 5 + f * 3) % H, WHITE)
        fs.append(g)

    # f14-16: sleigh on navy, moving right
    for f in range(3):
        g = grid()
        rect(g, 0, 0, W - 1, H - 1, DARKBLUE)
        ox = 3 + f * 3
        rect(g, ox, 12, ox + 6, 14, RED)
        rect(g, ox, 15, ox + 6, 15, GOLD)
        rect(g, ox + 6, 9, ox + 7, 14, RED)
        disc(g, ox + 1, 17, 2, NAVY)
        disc(g, ox + 5, 17, 2, NAVY)
        fs.append(g)

    # f17-19: gift on red bg, bouncing
    for f in range(3):
        g = grid()
        rect(g, 0, 0, W - 1, H - 1, RED)
        dy = -f
        rect(g, 6, 9 + dy, 13, 15 + dy, GREEN)
        rect(g, 9, 9 + dy, 10, 15 + dy, GOLD)
        rect(g, 6, 11 + dy, 13, 12 + dy, GOLD)
        disc(g, 8, 8 + dy, 1, GOLD)
        disc(g, 11, 8 + dy, 1, GOLD)
        fs.append(g)

    # f20-22: rudolph on dark green, moving left
    for f in range(3):
        g = grid()
        rect(g, 0, 0, W - 1, H - 1, (0, 64, 0))
        ox = 13 - f * 2
        disc(g, ox, 12, 3, WHITE)
        disc(g, ox - 4, 11, 2, WHITE)
        setpx(g, ox - 6, 11, RED)
        setpx(g, ox - 3, 8, BROWN)
        setpx(g, ox - 2, 7, BROWN)
        setpx(g, ox + 1, 8, BROWN)
        setpx(g, ox + 2, 7, BROWN)
        fs.append(g)

    # f23-25: fireplace
    for f in range(3):
        g = grid()
        rect(g, 0, 0, W - 1, H - 1, (40, 20, 5))
        rect(g, 3, 4, 16, 17, FIREBROWN)
        rect(g, 5, 8, 14, 16, BLACK)
        rect(g, 2, 3, 17, 4, MAROON)
        if f == 0:
            triangle(g, 10, 15, 9, FIRERED)
        elif f == 1:
            triangle(g, 10, 15, 10, FIREORANGE)
            triangle(g, 8, 15, 11, FIRERED)
            triangle(g, 12, 15, 11, FIRERED)
        else:
            triangle(g, 10, 15, 9, FIREYELLOW)
            triangle(g, 8, 15, 12, FIREORANGE)
            triangle(g, 12, 15, 12, FIREORANGE)
        fs.append(g)

    # f26-28: garland: alternating colored bulbs on a dark bg, phase shift
    bulb = [RED, GOLD, GREEN, BLUE, PINK, MAGENTA]
    for f in range(3):
        g = grid()
        rect(g, 0, 0, W - 1, H - 1, DKBLUE)
        for x in range(W):
            y = 5 + (x % 4)
            setpx(g, x, y, OLIVE)
            setpx(g, x, y + 1, bulb[(x + f) % 6])
        rect(g, 0, 15, W - 1, 18, NAVY)
        disc(g, 5, 16, 1, GOLD)
        disc(g, 10, 16, 1, GOLD)
        disc(g, 15, 16, 1, GOLD)
        fs.append(g)

    # f29: rainbow rows
    g = grid()
    rows = [RED, GOLD, GREEN, BLUE, WHITE]
    for r, c in enumerate(rows):
        rect(g, 0, r * 4, W - 1, r * 4 + 3, c)
    fs.append(g)
    return fs, swatches


def main():
    os.makedirs(OUT, exist_ok=True)
    frames, swatches = build_frames()
    assert len(frames) == 30, len(frames)
    ref = []
    for i, g in enumerate(frames):
        p = os.path.join(OUT, f"f_{i:02d}.ppm")
        with open(p, "wb") as f:
            f.write(f"P6\n{W * SCALE} {H * SCALE}\n255\n".encode())
            for y in range(H):
                for _sy in range(SCALE):
                    for x in range(W):
                        r, gc, b = g[y][x]
                        f.write(bytes((r, gc, b)) * SCALE)
        ref.append([[list(px) for px in row] for row in g])
    subprocess.run([
        "ffmpeg", "-y", "-framerate", str(FPS),
        "-i", os.path.join(OUT, "f_%02d.ppm"),
        "-c:v", "libx264", "-crf", "0", "-pix_fmt", "yuv420p",
        "-an", os.path.join(OUT, "christmas_test.mp4"),
    ], check=True, capture_output=True)
    json.dump({"w": W, "h": H, "fps": FPS, "frames": ref},
              open(os.path.join(OUT, "reference.json"), "w"))
    json.dump(swatches, open(os.path.join(OUT, "swatches.json"), "w"), indent=1)
    print("wrote", os.path.join(OUT, "christmas_test.mp4"),
          os.path.getsize(os.path.join(OUT, "christmas_test.mp4")), "bytes")


if __name__ == "__main__":
    main()
