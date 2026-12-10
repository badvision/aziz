#!/usr/bin/env python3
"""Rebuild the vendor app's E2 08 frame payloads from the logcat capture.

Log format: `... I HBConnectionImpl: writer.bytes : <hex>`
V1 fragments (protocol.py Framer):
  unfrag: 01 SEQ 80 00 TOT BE16 (TOT+1) BE16 0A <payload>
  frag0:  41 SEQ 00 00 TOT BE16 (CHK+1) BE16 0A <chunk>
  frage k: 41 SEQ CTL BE16(k, 0x8000 = last) CHK BE16 <chunk>
"""
import json, re, sys
from collections import defaultdict

LOG = sys.argv[1] if len(sys.argv) > 1 else "/tmp/cap/logcat.log"
OUT = sys.argv[2] if len(sys.argv) > 2 else "/tmp/cap/frames_recon.json"

lines = []
for ln in open(LOG, errors="replace"):
    m = re.search(r"writer\.bytes : ([0-9A-Fa-f]+)\s*$", ln)
    if m:
        ts = ln[:19]
        lines.append((ts, bytes.fromhex(m.group(1))))

frags = defaultdict(list)
solo = []
for ts, b in lines:
    if len(b) < 9 or b[0] not in (0x01, 0x41):
        continue
    if b[0] == 0x01:
        seq, tot = b[1], int.from_bytes(b[4:6], "big")
        payload = b[9:9 + tot]
        if len(payload) == tot:
            solo.append((ts, b[1], payload))
    else:
        seq = b[1]
        if b[2:4] == b"\x00\x00":
            tot = int.from_bytes(b[4:6], "big")
            chlen = int.from_bytes(b[6:8], "big") - 1
            chunk = b[9:9 + chlen]
            frags[seq].append((tot, chunk, True))  # frag 0
        else:
            ctl = int.from_bytes(b[2:4], "big")
            chlen = int.from_bytes(b[4:6], "big")
            chunk = b[6:6 + chlen]
            last = bool(ctl & 0x8000)
            frags[seq].append((0, chunk, last))

recon = []
for seq, parts in frags.items():
    parts.sort(key=lambda p: p[0] if not p[2] else -1)  # frag0 first
    if not parts or not parts[0][2]:
        continue
    tot = parts[0][0]
    payload = b"".join(p[1] for p in parts)
    if len(payload) != tot:
        print(f"seq {seq:#04x}: length mismatch {len(payload)} != {tot}", file=sys.stderr)
        continue
    recon.append((seq, payload))

frames = {}
control = []
for seq, payload in recon:
    if len(payload) >= 3 and payload[0] == 0xE2 and payload[1] == 0x08:
        idx = payload[2]
        data = payload[3:]
        if len(data) == 800:
            frames[idx] = data
        else:
            print(f"E2 08 idx {idx}: {len(data)} frame bytes (expected 800)", file=sys.stderr)
    elif len(payload) >= 2 and payload[0] == 0xE2 and payload[1] in (0x07, 0x09, 0x0B, 0x0C):
        control.append((seq, payload.hex()))
    elif len(payload) >= 3 and payload[0] == 0xEA:
        control.append((seq, payload.hex()))

for ts, seq, payload in solo:
    if len(payload) >= 2 and payload[0] == 0xE2 and payload[1] in (0x07, 0x09, 0x0B, 0x0C):
        control.append((seq, payload.hex()))
    elif len(payload) >= 3 and payload[0] == 0xEA:
        control.append((seq, payload.hex()))

print(f"reassembled {len(recon)} fragmented payloads, {len(solo)} unfragmented")
print(f"frames recovered: {sorted(frames)}")
print("control commands:")
for seq, h in sorted(control):
    print(f"  seq {seq:#04x}: {h}")

# word extraction
words = {idx: [int.from_bytes(d[2 * i:2 * i + 2], "big") for i in range(400)]
         for idx, d in frames.items()}
json.dump({"frames": {str(k): v for k, v in words.items()},
           "control": control}, open(OUT, "w"))
print(f"wrote {OUT}")
