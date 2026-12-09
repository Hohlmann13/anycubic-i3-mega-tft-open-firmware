#!/usr/bin/env python3
# Turn the word log of nuc120_readonly.cfg into binary images and check them
#
# This file may be distributed under the terms of the GNU GPLv3 license.
"""Convert and verify a NUC120 backup made with tools/nuc120_readonly.cfg.

The OpenOCD script writes every word it read through the flash controller
into isp_words.txt ("address value" in hex, one per line). This tool turns
that log into one binary per flash region, checks that every word is there,
compares APROM with the independent debugger read (aprom_ahb.bin) and
decodes CONFIG0.

Nothing here talks to hardware. Existing images are never overwritten with
different content.

Usage:
    python nuc120_dump.py convert backups/nuc120/run1
    python nuc120_dump.py compare backups/nuc120/run1 backups/nuc120/run2
"""
import argparse
import hashlib
import os
import struct
import sys

# name: (start address, size in bytes); NUC120LC1BN, low density
REGIONS = {
    "config": (0x00300000, 8),
    "aprom": (0x00000000, 0x8000),
    "dataflash": (0x0001F000, 0x1000),
    "ldrom": (0x00100000, 0x1000),
}
SRAM_START = 0x20000000
SRAM_END = 0x20001000           # 4 KB SRAM
EXIT_OK = 0
EXIT_ERROR = 1


def parse_words(text):
    """Return {address: value} from the script's log; reject duplicates
    that disagree and anything that is not a 32-bit aligned word."""
    words = {}
    for lineno, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) != 2:
            raise ValueError("line %d: expected 'address value'" % lineno)
        addr, value = int(parts[0], 16), int(parts[1], 16)
        if addr % 4 or value > 0xFFFFFFFF:
            raise ValueError("line %d: bad word %r" % (lineno, line))
        if words.get(addr, value) != value:
            raise ValueError("line %d: 0x%08x read twice with different "
                             "values" % (lineno, addr))
        words[addr] = value
    return words


def region_image(words, start, size):
    """Little-endian image of one region; raises if a word is missing."""
    missing = [a for a in range(start, start + size, 4) if a not in words]
    if missing:
        raise ValueError("%d words missing, first at 0x%08x"
                         % (len(missing), missing[0]))
    return b"".join(struct.pack("<I", words[a])
                    for a in range(start, start + size, 4))


def decode_config0(c0):
    return {
        "LOCK": (c0 >> 1) & 1,          # 0 = locked
        "CBS": (c0 >> 7) & 1,           # 1 = boot from APROM
        "CBORST": (c0 >> 20) & 1,
        "CBOV": (c0 >> 21) & 3,
        "CBODEN": (c0 >> 23) & 1,
        "CFOSC": (c0 >> 24) & 7,        # 0 = 4-24 MHz crystal, 7 = 22 MHz RC
        "CKF": (c0 >> 28) & 1,
    }


def check_vectors(aprom):
    """Plausibility of the APROM vector table; returns a list of problems."""
    sp, reset = struct.unpack_from("<II", aprom, 0)
    problems = []
    if aprom == b"\xff" * len(aprom):
        return ["APROM is all 0xFF (empty or read as locked)"]
    if not SRAM_START < sp <= SRAM_END:
        problems.append("initial SP 0x%08x is not inside the 4 KB SRAM" % sp)
    if not reset & 1 or (reset & ~1) >= REGIONS["aprom"][1]:
        problems.append("reset vector 0x%08x is not a Thumb address in "
                        "APROM" % reset)
    return problems


def write_unless_different(path, data):
    if os.path.exists(path):
        with open(path, "rb") as f:
            if f.read() != data:
                raise ValueError("%s exists with different content, not "
                                 "overwritten" % path)
        return
    with open(path, "wb") as f:
        f.write(data)


def convert(folder):
    with open(os.path.join(folder, "isp_words.txt"), encoding="ascii") as f:
        words = parse_words(f.read())
    images = {}
    for name, (start, size) in REGIONS.items():
        images[name] = region_image(words, start, size)
        write_unless_different(os.path.join(folder, name + ".bin"),
                               images[name])
        print("%-10s 0x%08x  %6d bytes  sha256 %s" % (
            name, start, size, hashlib.sha256(images[name]).hexdigest()[:16]))

    c0 = struct.unpack_from("<I", images["config"], 0)[0]
    fields = decode_config0(c0)
    print("CONFIG0    0x%08x  %s" % (c0, " ".join(
        "%s=%d" % kv for kv in fields.items())))
    ok = True
    if not fields["LOCK"]:
        print("WARNING: LOCK=0, the chip reports itself as locked")
        ok = False

    for problem in check_vectors(images["aprom"]):
        print("WARNING:", problem)
        ok = False

    ahb = os.path.join(folder, "aprom_ahb.bin")
    if os.path.exists(ahb):
        with open(ahb, "rb") as f:
            same = f.read() == images["aprom"]
        print("APROM via debugger read:", "identical" if same else "DIFFERENT")
        ok = ok and same
    else:
        print("aprom_ahb.bin missing, second read path not checked")
        ok = False
    return ok


def compare(folder_a, folder_b):
    ok = True
    for name in REGIONS:
        paths = [os.path.join(d, name + ".bin") for d in (folder_a, folder_b)]
        data = []
        for p in paths:
            with open(p, "rb") as f:
                data.append(f.read())
        same = data[0] == data[1]
        print("%-10s %s" % (name, "identical" if same else "DIFFERENT"))
        ok = ok and same
    return ok


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("convert", help="log -> .bin files, with checks")
    p.add_argument("folder")
    p = sub.add_parser("compare", help="compare two converted runs")
    p.add_argument("folder_a")
    p.add_argument("folder_b")
    args = parser.parse_args(argv)
    try:
        if args.cmd == "convert":
            ok = convert(args.folder)
        else:
            ok = compare(args.folder_a, args.folder_b)
    except (OSError, ValueError) as exc:
        print("ERROR:", exc)
        return EXIT_ERROR
    print("OK" if ok else "NOT OK, see above")
    return EXIT_OK if ok else EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
