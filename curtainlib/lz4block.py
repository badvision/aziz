"""Standard LZ4 *block* format (no frame header), for scene storage/diagnostics.

Product 0x00AC animation uploads send raw TSV16, not compressed blocks.
This codec round-trips against the reference Python `lz4` block decoder.

Format recap (LZ4 block):
    sequence := token literals [offset matchlen]
    token    := (lit_len_hi4 << 4) | (match_len_lo4)
    lengths >= 15 continue as 0xFF-run + terminator byte (summed)
    offset   := 16-bit little-endian, >= 1
    match length minimum = 4 (encoded value + 4)
    final sequence carries literals only.
"""
from __future__ import annotations

import struct


def _length_bytes(n: int) -> bytes:
    """LZ4 length extension: n // 255 x 0xFF followed by n % 255."""
    return b"\xff" * (n // 255) + bytes([n % 255])


def compress(src: bytes) -> bytes:
    """Greedy standard LZ4 block compressor (any conformant encoder works on
    the device; correctness over ratio)."""
    n = len(src)
    out = bytearray()
    table: dict[bytes, int] = {}
    anchor = i = 0
    while i < n - 12:
        key = src[i:i + 4]
        cand = table.get(key)
        table[key] = i
        if cand is not None and i - cand <= 0xFFFF:
            ml = 4
            while i + ml < n - 5 and src[cand + ml] == src[i + ml]:
                ml += 1
            lit = i - anchor
            out.append(min(lit, 15) << 4 | min(ml - 4, 15))
            out += _length_bytes(lit - 15) if lit >= 15 else b""
            out += src[anchor:i] + struct.pack("<H", i - cand)
            out += _length_bytes(ml - 19) if ml - 4 >= 15 else b""
            i += ml
            anchor = i
        else:
            i += 1
    lit = n - anchor
    out.append(min(lit, 15) << 4)
    out += _length_bytes(lit - 15) if lit >= 15 else b""
    return bytes(out + src[anchor:])


def decompress(src: bytes, max_size: int = 1 << 20) -> bytes:
    """Standard LZ4 block decompressor; max_size is a safety cap."""
    dst = bytearray()
    i = 0
    while i < len(src):
        token = src[i]
        i += 1
        lit = token >> 4
        if lit == 15:
            while True:
                b = src[i]
                i += 1
                lit += b
                if b != 255:
                    break
        dst += src[i:i + lit]
        i += lit
        if i >= len(src):
            break
        dec = src[i] | src[i + 1] << 8
        i += 2
        ml = token & 15
        if ml == 15:
            while True:
                b = src[i]
                i += 1
                ml += b
                if b != 255:
                    break
        if len(dst) + ml + 4 > max_size:
            raise ValueError("decompressed size exceeds cap")
        for _ in range(ml + 4):
            dst.append(dst[-dec])
    return bytes(dst)