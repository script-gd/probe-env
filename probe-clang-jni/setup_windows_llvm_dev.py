#!/usr/bin/env python3
"""Install the *development* (not toolchain-only installer) Windows LLVM SDK.

Official archive digests and byte sizes come from the llvmorg-20.1.8 GitHub
release assets. Native binaries and the C++/LLD development layout are checked.
"""
from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "probe-zig-clang"))
from setup_matrix_tools import (  # noqa: E402
    LLVM_RELEASE, LLVM_VERSION, command, ensure, fetch, host_check,
    inspect_llvm, native_binary, version,
)

ASSETS = {
    "windows-x64": (
        "clang+llvm-20.1.8-x86_64-pc-windows-msvc.tar.xz",
        939541912,
        "f229769f11d6a6edc8ada599c0cda964b7dee6ab1a08c6cf9dd7f513e85b107f",
    ),
    "windows-arm64": (
        "clang+llvm-20.1.8-aarch64-pc-windows-msvc.tar.xz",
        900685980,
        "0df3e81e8fe26370dd2b60b9e009d81cd130d3fdc41b257434aa663c5d9f0c13",
    ),
}

REQUIRED = (
    "include/llvm/IR/LLVMContext.h",
    "include/clang/Frontend/CompilerInstance.h",
    "include/lld/Common/Driver.h",
    "lib/cmake/llvm/LLVMConfig.cmake",
    "lib/cmake/clang/ClangConfig.cmake",
    "lib/cmake/lld/LLDConfig.cmake",
    "lib/LLVMSupport.lib",
    "lib/LLVMCore.lib",
    "lib/LLVMX86CodeGen.lib",
    "lib/LLVMAArch64CodeGen.lib",
    "lib/clangFrontend.lib",
    "lib/clangDriver.lib",
    "lib/clangCodeGen.lib",
    "lib/lldCommon.lib",
    "lib/lldELF.lib",
    "lib/lldCOFF.lib",
    "lib/lldMinGW.lib",
    "lib/lldMachO.lib",
    "bin/llvm-config.exe",
    "bin/clang-cl.exe",
    "bin/lld-link.exe",
    "bin/llvm-lib.exe",
)


def relocate_dia_sdk(root: Path, host: str) -> list[dict]:
    """Relocate the official SDK's non-relocatable Visual Studio DIA path.

    LLVM 20.1.8's x64 exports retain the release builder's VS2019 location.
    Use only the active installed VS's real native-architecture library;
    do not change any LLVM archives or fabricate a missing dependency.
    """
    pattern = re.compile(
        r'(?i)[A-Z]:[/\\]+[^;"\r\n]*?[/\\]+DIA SDK[/\\]+lib'
        r'[/\\]+(?:amd64|x64|arm64|aarch64|x86|win32)[/\\]+diaguids\.lib'
    )
    arch = host.split("-")[-1]
    paths = ("amd64", "x64") if arch == "x64" else ("arm64", "aarch64")
    expected_machine = "IMAGE_FILE_MACHINE_AMD64" if arch == "x64" else "IMAGE_FILE_MACHINE_ARM64"
    replacements = []
    sdk_root = Path(os.environ["VSINSTALLDIR"]) / "DIA SDK" / "lib" if os.environ.get("VSINSTALLDIR") else None
    selected = None

    def replace(match: re.Match, cmake: Path) -> str:
        nonlocal selected
        old = match.group()
        if Path(old).is_file():
            return old
        if selected is None:
            ensure(sdk_root is not None, f"MSVC environment required to relocate missing DIA SDK path {old}")
            for part in paths:
                candidate = sdk_root / part / "diaguids.lib"
                if candidate.is_file():
                    selected = candidate.resolve()
                    break
            ensure(selected is not None, f"Native {arch} diaguids.lib not found under {sdk_root}")
            report = command([str(root / "bin" / "llvm-readobj.exe"), "--file-headers", str(selected)])
            machines = set(re.findall(r"Machine:\s+(IMAGE_FILE_MACHINE_[A-Z0-9]+)", report))
            # Visual Studio 2026's ARM64 DIA archive contains native ARM64
            # and ARM64EC-compatible members. Require a native member and
            # reject unrelated architectures, while allowing that hybrid.
            allowed_machines = {expected_machine}
            if arch == "arm64":
                allowed_machines.add("IMAGE_FILE_MACHINE_ARM64EC")
            ensure(expected_machine in machines and machines <= allowed_machines,
                   f"DIA SDK archive machine mismatch: {selected}: {machines}")
        new = selected.as_posix()
        replacements.append({"cmake": str(cmake.relative_to(root)), "old": old, "new": new})
        print(f"Relocating DIA dependency in {cmake.name}: {old} -> {new}", flush=True)
        return new

    for cmake in (root / "lib" / "cmake").rglob("*.cmake"):
        original = cmake.read_text(encoding="utf-8")
        updated = pattern.sub(lambda m: replace(m, cmake), original)
        if original != updated:
            cmake.write_text(updated, encoding="utf-8")
    return replacements


def validate(root: Path, host: str) -> dict:
    missing = [name for name in REQUIRED if not (root / name).is_file()]
    ensure(not missing, f"LLVM developer archive missing required files: {missing}")
    clang, readobj, versions = inspect_llvm(root / "bin", host)
    for name in ("llvm-config", "clang-cl", "lld-link", "llvm-lib"):
        native_binary(root / "bin" / (name + ".exe"), host)
    config = root / "bin" / "llvm-config.exe"
    config_version = command([str(config), "--version"])
    ensure(config_version == LLVM_VERSION, f"wrong llvm-config version: {config_version}")
    version(command([str(root / "bin" / "clang-cl.exe"), "--version"]), "clang-cl")
    targets = command([str(config), "--targets-built"]).split()
    ensure("X86" in targets and "AArch64" in targets, f"missing targets: {targets}")
    java_home = Path(os.environ["JAVA_HOME"]) if os.environ.get("JAVA_HOME") else None
    java_version = None
    if java_home is not None:
        java = java_home / "bin" / "java.exe"
        javac = java_home / "bin" / "javac.exe"
        native_binary(java, host)
        native_binary(javac, host)
        java_version = command([str(java), "-version"])
        print(f"Verified native JDK: {java_version}", flush=True)
    info = {
        "host": host,
        "java_version": java_version,
        "root": str(root),
        "clang": str(clang),
        "llvm_readobj": str(readobj),
        "versions": versions,
        "targets_built": targets,
        "llvm_config_system_libs": command([str(config), "--system-libs"]),
        "llvm_config_shared_mode": command([str(config), "--shared-mode"]),
        "required_files": {name: (root / name).stat().st_size for name in REQUIRED},
        "free_disk_bytes": shutil.disk_usage(root).free,
    }
    return info


def unpack(archive: Path, install: Path, stem: str) -> None:
    # Windows' native bsdtar directly decompresses xz; avoid creating a second,
    # multi-GiB uncompressed tar. Pin/verify SHA-256 before invoking it.
    ensure(not install.exists(), f"install directory already exists: {install}")
    stage = install.with_name(install.name + "-extracting")
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True)
    try:
        tar_exe = shutil.which("tar.exe")
        if tar_exe:
            cmd = [tar_exe, "-xf", str(archive), "-C", str(stage), "--strip-components=1"]
            print("+", subprocess.list2cmdline(cmd), flush=True)
            result = subprocess.run(cmd, timeout=1200, check=False)
            if result.returncode != 0 or not (stage / "bin" / "clang.exe").is_file():
                print(f"Native tar did not produce the expected tree ({result.returncode}), using Python tarfile", flush=True)
                shutil.rmtree(stage)
                stage.mkdir()
        if not (stage / "bin" / "clang.exe").is_file():
            # Fallback: Python's data filter rejects traversal, device files,
            # and symlinks escaping the extraction directory.
            with tarfile.open(archive, "r:xz") as tar:
                tar.extractall(stage, filter="data")
            inner = stage / stem
            ensure(inner.is_dir(), f"unexpected LLVM archive layout under {stage}")
            inner.rename(install)
            shutil.rmtree(stage)
        else:
            stage.rename(install)
    finally:
        if stage.exists():
            shutil.rmtree(stage)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", choices=ASSETS, required=True)
    parser.add_argument("--work", type=Path, default=Path("llvm-dev-download"))
    parser.add_argument("--install", type=Path, default=Path("llvm-dev"))
    parser.add_argument("--out", type=Path, default=Path("windows-llvm-dev.json"))
    args = parser.parse_args()
    host_check(args.host)
    work = args.work.resolve()
    work.mkdir(parents=True, exist_ok=True)
    root = args.install.resolve()
    filename, size, digest = ASSETS[args.host]
    if not root.exists():
        archive = work / filename
        print("Free disk before archive:", shutil.disk_usage(work).free, flush=True)
        fetch(f"{LLVM_RELEASE}/{quote(filename)}", archive, digest)
        ensure(archive.stat().st_size == size, "unexpected official archive byte count")
        unpack(archive, root, filename.removesuffix(".tar.xz"))
        # The installed SDK is validated next; retain space for six target
        # resource pack extractions instead of retaining a redundant archive.
        archive.unlink()
    metadata = validate(root, args.host)
    metadata["relocated_dia_sdk"] = relocate_dia_sdk(root, args.host)
    metadata.update({"asset": filename, "asset_sha256": digest, "asset_size": size})
    args.out.write_text(json.dumps(metadata, indent=2), encoding="utf-8")
    print(json.dumps(metadata, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
