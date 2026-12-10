#!/usr/bin/env python3
"""Extract BLE ATT write payloads from an Android HCI snoop log.

Filters ACL/ATT write request (0x12) / write command (0x52) / prepared
writes (0x16/0x52 exec), and prints each payload as hex with a timestamp,
grouped by connection handle. Used to diff the vendor app's ea 0x upload
sequence against ours.

Usage: .venv/bin/python tools/parse_snoop.py <btsnoop_hci.log> [grep-prefix]
"""
import struct
import sys
from datetime import datetime, timedelta

MAGIC = b"btsnoop\x00"
EPOCH = datetime(2000, 1, 1)
MICROS = 2058048000000000  # btsnoop epoch -> unix us (approx, label only)


def iter_records(path):
    with open(path, "rb") as f:
        if f.read(8) != MAGIC:
            raise SystemExit(f"not a btsnoop file: {path}")
        version, dl = struct.unpack(">II", f.read(8))
        while True:
            hdr = f.read(24)
            if len(hdr) < 24:
                return
            orig, incl, flags, drops, ts = struct.unpack(">IIIIq", hdr)
            data = f.read(incl)
            yield ts, data[:incl]


def att_writes(data):
    """yield (att_opcode, value) from an ACL/ATT record, following prep writes."""
    if len(data) < 9 or data[0] not in (2, 4):  # ACL data / event? ACL=2
        return
    acl = data[1:]
    if len(acl) < 4:
        return
    # ACL header: handle(2) flags(1) frag(1)... actually 4 bytes:
    handle = acl[0] | (acl[1] << 8)
    # l2cap: len(2) cid(2)
    if len(acl) < 8:
        return
    l2len = acl[2] | (acl[3] << 8)
    cid = acl[4] | (acl[5] << 8)
    if cid != 0x0004:
        return
    att = acl[8:8 + l2len]
    if len(att) < 3:
        return
    op = att[0]
    if op in (0x12, 0x52):  # write req / write cmd
        yield handle, op, att[3:]
    elif op == 0x16:  # prepare write req: handle(2) value(3..)
        h = att[1] | (att[2] << 8)
        yield handle, 0x16, att[3:]


def main():
    path = sys.argv[1]
    prefix = sys.argv[2] if len(sys.argv) > 2 else ""
    prev = None
    for ts, data in iter_records(path):
        for handle, op, val in att_writes(data):
            hx = val.hex()
            if prefix and not hx.startswith(prefix):
                continue
            t = (ts - MICROS) / 1e6 if prev is None else (ts - prev) / 1e6
            prev = ts
            print(f"h{handle:04x} op{op:02x} +{t:7.3f}s {hx}")


if __name__ == "__main__":
    main()