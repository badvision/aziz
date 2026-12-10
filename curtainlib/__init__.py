"""curtainlib — control Surplife/Zengge/MagicHome2 "IOTBT" BLE LED curtains.

Modules:
    pixels    TSV16 pixel format (hue7|sat4|val5), column-major frames
    lz4block  LZ4 block codec for scene storage and compression diagnostics
    protocol  transport envelope, fragmentation, command payloads
    upload    product 0x00AC E207/E208 raw animation upload builder
    device    async bleak driver (single device + 40x20 group)
    sim       virtual device for hardware-less testing / editor sim mode
"""
from . import pixels, lz4block, protocol, upload, device, sim  # noqa: F401

__all__ = ["pixels", "lz4block", "protocol", "upload", "device", "sim"]