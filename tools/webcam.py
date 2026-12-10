#!/usr/bin/env python3
"""Webcam oracle for LED-curtain calibration (right-hand curtain only).

OpenCV with a persistent capture handle — spawning ffmpeg per frame was a
zombie/lock factory. Open the Samsung-monitor feed once, read() on demand.

Stats: bright-pixel connected components at 96x96 (an LED dot is ~1-4 px
there; the window behind the sheer is a huge bright region in daytime, so
components are capped and bucketed by mean hue):
  buckets  -> {name: pixel count}
  led_n    -> total bright pixels inside kept components
  avg      -> mean RGB over kept pixels
  comps    -> [(cx, cy, n, bucket), ...] sorted by n desc

Usage:
    from webcam import Camera
    cam = Camera()
    buckets, led_n, avg, comps = cam.stats()
"""
import cv2
import numpy as np

SMALL = (96, 96)
LED_AREA_MAX = 40          # daytime window blobs are huge; LEDs are tiny
BRIGHT = 90                # max-channel threshold for "lit"
NAMES = ("white", "red", "yellow", "green", "aqua", "blue", "purple")


def _bucket(pr, pg, pb):
    mx, mn = max(pr, pg, pb), min(pr, pg, pb)
    if mx - mn < 40:
        return "white"
    if pg == mx:
        deg = ((pb - pr) / (mx - mn) + 2) * 60
    elif pb == mx:
        deg = ((pr - pg) / (mx - mn) + 4) * 60
    else:
        deg = ((pg - pb) / (mx - mn)) * 60
    if deg < 20 or deg >= 300:
        return "red"
    if deg < 70:
        return "yellow"
    if deg < 160:
        return "green"
    if deg < 200:
        return "aqua"
    if deg < 260:
        return "blue"
    return "purple"


class Camera:
    """Persistent UVC capture; picks the brightest feed at open time."""

    def __init__(self, idx=None, width=1920, height=1080):
        self.idx = None
        self.cap = None
        idxs = [idx] if idx is not None else [0, 1, 2]
        best_mean = -1.0
        for i in idxs:
            cap = cv2.VideoCapture(i, cv2.CAP_AVFOUNDATION)
            if not cap.isOpened():
                cap.release()
                continue
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, width)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, height)
            # AVFoundation needs warm-up reads: first read() often fails
            frame = None
            for _ in range(15):
                ok, fr = cap.read()
                if ok:
                    frame = fr
                    break
            if frame is None:
                cap.release()
                continue
            mean = float(frame.mean())
            if mean > best_mean:
                if self.cap is not None:
                    self.cap.release()
                self.cap, self.idx, best_mean = cap, i, mean
            else:
                cap.release()
        if self.cap is None:
            raise RuntimeError("no camera feed (indices 0..2 all failed)")

    def read(self):
        """One fresh BGR frame; reopens the device if the feed died."""
        ok, frame = self.cap.read()
        if not ok:
            self.cap.release()
            self.cap = cv2.VideoCapture(self.idx, cv2.CAP_AVFOUNDATION)
            ok, frame = self.cap.read()
            if not ok:
                raise RuntimeError("camera feed lost")
        return frame

    def stats(self):
        frame = self.read()
        im = cv2.resize(frame, SMALL, interpolation=cv2.INTER_AREA)
        b = im[:, :, 0].astype(int)
        g = im[:, :, 1].astype(int)
        r = im[:, :, 2].astype(int)
        mx = np.maximum(np.maximum(r, g), b)
        lit = mx > BRIGHT
        h, w = lit.shape
        seen = np.zeros_like(lit)
        ys, xs = np.nonzero(lit)
        comps = []
        sr = sg = sb = sn = 0
        for sy, sx in zip(ys, xs):
            if seen[sy, sx]:
                continue
            stack = [(sy, sx)]
            seen[sy, sx] = True
            cy = cx = n = 0
            cr = cg = cb = 0
            while stack:
                y, x = stack.pop()
                cy += y
                cx += x
                n += 1
                cr += r[y, x]
                cg += g[y, x]
                cb += b[y, x]
                for dy, dx in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                    ny, nx = y + dy, x + dx
                    if 0 <= ny < h and 0 <= nx < w and lit[ny, nx] \
                            and not seen[ny, nx]:
                        seen[ny, nx] = True
                        stack.append((ny, nx))
            if n > LED_AREA_MAX:
                continue                      # window / lamp, not LEDs
            sr += cr
            sg += cg
            sb += cb
            sn += n
            comps.append((cx // n, cy // n, n,
                          _bucket(cr / n, cg / n, cb / n)))
        buckets = {k: 0 for k in NAMES}
        for _, _, n, bk in comps:
            buckets[bk] += n
        avg = (sr // sn, sg // sn, sb // sn) if sn else (0, 0, 0)
        return buckets, sn, avg, sorted(comps, key=lambda c: -c[2])