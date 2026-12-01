#!/usr/bin/env python3
"""Build a single controlled LLVM/Clang/LLD 20.1.8 size-matrix variant.

The final JNI library is the only requested build target. LLVM, Clang and
LLD are built together from the same pinned source release; no installed
native static archives participate in the link. The installed LLVM 20.1.8
tools are only the bootstrap compiler/linker and (if complete) TableGen.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import time

from build_patched_support import VERSION, BASE_URL, invoke, answer, sha_file, patched_sources
from measure_source_size import build_flags


SOURCE_ASSET = f"llvm-project-{VERSION}.src.tar.xz"
SOURCE_SHA256 = "6898f963c8e938981e6c4a302e83ec5beb4630147c7311183cf61069af16333d"
PROJECT = Path(__file__).resolve().parent / "source-size"


def save(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def fetch_source(work: Path) -> tuple[Path, dict]:
    archive = work / SOURCE_ASSET
    url = f"{BASE_URL}/{SOURCE_ASSET}"
    invoke(["curl", "--fail", "--location", "--retry", "3", "--output", archive, url])
    actual = sha_file(archive)
    if actual != SOURCE_SHA256:
        raise RuntimeError(f"Source hash mismatch: {actual} != {SOURCE_SHA256}")
    print(f"Verified {SOURCE_ASSET} SHA-256 {actual}", flush=True)
    unpack = work / "source"
    unpack.mkdir()
    with tarfile.open(archive, "r:xz") as tar:
        tar.extractall(unpack, filter="data")
    roots = [p for p in unpack.iterdir() if p.is_dir() and
             all((p / part / "CMakeLists.txt").is_file() for part in ("llvm", "clang", "lld"))]
    if len(roots) != 1 or not (roots[0] / "libunwind/include").is_dir():
        raise RuntimeError(f"Unexpected monorepo layout: {roots}")
    return roots[0], {"asset": SOURCE_ASSET, "url": url, "sha256": actual, "bytes": archive.stat().st_size}


def disk_info(path: Path) -> dict:
    d = shutil.disk_usage(path)
    return {"total_bytes": d.total, "used_bytes": d.used, "free_bytes": d.free}


def link_command(build: Path, opt: str, lto: str) -> str:
    # Ninja expands the graph to commands even for an unbuilt target.
    commands = invoke(["ninja", "-C", build, "-t", "commands", "gdcc_jni_probe"], capture=True)
    lines = commands.decode("utf-8", errors="replace").splitlines()
    links = []
    for line in lines:
        if "libgdcc_jni_probe.so" not in line:
            continue
        tokens = shlex.split(line)
        if any(a == "-o" and i + 1 < len(tokens) and
               Path(tokens[i + 1]).name == "libgdcc_jni_probe.so" for i, a in enumerate(tokens)):
            links.append((line, tokens))
    if len(links) != 1:
        raise RuntimeError(f"Expected one actual JNI linker command, got {len(links)}")
    line, tokens = links[0]
    opts = [s for s in tokens if re.fullmatch(r"-O(?:[0-3]|s|z|g|fast)?", s)]
    ltos = [s for s in tokens if s == "-fno-lto" or s.startswith("-flto")]
    if not opts or opts[-1] != "-" + opt:
        raise RuntimeError(f"JNI link effective optimization was {opts}, expected -{opt}")
    if lto == "thin" and (not ltos or ltos[-1] != "-flto=thin"):
        raise RuntimeError(f"JNI link did not use ThinLTO: {ltos}")
    if lto == "none" and ltos and ltos[-1] != "-fno-lto":
        raise RuntimeError(f"JNI link unexpectedly used LTO: {ltos}")
    for expected in ("libclangDriver.a", "libclangFrontend.a", "libclangCodeGen.a",
                     "libLLVMSupport.a", "liblldELF.a", "liblldCOFF.a",
                     "liblldMinGW.a", "liblldMachO.a"):
        if not any(Path(s).name == expected for s in tokens):
            raise RuntimeError(f"JNI link command missing {expected}")
    if not any("--version-script=" in s for s in tokens):
        raise RuntimeError("JNI link missing the local-symbol export rule")
    return line


def object_evidence(build: Path, verified: dict, lto: str) -> dict:
    # Verify the actual compiled files, not only the planned compiler flags.
    # Raw bitcode begins with BC c0 de; an LLVM bitcode container can also
    # have the wrapper magic below. Non-LTO objects must be native ELF.
    entries = json.loads((build / "compile_commands.json").read_text())
    result = {}
    for key, flags in verified.items():
        candidates = [e for e in entries if e["file"] == flags["source"]]
        if len(candidates) != 1:
            raise RuntimeError(f"Could not locate actual object for {key}")
        entry = candidates[0]
        argv = flags["argv"]
        output = entry.get("output") or argv[argv.index("-o") + 1]
        path = Path(entry["directory"]) / output
        with path.open("rb") as f:
            magic = f.read(4)
        actual = ("ELF" if magic == b"\x7fELF" else
                  "LLVM bitcode" if magic in (b"BC\xc0\xde", b"\xde\xc0\x17\x0b") else "unknown")
        expected = "LLVM bitcode" if lto == "thin" else "ELF"
        if actual != expected:
            raise RuntimeError(f"{key}: expected {expected} object, got {actual} ({magic.hex()})")
        result[key] = {"file": str(path.relative_to(build)), "format": actual, "bytes": path.stat().st_size}
    return result


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--opt", choices=("O3", "Os", "Oz"), required=True)
    ap.add_argument("--lto", choices=("none", "thin"), required=True)
    ap.add_argument("--llvm-bin", type=Path, required=True)
    ap.add_argument("--work", type=Path, required=True)
    ap.add_argument("--jobs", type=int, default=min(os.cpu_count() or 1, 4))
    ap.add_argument("--thinlto-jobs", type=int, default=2)
    args = ap.parse_args()
    if platform.system() != "Linux" or platform.machine() not in ("x86_64", "amd64"):
        raise RuntimeError("The controlled size matrix is Linux x86-64 only")
    if args.jobs < 1 or args.thinlto_jobs < 1:
        raise ValueError("Parallel job counts must be positive")
    work = args.work.resolve()
    work.mkdir(parents=True, exist_ok=False)
    build = work / "build"
    toolbin = args.llvm_bin.resolve(strict=True)
    compiler, compilerxx = toolbin / "clang", toolbin / "clang++"
    linker, ar, ranlib, nm = (toolbin / name for name in ("ld.lld", "llvm-ar", "llvm-ranlib", "llvm-nm"))
    clang_version = answer([compiler, "--version"])
    lld_version = answer([linker, "--version"])
    if not re.search(rf"\bclang version {re.escape(VERSION)}\b", clang_version) or \
            not re.search(rf"\bLLD {re.escape(VERSION)}\b", lld_version):
        raise RuntimeError(f"Bootstrap compiler and linker must be LLVM {VERSION} exactly")
    for tool in (compilerxx, ar, ranlib, nm):
        if not tool.is_file():
            raise RuntimeError(f"Missing bootstrap tool: {tool}")
    metadata_path = work / "metadata.json"
    metadata = {
        "status": "started",
        "host": "linux-x64", "llvm_version": VERSION, "opt": args.opt, "lto": args.lto,
        "jobs": args.jobs, "thinlto_jobs": args.thinlto_jobs if args.lto == "thin" else None,
        "bootstrap_clang": clang_version, "bootstrap_lld": lld_version,
        "disk_initial": disk_info(work),
    }
    start = time.monotonic()
    save(metadata_path, metadata)
    try:
        source, source_record = fetch_source(work)
        units, patches = patched_sources(source)
        metadata.update(source=source_record, patched_units=units, patches=patches,
                        source_preparation_seconds=time.monotonic() - start)
        save(metadata_path, metadata)

        opt_flags = f"-{args.opt} -DNDEBUG"
        cmake = [
            "cmake", "-S", source / "llvm", "-B", build, "-G", "Ninja",
            "-DCMAKE_BUILD_TYPE=Release",
            f"-DCMAKE_C_FLAGS_RELEASE={opt_flags}",
            f"-DCMAKE_CXX_FLAGS_RELEASE={opt_flags}",
            "-DCMAKE_C_FLAGS=-DLLVM_GDCC_EMBEDDED=1",
            "-DCMAKE_CXX_FLAGS=-DLLVM_GDCC_EMBEDDED=1",
            f"-DCMAKE_C_COMPILER={compiler}", f"-DCMAKE_CXX_COMPILER={compilerxx}",
            f"-DCMAKE_LINKER={linker}", f"-DCMAKE_AR={ar}", f"-DCMAKE_RANLIB={ranlib}",
            f"-DCMAKE_NM={nm}", "-DCMAKE_EXPORT_COMPILE_COMMANDS=ON",
            "-DLLVM_ENABLE_PROJECTS=clang;lld",
            "-DLLVM_EXTERNAL_PROJECTS=gdcc_jni",
            f"-DLLVM_EXTERNAL_GDCC_JNI_SOURCE_DIR={PROJECT}",
            "-DLLVM_TARGETS_TO_BUILD=X86;AArch64",
            "-DLLVM_EXPERIMENTAL_TARGETS_TO_BUILD=",
            "-DLLVM_ENABLE_RUNTIMES=",
            "-DLLVM_ENABLE_PIC=ON", "-DCMAKE_POSITION_INDEPENDENT_CODE=ON",
            "-DBUILD_SHARED_LIBS=OFF",
            "-DLLVM_BUILD_LLVM_DYLIB=OFF", "-DLLVM_LINK_LLVM_DYLIB=OFF",
            "-DCLANG_LINK_CLANG_DYLIB=OFF",
            "-DLLVM_ENABLE_ASSERTIONS=OFF", "-DLLVM_ENABLE_DUMP=OFF",
            "-DLLVM_ENABLE_RTTI=OFF", "-DLLVM_ENABLE_EH=OFF",
            "-DLLVM_ENABLE_UNWIND_TABLES=ON",
            "-DLLVM_ENABLE_PLUGINS=OFF", "-DLLVM_EXPORT_SYMBOLS_FOR_PLUGINS=OFF",
            "-DLLVM_ENABLE_THREADS=ON",
            "-DLLVM_ENABLE_ZLIB=FORCE_ON", "-DLLVM_ENABLE_ZSTD=FORCE_ON",
            "-DLLVM_ENABLE_LIBXML2=FORCE_ON", "-DLLVM_ENABLE_LIBEDIT=ON",
            "-DLLVM_ENABLE_FFI=OFF", "-DLLVM_ENABLE_CURL=OFF",
            "-DLLVM_ENABLE_LIBPFM=OFF", "-DLLVM_ENABLE_Z3_SOLVER=OFF",
            "-DLLVM_INCLUDE_TESTS=OFF", "-DLLVM_INCLUDE_BENCHMARKS=OFF",
            "-DLLVM_INCLUDE_EXAMPLES=OFF", "-DLLVM_INCLUDE_DOCS=OFF",
            "-DLLVM_INCLUDE_TOOLS=ON", "-DLLVM_BUILD_TOOLS=OFF",
            "-DCLANG_BUILD_TOOLS=OFF", "-DLLD_BUILD_TOOLS=OFF",
            "-DLLVM_BUILD_UTILS=OFF", "-DLLVM_ENABLE_BINDINGS=OFF",
            "-DLLVM_PARALLEL_LINK_JOBS=1", "-DLLVM_USE_LINKER=lld",
            f"-DLLVM_ENABLE_LTO={'Thin' if args.lto == 'thin' else 'OFF'}",
            "-DLLVM_ENABLE_FATLTO=OFF",
        ]
        # TableGen output is a build input, not part of the measured native
        # library. Use complete matching installed native tools if available,
        # or build all necessary TableGen tools from this pinned source.
        native_tablegens = ("llvm-tblgen", "llvm-min-tblgen", "clang-tblgen")
        if all((toolbin / name).is_file() for name in native_tablegens):
            cmake.append(f"-DLLVM_NATIVE_TOOL_DIR={toolbin}")
            metadata["tablegen"] = "matching installed native tools"
        else:
            metadata["tablegen"] = "built from pinned source"
        # CMake's initial compiler test runs before LLVM_USE_LINKER takes
        # effect. CMAKE_LINKER by itself does not change clang's driver linker,
        # and BFD rejects the LLD-specific ThinLTO switches. Pin the driver
        # link selection from the first configure-time test in every variant.
        link_flags = f"-fuse-ld={linker}"
        if args.lto == "thin":
            link_flags += (f" -Wl,--thinlto-jobs={args.thinlto_jobs} "
                           "-Wl,--thinlto-cache-policy=cache_size_bytes=1g")
        cmake.extend([f"-DCMAKE_SHARED_LINKER_FLAGS={link_flags}",
                      f"-DCMAKE_EXE_LINKER_FLAGS={link_flags}"])
        metadata["cmake_argv"] = list(map(str, cmake))
        save(metadata_path, metadata)

        configure_start = time.monotonic()
        invoke(cmake)
        verified = build_flags(build, args.opt, args.lto)
        save(work / "compile-flags.json", verified)
        link = link_command(build, args.opt, args.lto)
        (work / "jni-link-command.txt").write_text(link + "\n", encoding="utf-8")
        metadata.update(status="configured", configure_seconds=time.monotonic() - configure_start,
                        compile_flags_verified=True, final_link_flags_verified=True,
                        disk_after_configure=disk_info(work))
        save(metadata_path, metadata)

        build_start = time.monotonic()
        # No ninja all, no installation: only the requisite source libraries,
        # generated headers, and their final JNI shared library.
        invoke(["cmake", "--build", build, "--target", "gdcc_jni_probe",
                "--parallel", str(args.jobs)])
        library = build / "lib/libgdcc_jni_probe.so"
        if not library.is_file() or not (build / "jni-link.map").is_file():
            raise RuntimeError("Source-built JNI library or its link map is missing")
        objects = object_evidence(build, verified, args.lto)
        save(work / "object-formats.json", objects)
        metadata.update(status="built", build_seconds=time.monotonic() - build_start,
                        total_seconds=time.monotonic() - start,
                        native_lib=str(library), bytes=library.stat().st_size,
                        sha256=sha_file(library), actual_objects_verified=True,
                        disk_after_build=disk_info(work))
        save(metadata_path, metadata)
        print(json.dumps(metadata, indent=2, ensure_ascii=False), flush=True)
    except BaseException as error:
        metadata.update(status="failed", failure=str(error),
                        total_seconds=time.monotonic() - start, disk_at_failure=disk_info(work))
        save(metadata_path, metadata)
        raise


if __name__ == "__main__":
    main()
