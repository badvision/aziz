#!/usr/bin/env python3
"""Scan for IOTBT LED curtain controllers.

    .venv/bin/python tools/scan.py [timeout_seconds]

Note: these controllers are single-central — if one is already connected to
another phone it stops advertising and will not show up here. Disconnect the
other app first.
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from curtainlib import protocol
from curtainlib.device import CurtainDevice


async def main(timeout: float) -> int:
    print(f"Scanning for '{protocol.NAME_PREFIX}*' devices for {timeout:.0f}s ...")
    try:
        devs = await CurtainDevice.scan(timeout=timeout)
    except Exception as e:
        print(f"scan failed: {e}")
        print("On macOS, grant your terminal Bluetooth permission "
              "(System Settings > Privacy & Security > Bluetooth).")
        return 1
    if not devs:
        print("None found.")
        print("- Is the curtain powered?")
        print("- Is it connected to the vendor app / another phone? (single-central)")
        return 1
    for d in devs:
        print(f"  {d.address}   {d.name or '(no name)':16s} rssi={d.rssi}")
    print("\nConnect with:  .venv/bin/python tools/send.py --address <ADDR> ...")
    return 0


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] in ("-h", "--help"):
        print(__doc__)
        sys.exit(0)
    t = float(sys.argv[1]) if len(sys.argv) > 1 else 6.0
    sys.exit(asyncio.run(main(t)))