#!/usr/bin/env python3
"""Inspect a probe DSO on any host; execute it only on a matching native host.

Static inspection requires llvm-readobj and supports arbitrary C function
exports via --symbol. Native runners can omit llvm-readobj when running the
standard probe: the portable binary-header checks and a real ctypes symbol
lookup/call still run. --load is restricted to the standard int(int) probe.
Only run --load on trusted probe artifacts produced by this experiment.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
from pathlib import Path
import platform
import re
import struct
import subprocess
import sys


SYMBOL = "zig_clang_probe"
ARCHES = {"x86_64": "x86_64", "amd64": "x86_64", "arm64": "aarch64", "aarch64": "aarch64"}
FORMATS = {"linux": "ELF", "windows": "PE/COFF", "macos": "Mach-O"}


class VerificationError(RuntimeError):
    pass


def require(condition: bool, message: str) -> None:
    if not condition:
        raise VerificationError(message)


def parse_target(target: str) -> tuple[str, str, tuple[int, ...] | None]:
    parts = target.lower().split("-")
    require(len(parts) >= 2 and len(parts) <= 3, f"unsupported Zig target: {target}")
    arch = ARCHES.get(parts[0])
    os_name = parts[1].split(".", 1)[0]
    require(arch is not None and os_name in FORMATS, f"unsupported Zig target: {target}")
    abi = parts[2] if len(parts) == 3 else "none"
    glibc_version = None
    if os_name == "linux":
        match = re.fullmatch(r"gnu(?:\.(\d+\.\d+(?:\.\d+)?))?", abi)
        require(match is not None, f"this verifier supports GNU/Linux, not {abi}")
        if match.group(1):
            glibc_version = tuple(map(int, match.group(1).split(".")))
    elif os_name == "windows":
        require(abi in ("gnu", "msvc"), f"unsupported Windows ABI: {abi}")
    else:
        require(abi == "none", f"unsupported macOS ABI: {abi}")
    return arch, os_name, glibc_version


def host_target() -> tuple[str | None, str | None]:
    os_name = (
        "windows" if sys.platform == "win32" else
        "macos" if sys.platform == "darwin" else
        "linux" if sys.platform.startswith("linux") else None
    )
    # In particular, Windows reports AMD64/ARM64 and macOS reports arm64.
    return ARCHES.get(platform.machine().lower()), os_name


def check_native_target(arch: str, os_name: str) -> None:
    host_arch, host_os = host_target()
    require(
        struct.calcsize("P") == 8 and (arch, os_name) == (host_arch, host_os),
        f"--load requires a matching 64-bit native Python process: "
        f"target={arch}-{os_name}, host={host_arch}-{host_os} "
        f"({struct.calcsize('P') * 8}-bit)",
    )


def check_binary_header(data: bytes, arch: str, os_name: str) -> None:
    """Validate a single little-endian 64-bit shared image, not just magic."""
    if os_name == "linux":
        require(len(data) >= 64 and data[:4] == b"\x7fELF", "expected ELF")
        require(data[4:6] == b"\x02\x01", "expected 64-bit little-endian ELF")
        elf_type, machine = struct.unpack_from("<HH", data, 16)
        require(elf_type == 3, f"expected ELF ET_DYN, found type {elf_type}")
        require(machine == {"x86_64": 62, "aarch64": 183}[arch], f"wrong ELF machine: {machine}")
        phoff = struct.unpack_from("<Q", data, 32)[0]
        phentsize, phnum = struct.unpack_from("<HH", data, 54)
        require(phnum > 0 and phentsize >= 56 and phoff + phnum * phentsize <= len(data),
                "invalid ELF program header table")
        # A PIE is also ET_DYN, but the ordinary executable has PT_INTERP.
        require(all(struct.unpack_from("<I", data, phoff + i * phentsize)[0] != 3
                    for i in range(phnum)), "ELF has PT_INTERP (expected a DSO, not a PIE)")
    elif os_name == "windows":
        require(len(data) >= 64 and data[:2] == b"MZ", "expected PE DOS header")
        pe = struct.unpack_from("<I", data, 0x3C)[0]
        require(pe + 26 <= len(data) and data[pe:pe + 4] == b"PE\0\0", "invalid PE signature")
        machine = struct.unpack_from("<H", data, pe + 4)[0]
        opt_size, characteristics = struct.unpack_from("<HH", data, pe + 20)
        require(machine == {"x86_64": 0x8664, "aarch64": 0xAA64}[arch], f"wrong PE machine: {machine:#x}")
        require(characteristics & 0x2000 != 0, "PE image does not have IMAGE_FILE_DLL")
        require(opt_size >= 2 and pe + 24 + opt_size <= len(data)
                and struct.unpack_from("<H", data, pe + 24)[0] == 0x20B,
                "expected a valid PE32+ optional header")
    else:
        require(len(data) >= 32 and data[:4] == b"\xcf\xfa\xed\xfe", "expected thin 64-bit Mach-O")
        cpu, _, filetype = struct.unpack_from("<III", data, 4)
        require(cpu == {"x86_64": 0x01000007, "aarch64": 0x0100000C}[arch], f"wrong Mach-O CPU: {cpu:#x}")
        require(filetype == 6, f"expected MH_DYLIB, found Mach-O type {filetype}")


def blocks(text: str, label: str, opening: str = "{", closing: str = "}") -> list[str]:
    """Extract LLVM-style structured text blocks, matching closing indentation.

    Scope matters: a symbol listed in imports or a version requirement is not
    equivalent to a defined/exported symbol. Nested fields remain in the body.
    """
    regex = re.compile(
        r"^([ \t]*)" + re.escape(label) + r"[ \t]*" + re.escape(opening) +
        r"[^\n]*\n(.*?)^\1" + re.escape(closing) + r"[ \t]*$", re.MULTILINE | re.DOTALL,
    )
    return [m.group(2) for m in regex.finditer(text)]


def field(block: str, name: str) -> str:
    match = re.search(r"^[ \t]*" + re.escape(name) + r":[ \t]*(.*)$", block, re.MULTILINE)
    return match.group(1).strip() if match else ""


def elf_metadata(report: str, glibc_version: tuple[int, ...] | None,
                 export_symbol: str = SYMBOL) -> dict:
    dynsym = blocks(report, "DynamicSymbols", "[", "]")
    require(len(dynsym) == 1, "llvm-readobj did not report exactly one ELF dynamic symbol table")
    for symbol in blocks(dynsym[0], "Symbol"):
        name = re.sub(r"\s+\((?:0x[0-9a-fA-F]+|\d+)\)$", "", field(symbol, "Name"))
        section = field(symbol, "Section")
        if (name == export_symbol or name.startswith(export_symbol + "@@")) and (
            field(symbol, "Binding").split(" ", 1)[0] in ("Global", "Weak")
            and field(symbol, "Type").split(" ", 1)[0] in ("Function", "GNU_IFunc")
            and section and not re.match(r"(?:Undefined|UND|SHN_UNDEF)(?:\s|$)", section)
            and "STV_HIDDEN" not in symbol and "STV_INTERNAL" not in symbol
        ):
            break
    else:
        raise VerificationError(f"ELF .dynsym does not define exported function {export_symbol}")

    library_lists = blocks(report, "NeededLibraries", "[", "]")
    require(len(library_lists) == 1, "missing ELF NeededLibraries report")
    needed = [s.strip() for s in library_lists[0].splitlines() if s.strip()]
    requirements = []
    version_sections = blocks(report, "VersionRequirements", "[", "]")
    require(len(version_sections) == 1, "missing ELF VersionRequirements report")
    for dependency in blocks(version_sections[0], "Dependency"):
        library = field(dependency, "FileName")
        entries = blocks(dependency, "Entry")
        require(bool(library) and bool(field(dependency, "Count"))
                and len(entries) == int(field(dependency, "Count")),
                "incomplete ELF version dependency report")
        for entry in entries:
            version_name = field(entry, "Name")
            require(bool(version_name), "missing ELF version requirement name")
            requirements.append({"library": library, "version": version_name})
    glibc = []
    for requirement in requirements:
        match = re.fullmatch(r"GLIBC_(\d+(?:\.\d+)+)", requirement["version"])
        if match:
            glibc.append(tuple(map(int, match.group(1).split("."))))
    if glibc_version is not None and export_symbol == SYMBOL:
        require(any(name == "libc.so.6" for name in needed) and bool(glibc),
                "fixture must have an actual libc.so.6 dependency and numeric GLIBC version requirements")
    # Compare numeric components, not strings (2.9 < 2.28). GLIBC_PRIVATE or
    # other tags have no numeric ordering and remain visible in the report.
    max_glibc = max(glibc, key=lambda x: x + (0,) * max(0, 3 - len(x)), default=None)
    if glibc_version is not None and max_glibc is not None:
        pad = lambda x: x + (0,) * max(0, 3 - len(x))
        require(pad(max_glibc) <= pad(glibc_version),
                f"ELF requires GLIBC_{'.'.join(map(str, max_glibc))}, newer than target {glibc_version}")
    return {
        "needed_libraries": needed,
        "version_requirements": requirements,
        "max_required_glibc": ".".join(map(str, max_glibc)) if max_glibc else None,
    }


def coff_metadata(report: str, export_symbol: str = SYMBOL) -> dict:
    exports = blocks(report, "Export")
    require(any(field(b, "Name") == export_symbol and field(b, "RVA") and not field(b, "ForwardedTo")
                and int(field(b, "RVA"), 0) != 0 for b in exports),
            f"DLL export table does not define {export_symbol}")
    return {
        "imports": [field(b, "Name") for b in blocks(report, "Import")],
        "delay_imports": [field(b, "Name") for b in blocks(report, "DelayImport")],
    }


def uleb(data: bytes, pos: int, limit: int) -> tuple[int, int]:
    value = 0
    for shift in range(0, 70, 7):
        require(pos < limit, "truncated Mach-O export trie ULEB128")
        byte = data[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, pos
    raise VerificationError("invalid Mach-O export trie ULEB128")


def trie_has_export(trie: bytes, name: bytes) -> bool:
    """Follow the exact name in the dyld export trie, including stripped dylibs."""
    offset, remaining = 0, name
    visited = set()
    while offset not in visited:
        visited.add(offset)
        require(0 <= offset < len(trie), "invalid Mach-O export trie node")
        size, pos = uleb(trie, offset, len(trie))
        end = pos + size
        require(end < len(trie), "truncated Mach-O export trie terminal")
        if not remaining:
            if size == 0:
                return False
            flags, pos = uleb(trie, pos, end)
            # This fixture must define a regular export, not a reexport from a
            # different dylib or TLS/absolute symbol.
            if flags & 0x08 or flags & 0x03:
                return False
            _, _ = uleb(trie, pos, end)  # Require a well-formed address field.
            return True
        count = trie[end]
        pos = end + 1
        next_node = None
        for _ in range(count):
            nul = trie.find(b"\0", pos)
            require(nul > pos, "invalid Mach-O export trie edge")
            edge = trie[pos:nul]
            child, pos = uleb(trie, nul + 1, len(trie))
            if remaining.startswith(edge):
                require(next_node is None, "ambiguous export trie edge")
                next_node = child, remaining[len(edge):]
        if next_node is None:
            return False
        offset, remaining = next_node
    raise VerificationError("cyclic Mach-O export trie")


def macho_metadata(data: bytes, export_symbol: str = SYMBOL) -> dict:
    # llvm-readobj --needed-libs includes LC_ID_DYLIB among dependencies and
    # has no export-trie dumper. Parse the load commands directly to avoid
    # calling a local/non-exported Mach-O symtab entry an exported function.
    ncmds, cmd_size = struct.unpack_from("<II", data, 16)
    end = 32 + cmd_size
    require(end <= len(data) and ncmds <= cmd_size // 8, "invalid Mach-O load command table")
    dependencies, rpaths, export_ranges = [], [], []
    install_name = None
    pos = 32
    dylib_commands = {0xC: "load", 0x80000018: "weak", 0x8000001F: "reexport",
                      0x20: "lazy", 0x80000023: "upward"}
    for _ in range(ncmds):
        require(pos + 8 <= end, "truncated Mach-O load command")
        command, size = struct.unpack_from("<II", data, pos)
        require(size >= 8 and pos + size <= end, "invalid Mach-O load command size")
        if command in dylib_commands or command in (0xD, 0x8000001C):
            require(size >= (12 if command == 0x8000001C else 24), "truncated Mach-O string command")
            name_offset = struct.unpack_from("<I", data, pos + 8)[0]
            require(name_offset < size, "invalid Mach-O load command string offset")
            nul = data.find(b"\0", pos + name_offset, pos + size)
            require(nul != -1, "unterminated Mach-O load command string")
            name = data[pos + name_offset:nul].decode("utf-8", errors="replace")
            if command == 0xD:
                install_name = name
            elif command == 0x8000001C:
                rpaths.append(name)
            else:
                dependencies.append({"kind": dylib_commands[command], "name": name})
        elif command == 0x80000033:  # LC_DYLD_EXPORTS_TRIE
            require(size >= 16, "truncated LC_DYLD_EXPORTS_TRIE")
            export_ranges.append(struct.unpack_from("<II", data, pos + 8))
        elif command in (0x22, 0x80000022):  # LC_DYLD_INFO(_ONLY)
            require(size >= 48, "truncated LC_DYLD_INFO")
            export_ranges.append(struct.unpack_from("<II", data, pos + 40))
        pos += size
    require(pos == end, "inconsistent Mach-O load command table size")
    found = False
    for off, size in set(export_ranges):
        require(off + size <= len(data), "invalid Mach-O export trie range")
        if size and trie_has_export(data[off:off + size], b"_" + export_symbol.encode("ascii")):
            found = True
    require(found, f"Mach-O dyld export trie does not define _{export_symbol}")
    return {"install_name": install_name, "needed_libraries": dependencies, "rpaths": rpaths}


def inspect(readobj: str, path: Path, data: bytes, arch: str, os_name: str,
            glibc_version: tuple[int, ...] | None, export_symbol: str = SYMBOL) -> dict:
    flags = ["--file-header"]
    if os_name == "linux":
        flags += ["--elf-output-style=LLVM", "--dyn-symbols", "--needed-libs", "--version-info"]
    elif os_name == "windows":
        flags += ["--coff-exports", "--coff-imports"]
    else:
        flags += ["--needed-libs", "--macho-version-min"]
    result = subprocess.run([readobj, *flags, str(path)], capture_output=True,
                            encoding="utf-8", errors="replace", timeout=60,
                            env={**os.environ, "LC_ALL": "C", "LANG": "C"})
    require(result.returncode == 0, f"llvm-readobj failed ({result.returncode}): {result.stderr.strip()}")
    report = result.stdout
    formats = re.findall(r"^Format:\s*(.+)$", report, re.MULTILINE)
    arches = re.findall(r"^Arch:\s*(\S+)\s*$", report, re.MULTILINE)
    expected_prefix = {"linux": "elf", "windows": "coff", "macos": "mach-o"}[os_name]
    require(len(formats) == 1 and formats[0].strip().lower().startswith(expected_prefix),
            f"incorrect llvm-readobj format: {formats}")
    require(len(arches) == 1 and ARCHES.get(arches[0].lower()) == arch,
            f"incorrect llvm-readobj architecture: {arches}")
    if os_name == "linux":
        metadata = elf_metadata(report, glibc_version, export_symbol)
    elif os_name == "windows":
        metadata = coff_metadata(report, export_symbol)
    else:
        metadata = macho_metadata(data, export_symbol)
        # Preserve actual deployment-load-command information for review.
        metadata["llvm_readobj_version_min"] = "\n".join(
            line for line in report.splitlines() if re.search(r"\b(?:VersionMin|MinOS|SDK|Platform|Version|Cmd)\b", line)
        )
    return {"llvm_readobj_format": formats[0].strip(), "llvm_readobj_arch": arches[0],
            "llvm_readobj_warnings": result.stderr.strip(), **metadata}


def native_load(path: Path) -> list[dict[str, int]]:
    # Explicit absolute path; Windows allows the probe's own dependency directory.
    if sys.platform == "win32" and hasattr(os, "add_dll_directory"):
        with os.add_dll_directory(str(path.parent)):
            library = ctypes.CDLL(str(path))
    else:
        library = ctypes.CDLL(str(path))
    function = getattr(library, SYMBOL)
    function.argtypes = [ctypes.c_int]
    function.restype = ctypes.c_int
    calls = []
    for argument in (7, -3, 0, 42, 7):
        value = function(argument)
        expected = argument * argument
        require(value == expected, f"{SYMBOL}({argument}) returned {value}; expected {expected}")
        calls.append({"input": argument, "result": value})
    return calls


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--library", type=Path, required=True)
    parser.add_argument("--target", required=True, help="Zig target triple, optionally versioned")
    parser.add_argument("--symbol", default=SYMBOL,
                        help=f"C function export to inspect (default: {SYMBOL}; static only for other symbols)")
    parser.add_argument("--llvm-readobj", help="llvm-readobj executable; required without --load")
    parser.add_argument("--load", action="store_true", help="execute the probe on a matching native host")
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", args.symbol):
        parser.error("--symbol expects a C identifier (without Mach-O's ABI-added underscore)")
    if args.load and args.symbol != SYMBOL:
        parser.error(f"--load can only call the int(int) fixture {SYMBOL}; use static inspection for --symbol {args.symbol}")
    if not args.llvm_readobj and not args.load:
        parser.error("--llvm-readobj is required for static-only verification")
    try:
        arch, os_name, glibc_version = parse_target(args.target)
        if args.load:
            check_native_target(arch, os_name)
        library = args.library.resolve(strict=True)
        require(library.is_file(), f"not a regular library file: {library}")
        data = library.read_bytes()
        check_binary_header(data, arch, os_name)
        report = {
            "library": str(library), "target": args.target, "format": FORMATS[os_name],
            "architecture": arch, "size_bytes": len(data), "export": args.symbol,
            "static_inspector": "llvm-readobj" if args.llvm_readobj else "portable header + native symbol lookup",
        }
        if args.llvm_readobj:
            report.update(inspect(args.llvm_readobj, library, data, arch, os_name, glibc_version, args.symbol))
        elif os_name == "macos":
            report.update(macho_metadata(data, args.symbol))
        if args.load:
            report["native_load"] = {"status": "passed", "calls": native_load(library)}
        else:
            report["native_load"] = {"status": "not requested"}
        report["status"] = "passed"
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0
    except (VerificationError, OSError, subprocess.SubprocessError, ValueError, AttributeError, struct.error) as exc:
        print(f"verification FAILED: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
