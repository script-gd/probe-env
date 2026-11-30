#!/usr/bin/env python3
"""Native Windows LLVM 20.1.8 Support archive patch validation.

Use the pinned, complete release SDK installed by setup_windows_llvm_dev.py.
Do not rebuild LLVM, change the installed SDK, or interpose a shared LLVM.
Build only the three affected TUs with the runner's MSVC compiler and replace
their members in a copied COFF archive. Verify all untouched object payloads.
"""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tarfile

from build_patched_support import (
    BASE_URL, PATCHES, SOURCES, TU_BY_PATH, VERSION, answer, invoke, sha_bytes, sha_file,
)

EXPECTED_UNITS = ("CrashRecoveryContext.cpp", "Process.cpp", "Signals.cpp")
MACHINES = {"x64": 0x8664, "arm64": 0xAA64}


@dataclass(frozen=True)
class ArchiveMember:
    name: str
    sha256: str
    size: int
    machine: int

    @property
    def basename(self) -> str:
        return self.name.replace("\\", "/").rsplit("/", 1)[-1]

    def identity(self) -> tuple[str, str]:
        return (self.name.replace("\\", "/").casefold(), self.sha256)


def checked_binary(path: Path, machine: int) -> None:
    with path.open("rb") as f:
        head = f.read(64)
        if len(head) < 64 or not head.startswith(b"MZ"):
            raise RuntimeError(f"{path}: not a PE executable")
        f.seek(struct.unpack_from("<I", head, 60)[0])
        pe = f.read(6)
        if pe[:4] != b"PE\0\0" or len(pe) != 6:
            raise RuntimeError(f"{path}: invalid PE header")
        actual = struct.unpack_from("<H", pe, 4)[0]
        if actual != machine:
            raise RuntimeError(f"{path}: machine {actual:#x} != {machine:#x}")


def object_machine(payload: bytes) -> int:
    if len(payload) < 20:
        raise RuntimeError("Truncated COFF object member")
    # Anonymous bigobj headers, and COFF import-object headers, begin with
    # (Sig1=0, Sig2=0xFFFF, Version, Machine). Ordinary COFF begins with Machine.
    offset = 6 if payload[:4] == b"\0\0\xff\xff" else 0
    return struct.unpack_from("<H", payload, offset)[0]


def read_coff_archive(path: Path, machine: int) -> list[ArchiveMember]:
    """Hash every real member, resolving COFF archive long-name references.

    COFF uses the regular ar magic and the first two '/' linker members.
    The third, optional '//', contains NUL-terminated long names. Skip only
    known linker-table metadata; reject thin/GNU or unexpected members.
    """
    result = []
    linker_members = 0
    long_names = b""
    with path.open("rb") as f:
        if f.read(8) != b"!<arch>\n":
            raise RuntimeError(f"{path}: not a regular archive")
        while header := f.read(60):
            if len(header) != 60 or header[-2:] != b"`\n":
                raise RuntimeError(f"{path}: invalid archive member header")
            raw = header[:16].rstrip(b" ")
            size = int(header[48:58])
            payload = f.read(size)
            if len(payload) != size:
                raise RuntimeError(f"{path}: truncated archive member")
            if size % 2 and len(f.read(1)) != 1:
                raise RuntimeError(f"{path}: missing archive padding")
            if raw == b"/":
                if result or long_names:
                    raise RuntimeError(f"{path}: misplaced linker member")
                linker_members += 1
                continue
            if raw == b"//":
                long_names = payload
                continue
            if raw in (b"/<ECSYMBOLS>", b"/<ECSYMBOLS>/"):
                continue
            if raw.startswith(b"/"):
                if not raw[1:].isdigit():
                    raise RuntimeError(f"{path}: unknown special archive member {raw!r}")
                offset = int(raw[1:])
                end = long_names.find(b"\0", offset)
                if not 0 <= offset < end:
                    raise RuntimeError(f"{path}: invalid long-name offset {offset}")
                name = long_names[offset:end].decode("utf-8")
            else:
                name = raw.removesuffix(b"/").decode("utf-8")
            actual = object_machine(payload)
            if actual != machine:
                raise RuntimeError(
                    f"{path}: member {name!r} machine {actual:#x} != {machine:#x}"
                )
            result.append(ArchiveMember(name, sha_bytes(payload), size, actual))
    if linker_members != 2 or not result:
        raise RuntimeError(f"{path}: expected COFF archive and two linker tables")
    return result


def get_source_windows(out: Path) -> tuple[Path, list[dict]]:
    """Use the same immutable upstream source digests as the Linux probe."""
    downloads = out / "downloads"
    downloads.mkdir()
    source = out / "source"
    source.mkdir()
    records = []
    tar = shutil.which("tar.exe")
    for name, expected in SOURCES.items():
        archive = downloads / f"{name}-{VERSION}.src.tar.xz"
        url = f"{BASE_URL}/{archive.name}"
        invoke(["curl.exe", "--fail", "--location", "--retry", "3",
                "--output", archive, url])
        actual = sha_file(archive)
        if actual != expected:
            raise RuntimeError(f"Source hash mismatch: {archive.name}: {actual} != {expected}")
        print(f"Verified {archive.name}: sha256={actual}", flush=True)
        dest = source / name
        # Native bsdtar copes with the LLVM test tree's long Windows paths
        # more efficiently. The tarball is digest-verified before extraction.
        extracted = False
        if tar:
            dest.mkdir()
            cmd = [tar, "-xf", str(archive), "-C", str(dest), "--strip-components=1"]
            print("+", subprocess.list2cmdline(cmd), flush=True)
            completed = subprocess.run(cmd, check=False)
            extracted = completed.returncode == 0
            if not extracted:
                shutil.rmtree(dest)
        if not extracted:
            with tarfile.open(archive, "r:xz") as handle:
                handle.extractall(source, filter="data")
            (source / f"{name}-{VERSION}.src").rename(dest)
        records.append({"asset": archive.name, "url": url, "sha256": actual})
    if not (source / "llvm/lib/Support/CrashRecoveryContext.cpp").is_file():
        raise RuntimeError("Unexpected upstream source archive layout")
    return source, records



def patched_sources_windows(source: Path, out: Path) -> tuple[list[str], list[dict]]:
    """Apply the exact version-pinned patches using canonical LF bytes.

    A Windows Git checkout can convert the patch text to CRLF; the verified
    LLVM release tarballs retain upstream LF source bytes. Do not modify the
    extracted upstream source to work around line endings, and do not relax
    git apply's context matching. Normalize only the independently checked-out
    patch files into a separate directory, with both digests in the report.
    """
    invoke(["git", "init", "--quiet", source])
    invoke(["git", "config", "core.autocrlf", "false"], cwd=source)
    invoke(["git", "config", "core.safecrlf", "false"], cwd=source)
    canonical = out / "lf-patches"
    canonical.mkdir()
    units: set[str] = set()
    records = []
    patch_root = Path(__file__).resolve().parent / "llvm-patches"
    for name in PATCHES:
        raw = (patch_root / name).read_bytes()
        normalized = raw.replace(b"\r\n", b"\n")
        if b"\r" in normalized:
            raise RuntimeError(f"Unexpected bare CR in {name}")
        patch = canonical / name
        patch.write_bytes(normalized)
        changes = re.findall(r"^diff --git a/(\S+) b/(\S+)$",
                             normalized.decode("utf-8"), re.M)
        if not changes:
            raise RuntimeError(f"Patch contains no changed paths: {name}")
        paths = []
        for old, new in changes:
            if old != new or old not in TU_BY_PATH:
                raise RuntimeError(f"Unknown patched path: {old} -> {new}")
            units.add(TU_BY_PATH[old])
            paths.append(old)
        print(f"Patch line endings for {name}: checkout CRLF={raw.count(bytes([13,10]))}, "
              f"LF digest={sha_bytes(normalized)}", flush=True)
        invoke(["git", "-c", "core.autocrlf=false", "apply", "--check", patch], cwd=source)
        invoke(["git", "-c", "core.autocrlf=false", "apply", patch], cwd=source)
        records.append({"name": name, "sha256": sha_bytes(normalized),
                        "checkout_sha256": sha_bytes(raw), "paths": paths})
    if units != set(EXPECTED_UNITS):
        raise RuntimeError(f"Unexpected Support translation-unit set: {sorted(units)}")
    return sorted(units), records


def cmake_bool(config: str, key: str, default: bool) -> bool:
    match = re.search(r'(?im)^\s*set\(\s*' + re.escape(key) +
                      r'\s+"?(ON|OFF|YES|NO|TRUE|FALSE|0|1)"?\s*\)', config)
    if not match:
        return default
    return match.group(1).upper() in {"ON", "TRUE", "YES", "1"}


def private_config_header(source: Path, out: Path, installed: Path,
                          cl: Path, assertions: bool, rtti: bool,
                          eh: bool, use_xml: bool) -> tuple[Path, str]:
    header = installed / "llvm/Config/config.h"
    if header.is_file():
        print(f"Using SDK-provided private config.h: {header}", flush=True)
        return installed, "installed"
    # config.h is private and normally excluded from LLVM install.
    # Use upstream CMake for configure-only detection using the same platform
    # and CRT. Installed public/ABI config headers remain first at compile.
    config = out / "config-only"
    args = [
        "cmake", "-S", source / "llvm", "-B", config, "-G", "Ninja",
        "-DCMAKE_BUILD_TYPE=Release", f"-DCMAKE_C_COMPILER={cl}",
        f"-DCMAKE_CXX_COMPILER={cl}",
        "-DCMAKE_MSVC_RUNTIME_LIBRARY=MultiThreaded",
        # Official build_llvm_release.bat defines LIBXML_STATIC globally.
        # FindLibXml2's subsequent xmlReadMemory symbol check otherwise
        # declares __imp_xmlReadMemory and fails against the /MT static .lib.
        "-DCMAKE_C_FLAGS=/DWIN32 /D_WINDOWS /DLIBXML_STATIC",
        "-DCMAKE_CXX_FLAGS=/DWIN32 /D_WINDOWS /EHsc /DLIBXML_STATIC /Zc:preprocessor /Zc:__cplusplus",
        "-DLLVM_TARGETS_TO_BUILD=X86;AArch64", "-DLLVM_ENABLE_PROJECTS=",
        "-DLLVM_ENABLE_RUNTIMES=", "-DLLVM_INCLUDE_TESTS=OFF",
        "-DLLVM_INCLUDE_BENCHMARKS=OFF", "-DLLVM_INCLUDE_EXAMPLES=OFF",
        "-DLLVM_INCLUDE_DOCS=OFF", "-DLLVM_BUILD_TOOLS=OFF",
        "-DLLVM_BUILD_UTILS=OFF", "-DLLVM_ENABLE_BINDINGS=OFF",
        "-DLLVM_ENABLE_LIBPFM=OFF", "-DLLVM_ENABLE_CURL=OFF",
        "-DLLVM_ENABLE_DIA_SDK=OFF", "-DLLVM_ENABLE_RPMALLOC=OFF",
        "-DLLVM_ENABLE_ZLIB=OFF", "-DLLVM_ENABLE_ZSTD=OFF",
        f"-DLLVM_ENABLE_ASSERTIONS={'ON' if assertions else 'OFF'}",
        f"-DLLVM_ENABLE_RTTI={'ON' if rtti else 'OFF'}",
        f"-DLLVM_ENABLE_EH={'ON' if eh else 'OFF'}",
    ]
    if use_xml:
        xml_headers = os.environ.get("LIBXML2_HEADERS")
        xml_static = os.environ.get("LIBXML2_STATIC")
        if not xml_headers or not xml_static:
            raise RuntimeError("SDK enables libxml2; supply LIBXML2_HEADERS and LIBXML2_STATIC")
        args.extend(["-DLLVM_ENABLE_LIBXML2=FORCE_ON",
                     f"-DLIBXML2_INCLUDE_DIR={xml_headers}",
                     f"-DLIBXML2_LIBRARY={xml_static}",
                     f"-DLIBXML2_LIBRARIES={xml_static}"])
    else:
        args.append("-DLLVM_ENABLE_LIBXML2=OFF")
    invoke(args)
    include = config / "include"
    if not (include / "llvm/Config/config.h").is_file():
        raise RuntimeError("Configure-only LLVM did not generate private config.h")
    return include, "same-version configure-only"


def compile_flags(llvm_flags: str, assertions: bool, rtti: bool, eh: bool) -> list[str]:
    # Match LLVM 20.1.8 AddLLVM.cmake / HandleLLVMOptions.cmake. The installed
    # SDK was built as Release /MT; current VS is binary-compatible and is
    # required because the hosted STL rejects the SDK's old clang-cl 20.
    definitions = [
        "WIN32", "_WINDOWS", "UNICODE", "_UNICODE", "NOMINMAX",
        "WIN32_LEAN_AND_MEAN", "LIBXML_STATIC", "_CRT_SECURE_NO_WARNINGS",
        "_CRT_SECURE_NO_DEPRECATE", "_CRT_NONSTDC_NO_DEPRECATE",
        "_CRT_NONSTDC_NO_WARNINGS", "_SCL_SECURE_NO_DEPRECATE",
        "_SCL_SECURE_NO_WARNINGS", "LLVM_GDCC_EMBEDDED=1",
    ]
    # Preserve the exported (typically __STDC_* and CRT) definitions, while
    # not replaying publisher-specific compiler, include or PGO paths.
    exported = re.findall(r'(?:^|\s)(?:-D|/D)\s*([A-Za-z_][A-Za-z_0-9]*(?:=[^\s"]+)?)',
                          llvm_flags)
    keys = {item.split("=", 1)[0] for item in definitions}
    for item in exported:
        key = item.split("=", 1)[0]
        if key not in keys and key not in {"NDEBUG", "_DEBUG", "_HAS_EXCEPTIONS",
                                          "GTEST_HAS_RTTI", "_ITERATOR_DEBUG_LEVEL"}:
            definitions.append(item)
            keys.add(key)
    flags = ["/nologo", "/c", "/MT", "/O2", "/std:c++17", "/Zc:preprocessor",
             "/Zc:__cplusplus", "/Zc:inline", "/bigobj", "/Gy", "/Gw",
             "/UNDEBUG" if assertions else "/DNDEBUG",
             "/GR" if rtti else "/GR-",
             "/EHsc" if eh else "/EHs-c-"]
    if not eh:
        definitions.append("_HAS_EXCEPTIONS=0")
    if not rtti:
        definitions.append("GTEST_HAS_RTTI=0")
    return flags + ["/D" + value for value in definitions]


def find_original_member(members: list[ArchiveMember], unit: str) -> ArchiveMember:
    variants = {unit.casefold() + ".obj", unit.casefold() + ".o",
                unit.removesuffix(".cpp").casefold() + ".obj"}
    found = [member for member in members if member.basename.casefold() in variants]
    if len(found) != 1:
        raise RuntimeError(f"Cannot identify exactly one member for {unit}: {found}")
    # llvm-ar uses basename matching and stores basename for replacement.
    # Assert it cannot replace another object with the same basename.
    if sum(m.basename.casefold() == found[0].basename.casefold() for m in members) != 1:
        raise RuntimeError(f"Ambiguous archive basename: {found[0].basename}")
    return found[0]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--llvm-bin", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if sys.platform != "win32":
        raise RuntimeError("Windows native MSVC developer environment required")
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    llvm_bin = args.llvm_bin.resolve(strict=True)
    llvm_config = llvm_bin / "llvm-config.exe"
    ar = llvm_bin / "llvm-ar.exe"
    readobj = llvm_bin / "llvm-readobj.exe"
    if answer([llvm_config, "--version"]) != VERSION:
        raise RuntimeError(f"Expected LLVM {VERSION} exactly")
    triple = answer([llvm_config, "--host-target"]).lower()
    arch = "arm64" if triple.startswith(("aarch64-", "arm64-")) else (
        "x64" if triple.startswith("x86_64-") else None)
    if arch is None or "windows" not in triple:
        raise RuntimeError(f"Unexpected SDK host triple: {triple}")
    machine = MACHINES[arch]
    for binary in (llvm_config, ar, readobj):
        checked_binary(binary, machine)
    target_arch = os.environ.get("VSCMD_ARG_TGT_ARCH", "").lower()
    if target_arch not in {arch, "amd64" if arch == "x64" else "aarch64"}:
        raise RuntimeError(f"MSVC vcvars target {target_arch!r} != SDK arch {arch}")
    cl = Path(shutil.which("cl.exe") or "").resolve(strict=True)
    if not cl.is_file():
        raise RuntimeError("cl.exe missing, run in native MSVC developer environment")

    include = Path(answer([llvm_config, "--includedir"])).resolve(strict=True)
    libdir = Path(answer([llvm_config, "--libdir"])).resolve(strict=True)
    sdk_conf = (libdir / "cmake/llvm/LLVMConfig.cmake").read_text(encoding="utf-8")
    cxxflags = answer([llvm_config, "--cxxflags"])
    assertions = answer([llvm_config, "--assertion-mode"]).upper() == "ON"
    rtti = answer([llvm_config, "--has-rtti"]).upper() == "YES"
    eh = cmake_bool(sdk_conf, "LLVM_ENABLE_EH", False)
    use_xml = cmake_bool(sdk_conf, "LLVM_ENABLE_LIBXML2", True)
    archive = libdir / "LLVMSupport.lib"
    members = read_coff_archive(archive, machine)
    print(f"Original COFF archive: {archive} ({len(members)} native members)", flush=True)
    source, source_records = get_source_windows(out)
    units, patch_records = patched_sources_windows(source, out)
    if tuple(units) != EXPECTED_UNITS:
        raise RuntimeError(f"Unexpected patched translation units: {units}")
    config_include, config_origin = private_config_header(
        source, out, include, cl, assertions, rtti, eh, use_xml,
    )

    patched_archive = out / "LLVMSupport.lib"
    shutil.copy2(archive, patched_archive)
    original = {unit: find_original_member(members, unit) for unit in units}
    objects = out / "objects"
    objects.mkdir()
    flags = compile_flags(cxxflags, assertions, rtti, eh)
    compiled = {}
    records = []
    for unit in units:
        old = original[unit]
        obj = objects / old.basename
        invoke([cl, *flags, "/I" + str(include), "/I" + str(config_include),
                "/Fo" + str(obj), source / "llvm/lib/Support" / unit])
        payload = obj.read_bytes()
        if object_machine(payload) != machine:
            raise RuntimeError(f"Patched {unit} is not native COFF {arch}")
        report = answer([readobj, "--coff-directives", obj])
        if not re.search(r'(?i)\bLIBCMT\b', report):
            raise RuntimeError(f"Patched {unit} missing static CRT directive LIBCMT")
        digest = sha_file(obj)
        if digest == old.sha256:
            raise RuntimeError(f"Patched object unchanged: {unit}")
        compiled[unit] = (obj, digest)
        records.append({"translation_unit": unit, "original_member": old.name,
                        "member": old.basename, "native_machine": f"{machine:#x}",
                        "original_size": old.size, "patched_size": obj.stat().st_size,
                        "original_sha256": old.sha256, "patched_sha256": digest})
    # llvm-ar 20.1.8 explicitly supports --format=coff; this rebuilds both
    # required linker members and replaces by unique basename in-place.
    invoke([ar, "--format=coff", "rcs", patched_archive,
            *(compiled[unit][0] for unit in units)])
    rebuilt = read_coff_archive(patched_archive, machine)
    if len(rebuilt) != len(members):
        raise RuntimeError("Archive member count changed rather than replacing objects")
    patched_ids = {find_original_member(rebuilt, unit).identity() for unit in units}
    wanted_ids = {original[unit].identity() for unit in units}
    unchanged = Counter(member.identity() for member in members if member.identity() not in wanted_ids)
    after = Counter(member.identity() for member in rebuilt if member.identity() not in patched_ids)
    if unchanged != after:
        raise RuntimeError("Archive contents of untouched members changed")
    for unit in units:
        actual = find_original_member(rebuilt, unit)
        if actual.sha256 != compiled[unit][1]:
            raise RuntimeError(f"Archive member replacement mismatch for {unit}")
        print(f"Patched member verified: {actual.name}: "
              f"{original[unit].sha256} -> {actual.sha256}", flush=True)
    metadata = {
        "llvm_version": VERSION, "llvm_bin": str(llvm_bin), "host_triple": triple,
        "architecture": arch, "machine": f"{machine:#x}", "compiler": str(cl),
        "assertions": assertions, "rtti": rtti, "eh": eh, "crt": "MT_StaticRelease",
        "llvm_config_cxxflags": cxxflags, "compile_flags": flags,
        "private_config_header_origin": config_origin,
        "private_config_header_sha256": sha_file(config_include / "llvm/Config/config.h"),
        "sources": source_records, "patches": patch_records,
        "archive_format": "COFF .lib", "archive_original": str(archive),
        "archive_original_sha256": sha_file(archive), "archive_patched": str(patched_archive),
        "archive_patched_sha256": sha_file(patched_archive),
        "archive_member_count": len(members),
        "untouched_members_verified": len(members) - len(units),
        "replaced_members": records,
    }
    (out / "metadata.json").write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(metadata, indent=2), flush=True)
    print(f"Patched LLVM native COFF archive ready: {patched_archive}", flush=True)


if __name__ == "__main__":
    main()
