#!/usr/bin/env python3
"""Prepare and verify native Zig 0.15.2 + independent LLVM 20 for a CI host.

Linux/macOS LLVM is installed by the workflow. On Windows, reuse a verified
native LLVM 20.1.8 installation or install the pinned official release.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
from urllib.request import Request, urlopen
import zipfile

ZIG_VERSION = "0.15.2"
ZIG_INDEX = "https://ziglang.org/download/index.json"
LLVM_VERSION = "20.1.8"
LLVM_RELEASE = f"https://github.com/llvm/llvm-project/releases/download/llvmorg-{LLVM_VERSION}"
WINDOWS_INSTALLERS = {
    "x64": ("win64", "3197846a2b19063687dd56e93e34cd941e3548d907f23a6131571321bdf9fe7b"),
    "arm64": ("woa64", "7c4ac97eb2ae6b960ca5f9caf3ff6124c8d2a18cc07a7840a4d2ea15537bad8e"),
}
HOSTS = tuple(f"{os_name}-{arch}" for os_name in ("linux", "windows", "macos") for arch in ("x64", "arm64"))
ARCH = {"amd64": "x64", "x86_64": "x64", "arm64": "arm64", "aarch64": "arm64"}
ZIG_ARCH = {"x64": "x86_64", "arm64": "aarch64"}
MACH_CPU = {"x64": 0x01000007, "arm64": 0x0100000C}
ELF_MACHINE = {"x64": 62, "arm64": 183}
PE_MACHINE = {"x64": 0x8664, "arm64": 0xAA64}


def ensure(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def host_check(host: str) -> None:
    os_name, arch = host.split("-")
    actual_os = {"Windows": "windows", "Linux": "linux", "Darwin": "macos"}.get(platform.system())
    actual_arch = ARCH.get(platform.machine().lower())
    ensure((os_name, arch) == (actual_os, actual_arch) and struct.calcsize("P") == 8,
           f"expected native Python on {host}, got {actual_os}-{actual_arch} "
           f"({struct.calcsize('P') * 8}-bit, machine {platform.machine()!r})")
    native_binary(Path(sys.executable), host)
    if os_name == "macos":
        translated = subprocess.run(["/usr/sbin/sysctl", "-in", "sysctl.proc_translated"],
                                    capture_output=True, text=True, check=False)
        ensure(translated.stdout.strip() != "1", "Python is running under Rosetta, not natively")


def native_binary(path: Path, host: str) -> None:
    """Read the executable header directly; avoid accepting an emulated binary.

    Mach-O universal binaries are acceptable if their table contains the
    requested native 64-bit CPU slice. PE machine and ELF e_machine must match.
    """
    os_name, arch = host.split("-")
    with path.open("rb") as f:
        header = f.read(64)
        if os_name == "linux":
            ensure(len(header) >= 20 and header[:4] == b"\x7fELF" and header[4:6] == b"\x02\x01",
                   f"{path}: not a 64-bit little-endian ELF executable")
            machine = struct.unpack_from("<H", header, 18)[0]
            ensure(machine == ELF_MACHINE[arch], f"{path}: ELF machine {machine:#x}, expected {arch}")
        elif os_name == "windows":
            ensure(len(header) >= 64 and header[:2] == b"MZ", f"{path}: not a PE executable")
            f.seek(struct.unpack_from("<I", header, 60)[0])
            pe = f.read(6)
            ensure(len(pe) == 6 and pe[:4] == b"PE\x00\x00", f"{path}: invalid PE header")
            machine = struct.unpack_from("<H", pe, 4)[0]
            ensure(machine == PE_MACHINE[arch], f"{path}: PE machine {machine:#x}, expected {arch}")
        else:
            if header[:4] in (b"\xcf\xfa\xed\xfe", b"\xfe\xed\xfa\xcf"):
                endian = "<" if header[:4] == b"\xcf\xfa\xed\xfe" else ">"
                cpus = [struct.unpack_from(endian + "I", header, 4)[0]]
            elif header[:4] in (b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf",
                                b"\xbe\xba\xfe\xca", b"\xbf\xba\xfe\xca"):
                endian = ">" if header[:1] == b"\xca" else "<"
                count = struct.unpack_from(endian + "I", header, 4)[0]
                ensure(0 < count <= 64, f"{path}: invalid Mach-O slice count")
                stride = 32 if header[:4] in (b"\xca\xfe\xba\xbf", b"\xbf\xba\xfe\xca") else 20
                f.seek(8)
                entries = f.read(count * stride)
                ensure(len(entries) == count * stride, f"{path}: truncated Mach-O slice table")
                cpus = [struct.unpack_from(endian + "I", entries, index * stride)[0]
                        for index in range(count)]
            else:
                raise RuntimeError(f"{path}: not a 64-bit Mach-O executable")
            ensure(MACH_CPU[arch] in cpus, f"{path}: Mach-O CPUs {[hex(cpu) for cpu in cpus]}, expected {arch}")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def fetch(url: str, destination: Path, expected_hash: str | None = None) -> None:
    if expected_hash is not None:
        expected_hash = expected_hash.lower()
        ensure(re.fullmatch(r"[0-9a-f]{64}", expected_hash) is not None, f"invalid SHA-256 checksum for {url}")
        if destination.is_file() and sha256(destination) == expected_hash:
            return
    temp = destination.with_suffix(destination.suffix + ".part")
    for attempt in range(1, 4):
        try:
            print(f"Downloading {url} (attempt {attempt})", flush=True)
            request = Request(url, headers={"User-Agent": "gdcc-clang-zig-matrix-probe"})
            with urlopen(request, timeout=120) as response, temp.open("wb") as output:
                shutil.copyfileobj(response, output, 1024 * 1024)
            if expected_hash is not None:
                actual_hash = sha256(temp)
                ensure(actual_hash == expected_hash, f"SHA-256 mismatch for {url}: expected {expected_hash}, got {actual_hash}")
            temp.replace(destination)
            return
        except Exception as exc:
            temp.unlink(missing_ok=True)
            if attempt == 3:
                raise RuntimeError(f"download failed: {url}: {exc}") from exc
            print(f"download attempt failed: {exc}", file=sys.stderr, flush=True)
            time.sleep(2 * attempt)


def command(args: list[str], timeout: int = 90) -> str:
    completed = subprocess.run(args, check=True, capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=timeout)
    return (completed.stdout + completed.stderr).strip()


def version(text: str, name: str) -> str:
    match = re.search(r"(?i)\b(?:clang(?: version)?|lld(?: version)?|LLVM(?: version)?)\s+(\d+\.\d+\.\d+)(?![\d.])", text)
    ensure(match is not None, f"cannot parse {name} version: {text!r}")
    result = match.group(1)
    ensure(result == LLVM_VERSION, f"{name}: expected LLVM {LLVM_VERSION}, got {result}")
    return result


def install_zig(host: str, work: Path) -> Path:
    os_name, arch = host.split("-")
    key = f"{ZIG_ARCH[arch]}-{os_name}"
    index = work / "zig-index.json"
    fetch(ZIG_INDEX, index)
    release = json.loads(index.read_text(encoding="utf-8"))[ZIG_VERSION][key]
    url = release["tarball"]
    expected_hash = release["shasum"]
    ensure(url.startswith(f"https://ziglang.org/download/{ZIG_VERSION}/"), f"unexpected Zig release URL: {url}")
    basename = f"zig-{key}-{ZIG_VERSION}"
    extension = ".zip" if os_name == "windows" else ".tar.xz"
    ensure(url.rsplit("/", 1)[-1] == basename + extension, f"unexpected Zig archive name: {url}")
    archive = work / (basename + extension)
    fetch(url, archive, expected_hash)
    install_dir = work / basename
    # Re-extract the verified archive to avoid trusting a stale/incomplete SDK.
    with tempfile.TemporaryDirectory(prefix="extract-zig-", dir=work) as temp_dir:
        temp = Path(temp_dir)
        if extension == ".zip":
            with zipfile.ZipFile(archive) as z:
                for member in z.infolist():
                    dest = temp / member.filename
                    ensure(dest.resolve().is_relative_to(temp.resolve()), f"unsafe Zig ZIP member: {member.filename}")
                z.extractall(temp)
        else:
            with tarfile.open(archive, "r:xz") as tar:
                tar.extractall(temp, filter="data")
        unpacked = temp / basename
        ensure(unpacked.is_dir(), f"expected Zig directory missing from archive: {unpacked}")
        if install_dir.exists():
            shutil.rmtree(install_dir)
        unpacked.rename(install_dir)
    zig = install_dir / ("zig.exe" if os_name == "windows" else "zig")
    ensure(zig.is_file(), f"Zig executable missing: {zig}")
    ensure((install_dir / "lib" / "include" / "stddef.h").is_file(), f"Zig C headers missing at {install_dir}")
    if os_name != "windows" and not os.access(zig, os.X_OK):
        zig.chmod(zig.stat().st_mode | 0o100)
    native_binary(zig, host)
    actual_version = command([str(zig), "version"])
    ensure(actual_version == ZIG_VERSION, f"Zig {ZIG_VERSION} required, got {actual_version}")
    print(f"Verified native Zig {actual_version}: {zig}", flush=True)
    return zig


def inspect_llvm(bin_dir: Path, host: str) -> tuple[Path, Path, dict]:
    os_name, _ = host.split("-")
    suffix = ".exe" if os_name == "windows" else ""
    clang = bin_dir / ("clang" + suffix)
    readobj = bin_dir / ("llvm-readobj" + suffix)
    # A Conda package may ship a wrapper rather than a clang executable or
    # symlink. A versioned native Clang binary is safe to use directly instead;
    # never declare the wrapper itself native without verifying a real binary.
    if os_name == "macos" and clang.is_file():
        try:
            native_binary(clang, host)
        except RuntimeError:
            versioned = bin_dir / "clang-20"
            if versioned.is_file():
                clang = versioned
    for exe in (clang, readobj):
        ensure(exe.is_file(), f"required LLVM tool is missing: {exe}")
        native_binary(exe, host)
    clang_version = version(command([str(clang), "--version"]), "clang")
    readobj_version = version(command([str(readobj), "--version"]), "llvm-readobj")
    resource_dir = Path(command([str(clang), "-print-resource-dir"]))
    ensure((resource_dir / "include" / "stddef.h").is_file(), f"missing Clang resource headers: {resource_dir}")
    lld_versions = {}
    for name, flavor in (("ld.lld", "gnu"), ("lld-link", "link"), ("ld64.lld", "darwin")):
        exe = bin_dir / (name + suffix)
        args = [str(exe)]
        if not exe.is_file():
            exe = bin_dir / ("lld" + suffix)
            args = [str(exe), "-flavor", flavor]
        ensure(exe.is_file(), f"missing LLD {name} and generic lld in {bin_dir}")
        native_binary(exe, host)
        lld_versions[name] = version(command(args + ["--version"]), name)
    ensure(all(v == clang_version for v in (readobj_version, *lld_versions.values())),
           f"mixed LLVM release versions: clang={clang_version}, readobj={readobj_version}, LLD={lld_versions}")
    versions = {"clang": clang_version, "lld": lld_versions, "llvm_readobj": readobj_version}
    print(f"Verified native LLVM tools at {bin_dir}: {versions}, resource-dir={resource_dir}", flush=True)
    return clang, readobj, versions


def windows_candidates(llvm_bin: Path | None) -> list[Path]:
    candidates = []
    if llvm_bin is not None:
        candidates.append(llvm_bin)
    for env_name in ("LLVM_PATH", "LLVM_ROOT", "LLVM_HOME"):
        if env := os.environ.get(env_name):
            path = Path(env)
            candidates.extend([path / "bin", path])
    for env_name in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)"):
        if env := os.environ.get(env_name):
            candidates.append(Path(env) / "LLVM" / "bin")
    candidates.extend([Path("C:/Program Files/LLVM/bin"), Path("C:/LLVM/bin")])
    if found := shutil.which("clang.exe"):
        candidates.append(Path(found).parent)
    return list(dict.fromkeys(path.absolute() for path in candidates))


def locate_llvm(host: str, work: Path, llvm_bin: Path | None) -> tuple[Path, Path, Path, dict]:
    os_name, arch = host.split("-")
    if os_name != "windows":
        ensure(llvm_bin is not None, "--llvm-bin is required on Linux and macOS; install LLVM 20 first")
        bin_dir = llvm_bin.absolute()
        clang, readobj, versions = inspect_llvm(bin_dir, host)
        return bin_dir, clang, readobj, versions

    install_root = work / f"llvm-{LLVM_VERSION}"
    for bin_dir in [install_root / "bin", *windows_candidates(llvm_bin)]:
        if not bin_dir.is_dir():
            continue
        try:
            clang, readobj, versions = inspect_llvm(bin_dir, host)
            return bin_dir, clang, readobj, versions
        except (RuntimeError, OSError, subprocess.SubprocessError, ValueError) as exc:
            print(f"Rejecting installed LLVM at {bin_dir}: {exc}", file=sys.stderr, flush=True)
    variant, checksum = WINDOWS_INSTALLERS[arch]
    filename = f"LLVM-{LLVM_VERSION}-{variant}.exe"
    installer = work / filename
    fetch(f"{LLVM_RELEASE}/{filename}", installer, checksum)
    # Prefer extracting NSIS contents: no PATH or registry/system changes.
    seven_zip_candidates = [shutil.which("7z.exe"), shutil.which("7z"),
                            shutil.which("7zz.exe"), shutil.which("7zz")]
    for name in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)"):
        if base := os.environ.get(name):
            seven_zip_candidates.append(str(Path(base) / "7-Zip" / "7z.exe"))
    seven_zip = next((p for p in seven_zip_candidates if p and Path(p).is_file()), None)
    if seven_zip:
        extracted = work / f"llvm-{LLVM_VERSION}-extracted"
        try:
            if extracted.exists():
                shutil.rmtree(extracted)
            extracted.mkdir(parents=True)
            print(f"Extracting verified LLVM installer to {extracted} (7-Zip)", flush=True)
            subprocess.run([seven_zip, "x", str(installer), f"-o{extracted}", "-y"], check=True, timeout=900)
            candidates = [extracted / "bin", *(p.parent for p in extracted.rglob("clang.exe"))]
            for candidate in dict.fromkeys(candidates):
                if not candidate.is_dir():
                    continue
                try:
                    clang, readobj, versions = inspect_llvm(candidate, host)
                    return candidate, clang, readobj, versions
                except (RuntimeError, OSError, subprocess.SubprocessError, ValueError) as exc:
                    print(f"Rejecting extracted LLVM at {candidate}: {exc}", file=sys.stderr, flush=True)
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            print(f"7-Zip extraction did not work: {exc}", file=sys.stderr, flush=True)
    print(f"7-Zip extraction/unavailable; installing verified LLVM to {install_root} with NSIS /S", flush=True)
    install_root.mkdir(parents=True, exist_ok=True)
    # NSIS /D must be the final argument, with no quotation or whitespace in
    # the installation path. --work was already checked for this constraint.
    subprocess.run([str(installer), "/S", f"/D={install_root}"], check=True, timeout=900)
    bin_dir = install_root / "bin"
    clang, readobj, versions = inspect_llvm(bin_dir, host)
    return bin_dir, clang, readobj, versions


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=True, choices=HOSTS)
    parser.add_argument("--llvm-bin", type=Path)
    parser.add_argument("--work", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    host_check(args.host)
    work = args.work.resolve()
    ensure(not any(c.isspace() for c in str(work)), f"--work path must not contain whitespace: {work}")
    work.mkdir(parents=True, exist_ok=True)
    zig = install_zig(args.host, work)
    bin_dir, clang, readobj, versions = locate_llvm(args.host, work, args.llvm_bin)
    result = {"host": args.host, "zig": str(zig.absolute()), "clang": str(clang.absolute()),
              "lld": str(bin_dir.absolute()), "llvm_readobj": str(readobj.absolute()),
              "versions": {"zig": ZIG_VERSION, **versions}}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    temp_output = args.out.with_suffix(args.out.suffix + ".tmp")
    temp_output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    temp_output.replace(args.out)
    print(json.dumps(result, indent=2), flush=True)


if __name__ == "__main__":
    main()
