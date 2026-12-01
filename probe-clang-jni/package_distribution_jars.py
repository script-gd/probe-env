#!/usr/bin/env python3
"""Package actual source-built native compilers and one shared six-target kit.

The JAR is a single Deflate-level-6 ZIP, not an estimated sum of compressed
files and not a nested resource ZIP. Every content-addressed resource blob is
included exactly once, with the original resource audit's path manifest. The
JNI class and a small Java 21+ extraction/probe loader are compiled and added.
All native files are validated against the expected architecture. Every
output entry is subsequently read to EOF (ZIP CRC check) and SHA-256 checked
against its input; exact archive bytes are recorded independently of entry
sizes, including ZIP local headers and central directory overhead.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import struct
import subprocess
import tempfile
from typing import BinaryIO, Callable
import zipfile

HERE = Path(__file__).resolve().parent
ROOT = "META-INF/gdcc/"
RESOURCE_PREFIX = ROOT + "resources/"
HOSTS = (
    "linux-x64", "linux-arm64",
    "windows-x64", "windows-arm64",
    "macos-x64", "macos-arm64",
)
NATIVE_NAMES = {
    "linux": "libgdcc_jni_probe.so",
    "windows": "gdcc_jni_probe.dll",
    "macos": "libgdcc_jni_probe.dylib",
}
SHA_PATTERN = re.compile(r"[0-9a-f]{64}\Z")
CHUNK_SIZE = 1024 * 1024
ZIP_LEVEL = 6
JAR_BASENAME = "gdcc-clang-os-thinlto"
JAR_MANIFEST = (
    "Manifest-Version: 1.0\r\n"
    "Main-Class: GDCCDistribution\r\n"
    "Implementation-Title: GDCC compiler distribution-size probe\r\n"
    "Implementation-Version: LLVM-20.1.8-Os-ThinLTO\r\n"
    "\r\n"
).encode("ascii")


@dataclass(frozen=True)
class Entry:
    name: str
    group: str
    bytes: int
    sha256: str
    open: Callable[[], BinaryIO]


def sha_file(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def json_bytes(value: object) -> bytes:
    return (json.dumps(value, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")


def safe_relpath(value: str) -> str:
    if not isinstance(value, str) or not value or value.startswith("/") or "\\" in value or ":" in value:
        raise ValueError(f"invalid relative resource path: {value!r}")
    if any(c in value for c in ("\r", "\n", "\0", "\t")):
        raise ValueError(f"invalid control in resource path: {value!r}")
    if any(part in ("", ".", "..") for part in value.split("/")):
        raise ValueError(f"unsafe relative resource path: {value!r}")
    return value


def source_entry(name: str, group: str, path: Path) -> Entry:
    safe_relpath(name)
    if not path.is_file():
        raise ValueError(f"input is not a regular file: {path}")
    return Entry(name, group, path.stat().st_size, sha_file(path), lambda p=path: p.open("rb"))


def memory_entry(name: str, group: str, data: bytes) -> Entry:
    import io
    safe_relpath(name)
    return Entry(name, group, len(data), hashlib.sha256(data).hexdigest(), lambda d=data: io.BytesIO(d))


def native_machine(path: Path, host: str) -> dict:
    """Reject foreign architecture and non-shared-library payloads."""
    system, arch = host.split("-")
    with path.open("rb") as f:
        header = f.read(64)
        if len(header) < 32:
            raise ValueError(f"truncated native file: {path}")
        if system == "linux":
            # The supported Linux targets are ELF64 little endian shared objects.
            if header[:6] != b"\x7fELF\x02\x01":
                raise ValueError(f"not ELF64 little-endian: {path}")
            file_type, machine = struct.unpack_from("<HH", header, 16)
            expected = 62 if arch == "x64" else 183
            if file_type != 3 or machine != expected:
                raise ValueError(f"wrong ELF shared-library type or machine: {path}: {file_type}, {machine}")
            return {"format": "ELF64", "machine": machine, "arch": arch}
        if system == "windows":
            if header[:2] != b"MZ":
                raise ValueError(f"not PE/COFF: {path}")
            offset = struct.unpack_from("<I", header, 60)[0]
            f.seek(offset)
            pe = f.read(26)
            if len(pe) < 26 or pe[:4] != b"PE\0\0":
                raise ValueError(f"invalid PE/COFF header: {path}")
            machine = struct.unpack_from("<H", pe, 4)[0]
            characteristics = struct.unpack_from("<H", pe, 22)[0]
            magic = struct.unpack_from("<H", pe, 24)[0]
            expected = 0x8664 if arch == "x64" else 0xAA64
            if machine != expected or not characteristics & 0x2000 or magic != 0x20B:
                raise ValueError(f"wrong PE32+ DLL type or machine: {path}: 0x{machine:x}")
            return {"format": "PE32+", "machine": machine, "arch": arch}
        if system == "macos":
            # Distinct thin slices are required for these six host artifacts.
            if header[:4] != b"\xcf\xfa\xed\xfe":
                raise ValueError(f"not little-endian Mach-O 64: {path}")
            machine = struct.unpack_from("<I", header, 4)[0]
            file_type = struct.unpack_from("<I", header, 12)[0]
            expected = 0x01000007 if arch == "x64" else 0x0100000C
            if machine != expected or file_type != 6:
                raise ValueError(f"wrong Mach-O MH_DYLIB type or machine: {path}: 0x{machine:x}")
            return {"format": "Mach-O 64", "machine": machine, "arch": arch}
    raise ValueError(f"unknown host: {host}")


def is_native_lib(name: str, host: str) -> bool:
    if host.startswith("linux-"):
        return re.search(r"\.so(?:\.[0-9A-Za-z_.-]+)?\Z", name) is not None
    if host.startswith("windows-"):
        return name.lower().endswith(".dll")
    return name.lower().endswith(".dylib")


def native_entries(native_root: Path, host: str) -> tuple[list[Entry], dict]:
    system = host.split("-")[0]
    expected = NATIVE_NAMES[system]
    folder = native_root / host
    primary = folder / expected
    if not primary.is_file():
        raise FileNotFoundError(f"missing source-built JNI library: {primary}")
    entries = []
    details = []
    metadata: dict = {}
    for metadata_name in ("metadata.json", "native-summary.json", "native-metadata.json", "distribution-native.json"):
        meta_path = folder / metadata_name
        if meta_path.is_file():
            value = json.loads(meta_path.read_text(encoding="utf-8-sig"))
            # Keep only the size/identity fields in the aggregate summary,
            # the build logs themselves live in each host's CI artifact.
            for key in ("host", "status", "llvm_version", "opt", "lto", "bytes",
                        "sha256", "native_bytes", "raw_bytes", "stripped_bytes",
                        "build_seconds", "total_seconds", "actual_objects_verified",
                        "only_system_dependencies", "stripped_sha256"):
                if key in value:
                    metadata[key] = value[key]
    if metadata:
        if metadata.get("host", host) != host:
            raise ValueError(f"native metadata host mismatch: {host}: {metadata}")
        if metadata.get("llvm_version", "20.1.8") != "20.1.8":
            raise ValueError(f"unexpected LLVM version: {metadata}")
        if str(metadata.get("opt", "Os")).lstrip("-").lower() != "os":
            raise ValueError(f"unexpected optimization mode: {metadata}")
        if metadata.get("status", "built") != "built":
            raise ValueError(f"native build did not finish: {metadata}")
        if metadata.get("actual_objects_verified", True) is not True:
            raise ValueError(f"native build has no verified LTO object evidence: {metadata}")
        if str(metadata.get("lto", "thin")).lower() not in ("thin", "thinlto"):
            raise ValueError(f"unexpected LTO mode: {metadata}")
    names_casefold = set()
    for path in sorted(folder.iterdir(), key=lambda p: p.name):
        if not path.is_file() or not is_native_lib(path.name, host):
            continue
        if path.name.casefold() in names_casefold:
            raise ValueError(f"ambiguous native file case: {path}")
        names_casefold.add(path.name.casefold())
        machine = native_machine(path, host)
        item = source_entry(f"{ROOT}native/{host}/{path.name}", "native", path)
        entries.append(item)
        details.append({
            "name": path.name,
            "bytes": item.bytes,
            "sha256": item.sha256,
            "is_jni": path.name == expected,
            **machine,
        })
    if sum(item["is_jni"] for item in details) != 1:
        raise ValueError(f"expected exactly one JNI library: {host}")
    primary_record = next(item for item in details if item["is_jni"])
    if metadata.get("stripped_bytes", primary_record["bytes"]) != primary_record["bytes"]:
        raise ValueError(f"native staged library size does not match stripped_bytes metadata: {host}")
    if metadata.get("stripped_sha256", primary_record["sha256"]) != primary_record["sha256"]:
        raise ValueError(f"native staged library SHA-256 does not match stripped metadata: {host}")
    return entries, {
        "jni": primary_record,
        "files": details,
        "uncompressed_bytes": sum(item.bytes for item in entries),
        "metadata": metadata,
    }


def resource_entries(archive: zipfile.ZipFile, path: Path) -> tuple[list[Entry], dict]:
    infos = archive.infolist()
    if len({z.filename for z in infos}) != len(infos):
        raise ValueError("duplicate entry in shared resource ZIP")
    names = set(z.filename for z in infos)
    if "manifest.json" not in names:
        raise ValueError("resource manifest missing")
    manifest_bytes = archive.read("manifest.json")
    manifest = json.loads(manifest_bytes)
    if manifest.get("schema") != 1 or manifest.get("payload_layout") != "files/<sha256>":
        raise ValueError("unexpected resource inventory schema")
    versions = manifest.get("versions", {})
    if versions.get("zig") != "0.15.2" or versions.get("clang") != "20.1.8":
        raise ValueError(f"resource toolchain mismatch: {versions}")
    if set(manifest.get("target_include_directories", {})) != set(HOSTS):
        raise ValueError("resource archive does not contain all six target include maps")
    mapping = manifest.get("file_map")
    if not isinstance(mapping, dict) or not mapping:
        raise ValueError("resource file map missing")
    seen_targets = set()
    seen_clang = False
    referenced = set()
    for logical, digest in mapping.items():
        safe_relpath(logical)
        if not isinstance(digest, str) or SHA_PATTERN.fullmatch(digest) is None:
            raise ValueError(f"invalid resource hash: {logical}")
        if logical.startswith("clang/include/"):
            seen_clang = True
        else:
            parts = logical.split("/")
            if len(parts) < 5 or parts[0] != "targets" or parts[1] not in HOSTS or parts[2:4] not in (
                    ["pack", "include"], ["pack", "runtime"]):
                raise ValueError(f"invalid resource namespace: {logical}")
            seen_targets.add(parts[1])
        referenced.add("files/" + digest)
    if seen_targets != set(HOSTS) or not seen_clang:
        raise ValueError("resource archive does not cover all target views and Clang builtin headers")
    if names != {"manifest.json"} | referenced:
        raise ValueError("resource archive files do not exactly match the content map")
    entries = [memory_entry(RESOURCE_PREFIX + "manifest.json", "resources", manifest_bytes)]
    for name in sorted(referenced):
        info = archive.getinfo(name)
        digest = name.removeprefix("files/")
        if info.is_dir():
            raise ValueError(f"resource blob is a directory: {name}")
        with archive.open(info) as stream:
            actual = hashlib.file_digest(stream, "sha256").hexdigest()
        if actual != digest:
            raise ValueError(f"resource blob checksum mismatch: {name}")
        entries.append(Entry(
            RESOURCE_PREFIX + name, "resources", info.file_size, digest,
            lambda i=info: archive.open(i),
        ))
    return entries, {
        "source_zip": str(path),
        "source_zip_bytes": path.stat().st_size,
        "source_zip_sha256": sha_file(path),
        "versions": versions,
        "logical_file_paths": len(mapping),
        "unique_payload_files": len(referenced),
        "unique_payload_bytes": sum(x.bytes for x in entries[1:]),
        "manifest_bytes": len(manifest_bytes),
        "uncompressed_bytes": sum(x.bytes for x in entries),
    }


def compile_classes(javac: str, output: Path) -> tuple[list[Entry], dict]:
    compiler = shutil.which(javac)
    source_flags = ["--release", "21"]
    args = [compiler] if compiler else []
    if not args:
        # Debian slim JREs may include jdk.compiler but not the javac launcher
        # nor ct.sym. The CI uses a full JDK 25; this fallback permits a local
        # packaging test using exactly Java 21.
        java = shutil.which("java")
        if java is None or javac != "javac":
            raise RuntimeError(f"missing javac: {javac}")
        version = subprocess.check_output([java, "-version"], stderr=subprocess.STDOUT, text=True)
        if re.search(r'version "21[."]', version) is None:
            raise RuntimeError("fallback compiler needs Java 21 (or install full javac)")
        args = [java, "-m", "jdk.compiler/com.sun.tools.javac.Main"]
        source_flags = ["-source", "21", "-target", "21"]
    version = subprocess.check_output([*args, "-version"], stderr=subprocess.STDOUT, text=True).strip()
    command = [*args, *source_flags, "-encoding", "UTF-8", "-g:none", "-d", str(output),
               str(HERE / "Probe.java"), str(HERE / "GDCCDistribution.java")]
    print("Compiling JAR test loader:", subprocess.list2cmdline(command), flush=True)
    subprocess.run(command, check=True)
    classes = [
        source_entry(path.relative_to(output).as_posix(), "java", path)
        for path in sorted(output.rglob("*.class"))
    ]
    names = {item.name for item in classes}
    required = {"GDCCDistribution.class", "Probe.class", "Probe$Result.class"}
    if not required <= names:
        raise RuntimeError(f"missing Java compiler outputs: {required - names}")
    return classes, {"javac_version": version, "release": 21, "class_files": len(classes),
                     "uncompressed_bytes": sum(item.bytes for item in classes)}


def license_entries(extra: list[str]) -> list[Entry]:
    default = HERE / "distribution-native" / "licenses"
    inputs = ([str(default)] if default.is_dir() else []) + extra
    found: dict[str, Entry] = {}
    for item in inputs:
        if "=" in item:
            label, value = item.split("=", 1)
            safe_relpath(label)
            path = Path(value)
        else:
            label = ""
            path = Path(item)
        if not path.exists():
            raise FileNotFoundError(f"license input missing: {path}")
        if path.is_file():
            files = [(path, label or path.name)]
        elif path.is_dir():
            files = [
                (file, (label + "/" if label else "") + file.relative_to(path).as_posix())
                for file in sorted(path.rglob("*")) if file.is_file()
            ]
        else:
            raise ValueError(f"unexpected license source: {path}")
        for file, name in files:
            entry = source_entry("META-INF/licenses/" + safe_relpath(name), "licenses", file)
            if entry.name in found:
                if found[entry.name].sha256 != entry.sha256:
                    raise ValueError(f"conflicting license entry: {entry.name}")
                continue
            found[entry.name] = entry
    return [found[name] for name in sorted(found)]


def zip_info(entry: Entry) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(entry.name, date_time=(1980, 1, 1, 0, 0, 0))
    info.create_system = 3
    info.external_attr = (stat.S_IFREG | 0o644) << 16
    info.compress_type = zipfile.ZIP_DEFLATED
    info.file_size = entry.bytes
    if hasattr(info, "compress_level"):
        info.compress_level = ZIP_LEVEL
    else:
        info._compresslevel = ZIP_LEVEL
    return info


def verify_jar(path: Path, expected: list[Entry]) -> dict:
    expected_by_name = {e.name: e for e in expected}
    groups: dict[str, dict] = defaultdict(
        lambda: {"files": 0, "uncompressed_bytes": 0, "compressed_payload_bytes": 0}
    )
    with zipfile.ZipFile(path) as z:
        infos = z.infolist()
        names = [i.filename for i in infos]
        if len(set(names)) != len(names) or set(names) != set(expected_by_name):
            raise RuntimeError(f"JAR entry inventory mismatch: {path}")
        for info in infos:
            source = expected_by_name[info.filename]
            if info.file_size != source.bytes:
                raise RuntimeError(f"JAR entry size mismatch: {info.filename}")
            if info.compress_type != zipfile.ZIP_DEFLATED:
                raise RuntimeError(f"unexpected compression method: {info.filename}")
            # Reading to EOF performs zipfile's CRC-32 verification too.
            with z.open(info) as stream:
                actual = hashlib.file_digest(stream, "sha256").hexdigest()
            if actual != source.sha256:
                raise RuntimeError(f"JAR entry SHA-256 mismatch: {info.filename}")
            group = groups[source.group]
            group["files"] += 1
            group["uncompressed_bytes"] += info.file_size
            group["compressed_payload_bytes"] += info.compress_size
    size = path.stat().st_size
    compressed = sum(v["compressed_payload_bytes"] for v in groups.values())
    return {
        "name": path.name,
        "bytes": size,
        "mib": size / 1024**2,
        "sha256": sha_file(path),
        "entries": len(expected),
        "uncompressed_bytes": sum(e.bytes for e in expected),
        "compressed_payload_bytes": compressed,
        "zip_header_directory_overhead_bytes": size - compressed,
        "entry_groups": dict(sorted(groups.items())),
        "crc_and_sha256_verified": True,
    }


def build_jar(output: Path, host_ids: list[str], common: list[Entry],
              host_entries: dict[str, list[Entry]]) -> dict:
    native = [entry for host in host_ids for entry in host_entries[host]]
    index_lines = []
    for entry in native:
        host, filename = entry.name.removeprefix(ROOT + "native/").split("/")
        index_lines.append(f"{host}\t{filename}\t{entry.sha256}\n")
    index = memory_entry(ROOT + "native.index", "metadata", "".join(index_lines).encode("utf-8"))
    expected = [common[0], *sorted([*common[1:], index, *native], key=lambda e: e.name)]
    if len({e.name for e in expected}) != len(expected):
        raise ValueError(f"duplicate JAR entry name: {output}")
    print(f"Writing {output.name} ({len(expected)} entries)", flush=True)
    temporary = output.with_suffix(".jar.part")
    try:
        with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED,
                             compresslevel=ZIP_LEVEL, allowZip64=True) as z:
            for entry in expected:
                with entry.open() as source, z.open(zip_info(entry), "w") as dest:
                    shutil.copyfileobj(source, dest, length=CHUNK_SIZE)
        result = verify_jar(temporary, expected)
        result["name"] = output.name
        result["hosts"] = host_ids
        temporary.rename(output)
    finally:
        temporary.unlink(missing_ok=True)
    print(f"{output.name}: {result['bytes']} bytes ({result['mib']:.4f} MiB)", flush=True)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--native-root", type=Path, required=True)
    parser.add_argument("--resource-zip", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--javac", default="javac")
    parser.add_argument("--license", action="append", default=[], metavar="[NAME=]PATH",
                        help="additional file/directory license input (fixed LLVM/Zig notices included automatically)")
    parser.add_argument("--allow-partial", action="store_true",
                        help="produce available single-host JARs even if hosts failed; never label a partial archive all-in-one")
    args = parser.parse_args()
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    native_root = args.native_root.resolve()
    resource_zip = args.resource_zip.resolve(strict=True)
    all_entries: dict[str, list[Entry]] = {}
    native_details = {}
    missing = {}
    for host in HOSTS:
        try:
            entries, details = native_entries(native_root, host)
            all_entries[host] = entries
            native_details[host] = details
        except (ValueError, OSError, struct.error, json.JSONDecodeError) as exc:
            if not args.allow_partial:
                raise
            missing[host] = str(exc)
            print(f"Skipping unavailable/invalid native host {host}: {exc}", flush=True)
    if not all_entries:
        missing_report = {
            "status": "no-validated-native-libraries",
            "missing_hosts": missing,
            "jars": [],
            "six_host_fat_jar_created": False,
        }
        (out / "summary.json").write_bytes(json_bytes(missing_report))
        print(json.dumps(missing_report, ensure_ascii=False, indent=2), flush=True)
        return 1
    if len(all_entries) != len(HOSTS) and not args.allow_partial:
        raise RuntimeError("all six platforms are required for all-in-one packaging")
    built = []
    with tempfile.TemporaryDirectory(prefix="gdcc-distribution-classes-") as temp, zipfile.ZipFile(resource_zip) as resource:
        classes, java = compile_classes(args.javac, Path(temp))
        shared, resource_details = resource_entries(resource, resource_zip)
        license = license_entries(args.license)
        common = [
            memory_entry("META-INF/MANIFEST.MF", "metadata", JAR_MANIFEST),
            *classes,
            *shared,
            *license,
        ]
        for host in HOSTS:
            if host in all_entries:
                filename = f"{JAR_BASENAME}-{host}.jar"
                built.append(build_jar(out / filename, [host], common, all_entries))
        if len(all_entries) == len(HOSTS):
            built.append(build_jar(out / f"{JAR_BASENAME}-all.jar", list(HOSTS), common, all_entries))
    report = {
        "status": "complete" if len(all_entries) == len(HOSTS) else "partial",
        "llvm_version": "20.1.8",
        "native_optimization": "-Os + ThinLTO (source-built, supplied native artifacts)",
        "compression": "ZIP_DEFLATED",
        "compression_level": ZIP_LEVEL,
        "resource_layout": "one flattened content-addressed payload and manifest per JAR",
        "native_layout": "META-INF/gdcc/native/<host>/<filename>",
        "native_hosts": native_details,
        "missing_hosts": missing,
        "six_host_fat_jar_created": len(all_entries) == len(HOSTS),
        "resources": resource_details,
        "java": java,
        "licenses": {
            "files": len(license),
            "uncompressed_bytes": sum(item.bytes for item in license),
            "entries": [item.name for item in license],
            "scope": "upstream notices provided for this size probe; not a complete redistribution/legal audit",
        },
        "jars": built,
        "limitations": [
            "Distribution-size probe, not final GDCC public API; host-specific JNI tests and dependency audits are separate.",
            "The resource pack is reconstructed from real GDCC target fixtures; it is not a comprehensive SDK for all foreign libraries.",
            "Native dependencies staged beside JNI, if any, are included; OS/system runtime dependencies still apply.",
            "A partial run only produces validated single-host JARs, never an alleged six-platform fat JAR.",
        ],
    }
    (out / "summary.json").write_bytes(json_bytes(report))
    (out / "SHA256SUMS").write_text(
        "".join(f"{jar['sha256']}  {jar['name']}\n" for jar in built),
        encoding="ascii",
    )
    print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
