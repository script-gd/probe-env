#!/usr/bin/env python3
"""Obtain pinned, native Windows clang-cl/LLD bootstrap tools.

The source being compiled is still LLVM 20.1.8. Current VS2026 MSVC STL
requires Clang >=22, so use LLVM 22.1.8 for *build tools only*. Never link
any of the bootstrap LLVM archives. Source TableGen is compiled anew.
The ordinary setup_matrix_tools.py obtains LLVM 20.1.8 separately
for the reference toolchain after this build.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "probe-zig-clang"))
from setup_matrix_tools import fetch, host_check, native_binary, ensure, command  # noqa: E402

VERSION = "22.1.8"
URL = f"https://github.com/llvm/llvm-project/releases/download/llvmorg-{VERSION}"
# The asset sizes and SHA-256 checksums are from the official release metadata.
ASSETS = {
    "windows-x64": (
        "LLVM-22.1.8-win64.exe", 455545840,
        "16e5709785fef73c854646241c4a92c5cd574318d1b33c63330dd7721903e55c",
    ),
    "windows-arm64": (
        "LLVM-22.1.8-woa64.exe", 389159445,
        "76f44ef1ba6eeb5a65904e9500f042f588fade49952778ce48f0374daa934396",
    ),
}
# Developer archive fallback only if the official installer lacks one of
# the tools used by CMake/Ninja and measurement. Neither archive is linked.
DEV_ASSETS = {
    "windows-x64": (
        "clang+llvm-22.1.8-x86_64-pc-windows-msvc.tar.xz", 862053924,
        "d96c2cc1736f4eb7fa43cb9bbdf56d93551a9ae0a9aadb9c99c3c3b2b712a234",
    ),
    "windows-arm64": (
        "clang+llvm-22.1.8-aarch64-pc-windows-msvc.tar.xz", 737955068,
        "de718c58ebbc5f61d58c17b90457fcf42983bc2c4a4aba3e010d108713bfd7f1",
    ),
}
REQUIRED = (
    "clang", "clang-cl", "lld-link", "llvm-lib", "llvm-strip",
    "llvm-nm", "llvm-readobj", "llvm-ar", "llvm-ranlib",
)


def run(argv: list[str | Path], timeout: int = 600) -> None:
    argv_s = [str(x) for x in argv]
    print("+", subprocess.list2cmdline(argv_s), flush=True)
    subprocess.run(argv_s, check=True, timeout=timeout)


def verify(bin_dir: Path, host: str) -> dict:
    versions = {}
    for name in REQUIRED:
        tool = bin_dir / (name + ".exe")
        ensure(tool.is_file(), f"Missing native bootstrap tool: {tool}")
        native_binary(tool, host)
        if name in ("clang", "clang-cl", "lld-link", "llvm-ar", "llvm-readobj", "llvm-strip"):
            text = command([str(tool), "--version"])
            ensure(re.search(rf"\b{re.escape(VERSION)}\b", text) is not None,
                   f"Unexpected bootstrap version for {tool}: {text}")
            versions[name] = text.splitlines()[0]
    resource = Path(command([str(bin_dir / "clang.exe"), "-print-resource-dir"]))
    ensure((resource / "include" / "stddef.h").is_file(),
           f"Missing Clang bootstrap resource headers: {resource}")
    return {"host": host, "bin": str(bin_dir), "versions": versions,
            "resource_dir": str(resource)}


def installer_bin(work: Path, host: str) -> tuple[Path, dict]:
    name, size, checksum = ASSETS[host]
    installer = work / name
    fetch(f"{URL}/{name}", installer, checksum)
    ensure(installer.stat().st_size == size, f"Unexpected installer byte count: {installer}")
    stage = work / "installer"
    # Prefer extraction rather than a system-wide installer or PATH change.
    seven_zip = next((p for p in [shutil.which("7z.exe"), shutil.which("7z"),
                                  shutil.which("7zz.exe"),
                                  str(Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "7-Zip/7z.exe")]
                      if p and Path(p).is_file()), None)
    if seven_zip is not None:
        try:
            stage.mkdir(parents=True)
            run([seven_zip, "x", installer, f"-o{stage}", "-y"], timeout=1200)
            for candidate in dict.fromkeys([stage / "bin", *(p.parent for p in stage.rglob("clang.exe"))]):
                if candidate.is_dir():
                    try:
                        metadata = verify(candidate, host)
                        installer.unlink()
                        return candidate, {**metadata, "asset": name, "asset_sha256": checksum,
                                           "asset_bytes": size, "install_method": "7-Zip"}
                    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
                        print(f"Rejecting extracted candidate {candidate}: {exc}", flush=True)
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            print(f"Installer extraction failed: {exc}", flush=True)
    if stage.exists():
        shutil.rmtree(stage)
    # Same official, already verified NSIS installer; isolated destination
    # on the disposable Actions runner. NSIS /D must be last (no whitespace).
    stage.mkdir(parents=True)
    try:
        ensure(not any(c.isspace() for c in str(stage)), "NSIS destination must not contain whitespace")
        run([installer, "/S", f"/D={stage}"], timeout=1200)
        metadata = verify(stage / "bin", host)
        installer.unlink()
        return stage / "bin", {**metadata, "asset": name, "asset_sha256": checksum,
                               "asset_bytes": size, "install_method": "local NSIS"}
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        # Clear disposable files, then fall back on the pinned developer
        # distribution if the tool-only installer is incomplete.
        print(f"Verified tool-only distribution incomplete: {exc}", flush=True)
        installer.unlink(missing_ok=True)
        if stage.exists():
            shutil.rmtree(stage)
        return developer_bin(work, host)


def developer_bin(work: Path, host: str) -> tuple[Path, dict]:
    from urllib.parse import quote
    name, size, checksum = DEV_ASSETS[host]
    archive = work / name
    fetch(f"{URL}/{quote(name)}", archive, checksum)
    ensure(archive.stat().st_size == size, f"Unexpected developer archive byte count: {archive}")
    stage = work / "developer"
    stage.mkdir(parents=True)
    tar = shutil.which("tar.exe")
    ensure(tar is not None, "Native tar is required to extract the official developer archive")
    # Avoid Python's xz/tar materialization of a multi-GiB archive on Windows.
    run([tar, "-xf", archive, "-C", stage, "--strip-components=1"], timeout=1800)
    metadata = verify(stage / "bin", host)
    archive.unlink()
    # Toolchain headers/archives from v22 are never used; only the tools and
    # their own Clang resource headers are retained on the disposable runner.
    for path in (stage / "include", stage / "lib"):
        if path.is_dir():
            if path.name == "lib":
                for child in path.iterdir():
                    if child.name != "clang":
                        shutil.rmtree(child) if child.is_dir() else child.unlink()
            else:
                shutil.rmtree(path)
    return stage / "bin", {**metadata, "asset": name, "asset_sha256": checksum,
                           "asset_bytes": size, "install_method": "developer tar"}


def smoke(bin_dir: Path, host: str, work: Path) -> dict:
    if not os.environ.get("VCToolsInstallDir") or not os.environ.get("LIB"):
        raise RuntimeError("Native Visual Studio command environment is required (MSVC CRT and STL)")
    source = work / "bootstrap-smoke.cpp"
    source.write_text(
        "#include <vector>\n#include <string>\n"
        "int main() { const std::vector<std::string> v = { \"native ThinLTO\" };"
        " return v.size() == 1 ? 0 : 1; }\n", encoding="utf-8")
    obj, exe = work / "bootstrap-smoke.obj", work / "bootstrap-smoke.exe"
    compile_argv = [bin_dir / "clang-cl.exe", "/nologo", "/c", "/std:c++17", "/MT",
                    "/EHsc", "/DNDEBUG", "/clang:-Os", "-flto=thin",
                    str(source), f"/Fo{obj}"]
    run(compile_argv)
    ensure(obj.read_bytes()[:4] in (b"BC\xc0\xde", b"\xde\xc0\x17\x0b"),
           "Expected the smoke translation unit to be LLVM bitcode")
    run([bin_dir / "lld-link.exe", "/nologo", "/subsystem:console",
         "/opt:ref", "/opt:icf", "/opt:lldltojobs=2", f"/out:{exe}", obj])
    native_binary(exe, host)
    run([exe], timeout=30)
    info = {"status": "passed", "optimization": "-Os", "lto": "Thin",
            "compile": [str(x) for x in compile_argv],
            "VCToolsInstallDir": os.environ.get("VCToolsInstallDir"),
            "WindowsSdkDir": os.environ.get("WindowsSdkDir")}
    source.unlink()
    obj.unlink()
    exe.unlink()
    return info


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--host", choices=ASSETS, required=True)
    p.add_argument("--work", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    a = p.parse_args()
    host_check(a.host)
    work = a.work.resolve()
    work.mkdir(parents=True, exist_ok=False)
    print("Native host:", platform.platform(), platform.machine(),
          "free disk bytes:", shutil.disk_usage(work).free, flush=True)
    bin_dir, metadata = installer_bin(work, a.host)
    metadata["smoke"] = smoke(bin_dir, a.host, work)
    metadata["note"] = "LLVM 22.1.8 bootstrap only; embedded source remains 20.1.8"
    out = a.out.resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    # In GitHub Actions these values are consumed by subsequent steps.
    if environment := os.environ.get("GITHUB_ENV"):
        with open(environment, "a", encoding="utf-8") as f:
            f.write(f"LLVM_BUILD_BIN={bin_dir}\n")
    if path := os.environ.get("GITHUB_PATH"):
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{bin_dir}\n")
    print(json.dumps(metadata, indent=2), flush=True)


if __name__ == "__main__":
    main()
