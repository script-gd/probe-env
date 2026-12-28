#!/usr/bin/env python3
"""Read Godot 4.8 editor RVAs from matched, extracted debug images (64-bit Python).

    python tools/symbols.py --check evidence/machines.csv *.debugsymbols Godot.app.dSYM
    python tools/symbols.py Godot.app.dSYM/Contents/Resources/DWARF/Godot

Inputs are the official ELF64 or MinGW PE32+ .debugsymbols files or thin
Mach-O dSYMs. Match the debug package to the editor before use (debuglink
CRC/build ID or LC_UUID). The optional check compares the four RVAs with
native runtime observations. It does not authenticate the debug package.
The output is CSV. A delta is the signed RVA difference from the getter.
"""
import argparse
import csv
import mmap
import struct
import sys
from pathlib import Path

KEYS = ("entry", "slot_max", "object_slots", "lock")
FIELDS = ["target", *(k + "_rva" for k in KEYS), *(k + "_delta" for k in KEYS[1:])]


def require(condition, message):
    if not condition:
        raise ValueError(message)


def checked(data, start, size):
    require(0 <= start <= start + size <= len(data), "table outside input file")
    return start + size


def offsets(data, start, size, platform):
    """Map exact Itanium symbol name offsets, including suffix-shared strings."""
    names = (b"_ZL39gdextension_object_get_instance_from_id" +
             (b"m" if platform == "linux" else b"y"),
             b"_ZN8ObjectDB8slot_maxE", b"_ZN8ObjectDB12object_slotsE", b"_ZN8ObjectDB9spin_lockE")
    end = checked(data, start, size)
    wanted = {}
    for key, name in zip(KEYS, names):
        raw = (b"_" if platform == "macos" else b"") + name + b"\x00"
        pos = data.find(raw, start, end)
        while pos != -1:
            # The symbol record must itself point here. This rules out .refptr.*
            # indirections in MinGW COFF. The NUL rules out cold function clones.
            wanted[pos - start] = key
            pos = data.find(raw, pos + len(raw), end)
    return wanted


def arch(machine, x64, arm64):
    require(machine in (x64, arm64), f"unsupported CPU {machine:#x}")
    return "x64" if machine == x64 else "arm64"


def put(found, key, rva):
    require(0 <= rva < 1 << 64, f"invalid RVA for {key}")
    require(key not in found or found[key] == rva, f"ambiguous symbol for {key}")
    found[key] = rva


def elf(data, found):
    require(data[:6] == b"\x7fELF\x02\x01", "expected a little-endian ELF64 image")
    machine, = struct.unpack_from("<H", data, 18)
    ph, sh = struct.unpack_from("<QQ", data, 32)
    psize, pn, ssize, sn = struct.unpack_from("<HHHH", data, 54)
    require(psize == 56 and ssize == 64, "unsupported ELF layout")
    checked(data, ph, psize * pn)
    checked(data, sh, ssize * sn)
    loads = [struct.unpack_from("<Q", data, p + 16)[0]
             for p in range(ph, ph + pn * psize, psize)
             if struct.unpack_from("<I", data, p)[0] == 1]
    require(loads, "missing PT_LOAD")
    base = min(loads)
    for i in range(sn):
        section = sh + i * ssize
        if struct.unpack_from("<I", data, section + 4)[0] != 2:  # SHT_SYMTAB
            continue
        sym, size, link = struct.unpack_from("<QQI", data, section + 24)
        stride, = struct.unpack_from("<Q", data, section + 56)
        require(link < sn and stride == 24 and size % stride == 0, "bad ELF symbol table")
        strings, length = struct.unpack_from("<QQ", data, sh + link * ssize + 24)
        wanted = offsets(data, strings, length, "linux")
        for pos in range(sym, checked(data, sym, size), stride):
            name, _, _, idx, address = struct.unpack_from("<IBBHQ", data, pos)
            if name in wanted and 0 < idx < sn:
                put(found, wanted[name], address - base)
    return "linux-" + arch(machine, 0x3E, 0xB7)


def pe(data, found):
    nt, = struct.unpack_from("<I", data, 0x3C)
    require(data[nt:nt + 4] == b"PE\0\0", "bad PE signature")
    machine, sn, _, sym, count, opt = struct.unpack_from("<HHIIIH", data, nt + 4)
    require(struct.unpack_from("<H", data, nt + 24)[0] == 0x20B, "expected PE32+")
    sh = nt + 24 + opt
    checked(data, sh, sn * 40)
    require(sym and count, "missing COFF symbol table")
    strings = checked(data, sym, count * 18)
    length, = struct.unpack_from("<I", data, strings)
    wanted = offsets(data, strings, length, "windows")
    i = 0
    while i < count:
        zero, name, value, idx, _, kind, aux = struct.unpack_from("<IIIhHBB", data, sym + i * 18)
        if zero == 0 and name in wanted and 0 < idx <= sn and kind in (2, 3):
            # COFF records have a one-based section number and section-local value.
            rva, = struct.unpack_from("<I", data, sh + (idx - 1) * 40 + 12)
            put(found, wanted[name], rva + value)
        i += 1 + aux
    require(i == count, "incomplete auxiliary COFF record")
    return "windows-" + arch(machine, 0x8664, 0xAA64)


def macho(data, found):
    machine, _, kind, ncmds, size = struct.unpack_from("<IIIII", data, 4)
    require(kind == 0xA, "expected MH_DSYM")
    pos = 32
    end = checked(data, pos, size)
    base = table = None
    for _ in range(ncmds):
        cmd, size = struct.unpack_from("<II", data, pos)
        require(8 <= size <= end - pos, "invalid Mach-O command length")
        if cmd == 0x19 and data[pos + 8:pos + 15] == b"__TEXT\0":
            base, = struct.unpack_from("<Q", data, pos + 24)
        if cmd == 2:  # LC_SYMTAB
            table = struct.unpack_from("<IIII", data, pos + 8)
        pos += size
    require(base is not None and table, "missing __TEXT or LC_SYMTAB")
    sym, count, strings, length = table
    wanted = offsets(data, strings, length, "macos")
    for pos in range(sym, checked(data, sym, count * 16), 16):
        name, kind, idx, _, address = struct.unpack_from("<IBBHQ", data, pos)
        if name in wanted and (kind & 0xEE) == 0x0E and idx:  # N_SECT, no STAB
            put(found, wanted[name], address - base)
    return "macos-" + arch(machine, 0x01000007, 0x0100000C)


def resolve(path):
    if path.is_dir():
        path = path / "Contents/Resources/DWARF/Godot"
    found = {}
    with path.open("rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as data:
        magic = data[:4]
        if magic == b"\x7fELF":
            target = elf(data, found)
        elif magic[:2] == b"MZ":
            target = pe(data, found)
        elif magic == b"\xcf\xfa\xed\xfe":
            target = macho(data, found)
        else:
            raise ValueError("expected extracted ELF64, PE32+ or thin Mach-O dSYM")
    require(len(found) == len(KEYS), "missing symbols: " + ", ".join(k for k in KEYS if k not in found))
    return target, found


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", type=Path, help="compare each input with the machines.csv row for its platform")
    parser.add_argument("files", type=Path, nargs="+")
    args = parser.parse_args()
    expected = {}
    if args.check:
        with args.check.open(encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                target = row["target"]
                require(target not in expected, f"duplicate target {target}")
                expected[target] = {k: int(row[k + "_rva"], 0) for k in KEYS}
    output = []
    for path in args.files:
        target, found = resolve(path)
        if args.check:
            require(target in expected, f"missing {target} in {args.check}")
            for k in KEYS:
                require(found[k] == expected[target][k],
                        f"{target} {k}: {found[k]:#x} != {expected[target][k]:#x}")
        output.append([target, *(hex(found[k]) for k in KEYS),
                       *(hex(found[k] - found["entry"]) for k in KEYS[1:])])
    out = csv.writer(sys.stdout, lineterminator="\n")
    out.writerow(FIELDS)
    out.writerows(output)


if __name__ == "__main__":
    try:
        main()
    except (KeyError, OSError, ValueError, struct.error, csv.Error, OverflowError) as error:
        sys.exit(f"Symbol extraction failed: {error}")
