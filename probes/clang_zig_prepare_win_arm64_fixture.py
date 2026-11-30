#!/usr/bin/env python3
"""Copy the GDCC fixture and make its AArch64 assembly COFF-compatible.

The original fixture is deliberately left untouched. This experiment changes
only the ELF-specific symbol directives in the AArch64 minicoro assembly. It
does not attempt a production port of Windows ARM64 coroutine switching.
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
from pathlib import Path
import shutil
import sys
import tempfile


HEADER = Path("include/gdcc/minicoro.h")
IMPLEMENTATION = Path("include/gdcc/minicoro.c")
ARCH_BEGIN = b"#elif defined(__aarch64__)\n"
ARCH_END = b"#endif /* ARCH */\n"


def replace_once(data: bytes, old: bytes, new: bytes, description: str) -> bytes:
    count = data.count(old)
    if count != 1:
        raise ValueError(f"expected exactly one {description}, found {count}")
    return data.replace(old, new, 1)


def patch_header(data: bytes) -> bytes:
    # Preserve the checkout's line endings and all bytes outside the matched
    # directives. Fail closed if the expected source moved or already changed.
    crlf = b"\r\n" in data
    lf = data.replace(b"\r\n", b"\n") if crlf else data
    if crlf and lf.replace(b"\n", b"\r\n") != data:
        raise ValueError("minicoro.h contains mixed line endings")
    if lf.count(ARCH_BEGIN) != 1 or lf.count(ARCH_END) != 1:
        raise ValueError("expected one AArch64 assembly branch and its architecture terminator")
    start = lf.index(ARCH_BEGIN)
    end = lf.index(ARCH_END, start)
    section = lf[start:end]

    # Original fixture source is probe-env c0d6386e5627e80b59360d3414071f8bfe31c40e.
    # COFF and ELF both use the undecorated C name on AArch64; Mach-O adds an
    # extra leading underscore. Keep those names and the assembly body exactly
    # as-is, but do not pass ELF-only symbol metadata to the COFF assembler.
    for symbol in (b"_mco_switch", b"_mco_wrap_main"):
        label = symbol.decode("ascii")
        original_decl = (
            b'#ifdef __APPLE__\n'
            b'  ".globl _' + symbol + b'\\n"\n'
            b'  "_' + symbol + b':\\n"\n'
            b'#else\n'
            b'  ".globl ' + symbol + b'\\n"\n'
            b'  ".type ' + symbol + b', %function\\n"\n'
            b'  ".hidden ' + symbol + b'\\n"\n'
            b'  "' + symbol + b':\\n"\n'
            b'#endif\n'
        )
        elf_directives = (
            b'  ".type ' + symbol + b', %function\\n"\n'
            b'  ".hidden ' + symbol + b'\\n"\n'
        )
        guarded_decl = original_decl.replace(
            elf_directives, b"#ifndef _WIN32\n" + elf_directives + b"#endif\n"
        )
        section = replace_once(section, original_decl, guarded_decl, f"{label} original declaration")
        original_size = (
            b'#ifndef __APPLE__\n'
            b'  ".size ' + symbol + b', .-' + symbol + b'\\n"\n'
            b'#endif\n'
        )
        guarded_size = original_size.replace(
            b"#ifndef __APPLE__\n", b"#if !defined(__APPLE__) && !defined(_WIN32)\n"
        )
        section = replace_once(section, original_size, guarded_size, f"{label} original size guard")

    patched = lf[:start] + section + lf[end:]
    return patched.replace(b"\n", b"\r\n") if crlf else patched


def prepare(fixture: Path, out: Path) -> None:
    fixture = fixture.resolve(strict=True)
    out = out.resolve()
    if not fixture.is_dir():
        raise ValueError(f"fixture is not a directory: {fixture}")
    if out == fixture or fixture in out.parents:
        raise ValueError("output must be outside the original fixture tree")
    if out.exists() or out.is_symlink():
        raise ValueError(f"output directory must not already exist: {out}")

    original = (fixture / HEADER).read_bytes()
    implementation = (fixture / IMPLEMENTATION).read_bytes().replace(b"\r\n", b"\n")
    if implementation.count(b"\n#define MCO_USE_ASM\n") != 1:
        raise ValueError("expected the original minicoro.c to force MCO_USE_ASM")
    if implementation.count(b"\n#define MCO_USE_VMEM_ALLOCATOR\n") != 1:
        raise ValueError("expected the original minicoro.c virtual-memory allocator configuration")
    patched = patch_header(original)
    if original == patched:
        raise ValueError("expected a real compatibility change")

    # Stage a new tree using copytree: no edits, links, or substitutions in
    # the checked-in fixture. Publish only after its single change is written.
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="gdcc-win-arm64-", dir=out.parent) as temp:
        stage = Path(temp) / "fixture"
        shutil.copytree(fixture, stage)
        (stage / HEADER).write_bytes(patched)
        if (stage / IMPLEMENTATION).read_bytes() != (fixture / IMPLEMENTATION).read_bytes():
            raise ValueError("minicoro.c changed during fixture copy")
        if (fixture / HEADER).read_bytes() != original:
            raise ValueError("original minicoro.h changed during fixture copy")
        if out.exists() or out.is_symlink():
            raise ValueError(f"output unexpectedly appeared during fixture copy: {out}")
        stage.rename(out)

    print(f"Prepared Windows ARM64 compatibility fixture: {out}")
    print(f"Original {HEADER}: SHA-256 {hashlib.sha256(original).hexdigest()}")
    print(f"Patched  {HEADER}: SHA-256 {hashlib.sha256(patched).hexdigest()}")
    print("Only AArch64 ELF-specific symbol directives are guarded against COFF; "
          "MCO_USE_ASM, runtime code, and the original fixture are unchanged.")
    diff = difflib.unified_diff(
        original.decode("utf-8").splitlines(keepends=True),
        patched.decode("utf-8").splitlines(keepends=True),
        fromfile=f"original/{HEADER.as_posix()}",
        tofile=f"win-arm64/{HEADER.as_posix()}",
    )
    sys.stdout.writelines(diff)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", "--fixture-root", dest="fixture", type=Path,
                        default=Path("fixture"), help="Original GDCC-generated fixture (default: fixture)")
    parser.add_argument("--out", required=True, type=Path, help="New copied fixture directory")
    args = parser.parse_args()
    prepare(args.fixture, args.out)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError) as exc:
        print(f"Windows ARM64 fixture preparation FAILED: {exc}", file=sys.stderr)
        raise SystemExit(1)
