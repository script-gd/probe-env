#!/usr/bin/env python3
"""Build just the patched LLVM Support objects, preserving the installed archives.

Linux-only validation shortcut, not a redistributable LLVM build. The versioned
apt LLVM/Clang/LLD static archives must be from one LLVM 20.1.8 installation.
Never combine the rebuilt Support archive with the shared libLLVM/clang-cpp:
LLVM's ELF shared library uses -Bsymbolic-functions, so interposition would not
reliably redirect calls originating inside libLLVM.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tarfile

VERSION = "20.1.8"
BASE_URL = f"https://github.com/llvm/llvm-project/releases/download/llvmorg-{VERSION}"
# SHA-256 digests from the upstream release asset metadata, pinned independently
# of the mirror or transport used to download the compressed source files.
SOURCES = {
    "llvm": "e1363888216b455184dbb8a74a347bf5612f56a3f982369e1cba6c7e0726cde1",
    "cmake": "3319203cfd1172bbac50f06fa68e318af84dcb5d65353310c0586354069d6634",
    "third-party": "9a4e452a8163732d417db067a89190fcda823cb3aa33199e834ac7c028923f4b",
}
PATCHES = ("0001-explicit-exit-only.patch", "0002-no-process-signal-hooks.patch")
TU_BY_PATH = {
    "llvm/lib/Support/CrashRecoveryContext.cpp": "CrashRecoveryContext.cpp",
    "llvm/lib/Support/Unix/Signals.inc": "Signals.cpp",
    "llvm/lib/Support/Windows/Signals.inc": "Signals.cpp",
    "llvm/lib/Support/Unix/Process.inc": "Process.cpp",
    "llvm/lib/Support/Windows/Process.inc": "Process.cpp",
}


def invoke(command: list[str | Path], *, cwd: Path | None = None,
           capture: bool = False) -> bytes:
    argv = [str(a) for a in command]
    print("+", shlex.join(argv), flush=True)
    result = subprocess.run(argv, cwd=cwd, check=True,
                            stdout=subprocess.PIPE if capture else None)
    return result.stdout or b""


def answer(command: list[str | Path], *, cwd: Path | None = None) -> str:
    result = invoke(command, cwd=cwd, capture=True).decode("utf-8").strip()
    print(result, flush=True)
    return result


def sha_file(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def sha_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def source_tree(out: Path) -> tuple[Path, list[dict]]:
    downloads = out / "downloads"
    downloads.mkdir()
    source = out / "source"
    source.mkdir()
    source_records = []
    for name, expected in SOURCES.items():
        archive = downloads / f"{name}-{VERSION}.src.tar.xz"
        url = f"{BASE_URL}/{archive.name}"
        invoke(["curl", "--fail", "--location", "--retry", "3",
                "--output", archive, url])
        actual = sha_file(archive)
        if actual != expected:
            raise RuntimeError(f"Source hash mismatch for {archive.name}: {actual} != {expected}")
        print(f"Verified {archive.name}: sha256={actual}", flush=True)
        with tarfile.open(archive, "r:xz") as tar:
            tar.extractall(source, filter="data")
        extracted = source / f"{name}-{VERSION}.src"
        if not extracted.is_dir():
            raise RuntimeError(f"Unexpected source layout: {extracted}")
        extracted.rename(source / name)
        source_records.append({"asset": archive.name, "url": url, "sha256": actual})
    return source, source_records


def patched_sources(source: Path) -> tuple[list[str], list[dict]]:
    # git apply is run with an independent git root, not the surrounding repo.
    invoke(["git", "init", "--quiet", source])
    units: set[str] = set()
    patch_records = []
    patch_root = Path(__file__).resolve().parent / "llvm-patches"
    for name in PATCHES:
        patch = patch_root / name
        text = patch.read_text(encoding="utf-8")
        changes = re.findall(r"^diff --git a/(\S+) b/(\S+)$", text, re.M)
        if not changes:
            raise RuntimeError(f"Patch contains no changed paths: {name}")
        paths: list[str] = []
        for old, new in changes:
            if old != new or old not in TU_BY_PATH:
                raise RuntimeError(f"Unknown patched path: {old} -> {new}; update TU map")
            units.add(TU_BY_PATH[old])
            paths.append(old)
        invoke(["git", "apply", "--check", patch], cwd=source)
        invoke(["git", "apply", patch], cwd=source)
        patch_records.append({"name": name, "sha256": sha_file(patch), "paths": paths})
    if units != {"CrashRecoveryContext.cpp", "Signals.cpp", "Process.cpp"}:
        raise RuntimeError(f"Unexpected Support translation-unit set: {sorted(units)}")
    return sorted(units), patch_records


def private_config_header(source: Path, out: Path, installed: Path,
                          clang: Path, clangxx: Path, assertions: bool,
                          has_rtti: bool) -> tuple[Path, str]:
    header = installed / "llvm/Config/config.h"
    if header.is_file():
        print(f"Using private config.h provided by the package: {header}", flush=True)
        return installed, "installed"
    # Upstream llvm/CMakeLists.txt excludes this private header at install.
    # Configure (do not build) with the same host, compiler and release tag.
    # Installed public/ABI headers remain first on the actual compile path.
    config = out / "config-only"
    invoke([
        "cmake", "-S", source / "llvm", "-B", config, "-G", "Ninja",
        "-DCMAKE_BUILD_TYPE=Release",
        f"-DCMAKE_C_COMPILER={clang}", f"-DCMAKE_CXX_COMPILER={clangxx}",
        "-DLLVM_TARGETS_TO_BUILD=X86;AArch64", "-DLLVM_ENABLE_PROJECTS=",
        "-DLLVM_ENABLE_RUNTIMES=", "-DLLVM_INCLUDE_TESTS=OFF",
        "-DLLVM_INCLUDE_BENCHMARKS=OFF", "-DLLVM_INCLUDE_EXAMPLES=OFF",
        "-DLLVM_INCLUDE_DOCS=OFF", "-DLLVM_BUILD_TOOLS=OFF",
        "-DLLVM_BUILD_UTILS=OFF", "-DLLVM_ENABLE_BINDINGS=OFF",
        "-DLLVM_ENABLE_LIBPFM=OFF", "-DLLVM_ENABLE_CURL=OFF",
        f"-DLLVM_ENABLE_ASSERTIONS={'ON' if assertions else 'OFF'}",
        f"-DLLVM_ENABLE_RTTI={'ON' if has_rtti else 'OFF'}",
    ])
    include = config / "include"
    if not (include / "llvm/Config/config.h").is_file():
        raise RuntimeError("Configure-only LLVM failed to generate private config.h")
    return include, "same-version configure-only"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--llvm-bin", type=Path, default=Path("/usr/lib/llvm-20/bin"))
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if sys.platform != "linux":
        raise RuntimeError("This patch validation build is Linux-only")
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    llvm_bin = args.llvm_bin.resolve()
    llvm_config = llvm_bin / "llvm-config"
    if answer([llvm_config, "--version"]) != VERSION:
        raise RuntimeError(f"Expected LLVM {VERSION} exactly")
    clang, clangxx, ar = (llvm_bin / p for p in ("clang", "clang++", "llvm-ar"))
    include = Path(answer([llvm_config, "--includedir"])).resolve(strict=True)
    libdir = Path(answer([llvm_config, "--libdir"])).resolve(strict=True)
    flags = shlex.split(answer([llvm_config, "--cxxflags"]))
    assertions = answer([llvm_config, "--assertion-mode"]).upper() == "ON"
    has_rtti = answer([llvm_config, "--has-rtti"]).upper() == "YES"
    archive = libdir / "libLLVMSupport.a"
    if not archive.is_file():
        raise RuntimeError(f"Missing static LLVM Support archive: {archive}")
    # Reject thin archives: relocating one would invalidate its external refs.
    with archive.open("rb") as handle:
        if handle.read(8) != b"!<arch>\n":
            raise RuntimeError(f"Expected a regular ar archive: {archive}")
    source, source_records = source_tree(out)
    units, patch_records = patched_sources(source)
    config_include, config_origin = private_config_header(source, out, include, clang,
                                                            clangxx, assertions, has_rtti)
    patched_archive = out / "libLLVMSupport.a"
    shutil.copy2(archive, patched_archive)
    members = answer([ar, "t", archive]).splitlines()
    objects = out / "objects"
    objects.mkdir()
    member_records = []
    for unit in units:
        # libLLVMSupport.a is built from CMake objects such as Signals.cpp.o.
        # Bind to the original member's exact basename; no duplicate provider.
        found = [member for member in members
                 if Path(member).name in (unit + ".o", unit + ".obj")]
        if len(found) != 1 or Path(found[0]).name != found[0]:
            raise RuntimeError(f"Cannot identify one original {unit} archive member: {found}")
        member = found[0]
        obj = objects / member
        old = sha_bytes(invoke([ar, "p", archive, member], capture=True))
        invoke([
            clangxx, *flags, "-std=c++17", "-fPIC", "-O2",
            "-UNDEBUG" if assertions else "-DNDEBUG",
            "-DLLVM_GDCC_EMBEDDED=1", f"-I{include}", f"-I{config_include}",
            "-c", source / "llvm/lib/Support" / unit, "-o", obj,
        ])
        new = sha_file(obj)
        if old == new:
            raise RuntimeError(f"Unexpected identical old and patched object for {member}")
        invoke([ar, "d", patched_archive, member])
        invoke([ar, "rcs", patched_archive, obj])
        extracted = sha_bytes(invoke([ar, "p", patched_archive, member], capture=True))
        if extracted != new:
            raise RuntimeError(f"Replaced {member} does not match compiled object")
        print(f"Patched archive verified: {member}: {old} -> {new}", flush=True)
        member_records.append({"translation_unit": unit, "member": member,
                               "original_sha256": old, "patched_sha256": new})
    patched_members = answer([ar, "t", patched_archive]).splitlines()
    if sorted(members) != sorted(patched_members):
        raise RuntimeError("Archive member set changed rather than replacing originals")
    metadata = {
        "llvm_version": VERSION,
        "llvm_bin": str(llvm_bin),
        "assertions": assertions,
        "rtti": has_rtti,
        "llvm_config_cxxflags": flags,
        "private_config_header_origin": config_origin,
        "private_config_header_sha256": sha_file(config_include / "llvm/Config/config.h"),
        "sources": source_records,
        "patches": patch_records,
        "archive_original": str(archive),
        "archive_original_sha256": sha_file(archive),
        "archive_patched": str(patched_archive),
        "archive_patched_sha256": sha_file(patched_archive),
        "replaced_members": member_records,
        "archive_member_count": len(members),
    }
    report = out / "metadata.json"
    report.write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(metadata, indent=2), flush=True)
    print(f"Patched LLVM Support archive ready: {patched_archive}", flush=True)


if __name__ == "__main__":
    main()
