"""Product 0x00AC animation upload: raw TSV16 frames, captured vendor flow.

    E2 07 <frame count u8>                   begin, exact three-byte echo
    E2 08 <frame index u8, 1-based> <800B>   raw frame, GATT write responses
    E2 09 01 <speed> <brightness> 00         optional device-side playback

Frames are 20x20 column-major big-endian TSV16 words. LZ4 compression is
available for storage diagnostics only; it is not used on this upload wire.
"""
from __future__ import annotations

from dataclasses import dataclass

from . import lz4block, pixels

MAX_FRAMES = 128  # application timeline buffer limit, not a measured device limit
UPLOAD_SETTLE_SECONDS = 2.55  # captured final frame to playback gap; allow storage to settle
FRAME_W = 20
FRAME_H = 20
FRAME_RAW = FRAME_W * FRAME_H * 2  # 800


@dataclass
class Animation:
    """One device's worth of frames: list of 20x20 pixel grids (TSV16)."""
    frames: list[list[list[int]]]

    def raw_frames(self) -> list[bytes]:
        return [pixels.pack_frame(f) for f in self.frames]

    def compressed(self) -> list[bytes]:
        return [lz4block.compress(r) for r in self.raw_frames()]

    def __len__(self):
        return len(self.frames)


def build_payloads(anim: Animation, speed: int = 75, brightness: int = 100,
                   with_play: bool = True) -> list[bytes]:
    """Captured AC commands; frames require per-fragment GATT write responses."""
    if not anim.frames:
        raise ValueError("empty animation")
    if len(anim.frames) > MAX_FRAMES:
        raise ValueError(f"application supports at most {MAX_FRAMES} frames per upload "
                         f"(got {len(anim.frames)})")
    payloads = [bytes([0xE2, 0x07, len(anim.frames)])]
    for idx, frame in enumerate(anim.frames, start=1):
        if len(frame) != FRAME_H or any(len(row) != FRAME_W for row in frame):
            raise ValueError("upload frames must be 20x20 TSV16 pixels")
        payloads.append(bytes([0xE2, 0x08, idx]) + pixels.pack_frame(frame))
    if with_play:
        from . import protocol
        payloads.append(protocol.cmd_play(speed, brightness))
    return payloads


def split_40x20(master: list[list[list[int]]]) -> tuple[Animation, Animation]:
    """Split a 40x20 master timeline into (left, right) 20x20 animations."""
    left, right = [], []
    for frame in master:
        if len(frame[0]) != 40:
            raise ValueError("master frames must be 40 wide")
        left.append([row[:20] for row in frame])
        right.append([row[20:] for row in frame])
    return Animation(left), Animation(right)


def stats(anim: Animation) -> dict:
    raws = anim.raw_frames()
    comps = anim.compressed()
    return {
        "frames": len(anim.frames),
        "raw_bytes": sum(len(r) for r in raws),
        "compressed_bytes": sum(len(c) for c in comps),
        "max_frame_compressed": max((len(c) for c in comps), default=0),
    }