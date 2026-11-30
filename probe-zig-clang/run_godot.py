#!/usr/bin/env python3
"""Load the independently linked real GDCC fixture into pinned native Godot."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile

from verify import parse_target, check_native_target, check_binary_header, VerificationError


VERSION = "4.5.2-stable"
PREFIX = "Godot_v" + VERSION
ASSETS = {
    ("linux", "x86_64"): (
        PREFIX + "_linux.x86_64.zip",
        "87f6e6be292929e363d15ed9052f277b2ba4e95ed994e1e099048097be2dfd03",
    ),
    ("linux", "aarch64"): (
        PREFIX + "_linux.arm64.zip",
        "97ad6d1b74020bd591520e4f8810c6a07451af75eefa0932f57daeb805124618",
    ),
    ("windows", "x86_64"): (
        PREFIX + "_win64.exe.zip",
        "3766090865330ab2a0ed33594520394b711c620b1378f9223904faeef60f2f14",
    ),
    ("windows", "aarch64"): (
        PREFIX + "_windows_arm64.exe.zip",
        "cedd4cb614a1c5c51ad1cd983b5d43c37e8c545ab9b397720edb885c1bd57538",
    ),
    ("macos", "x86_64"): (
        PREFIX + "_macos.universal.zip",
        "2a3f35cf5813b0d26e3f4c15dabc5e7c58407fceec7bae5291740772f72d141a",
    ),
    ("macos", "aarch64"): (
        PREFIX + "_macos.universal.zip",
        "2a3f35cf5813b0d26e3f4c15dabc5e7c58407fceec7bae5291740772f72d141a",
    ),
}
EXPECTED = ["GDCC_CASE_PASS::value=42", "GDCC_CASE_PASS::value=ARM64",
            "GDCC_CASE_PASS::value=true", "GDCC_PROJECT_PASS"]
EXTENSIONS = {"linux": "so", "windows": "dll", "macos": "dylib"}


def get_godot(os_name: str, arch: str, work: Path) -> Path:
    asset, expected_sha256 = ASSETS[(os_name, arch)]
    archive = work / asset
    folder = work / "godot-engine"
    folder.mkdir()
    url = f"https://github.com/godotengine/godot-builds/releases/download/{VERSION}/{asset}"
    print("Downloading pinned Godot:", url, flush=True)
    curl = shutil.which("curl.exe" if os_name == "windows" else "curl")
    if not curl:
        raise RuntimeError("curl executable not found")
    subprocess.run([curl, "-fL", "--retry", "3", "--connect-timeout", "30",
                    url, "-o", str(archive)], check=True, timeout=600)
    with archive.open("rb") as file:
        actual_sha256 = hashlib.file_digest(file, "sha256").hexdigest()
    if actual_sha256 != expected_sha256:
        raise RuntimeError(f"Godot release asset hash mismatch: {actual_sha256}")

    if os_name == "windows":
        with zipfile.ZipFile(archive) as payload:
            payload.extractall(folder)
        # The console wrapper is the official command-line entry point and
        # preserves stdout/stderr when running the otherwise GUI executable.
        candidates = list(folder.rglob("*_console.exe"))
        if len(candidates) != 1:
            raise RuntimeError(f"expected one Godot console executable, found {candidates}")
        binary = candidates[0]
    else:
        subprocess.run(["unzip", "-q", str(archive), "-d", str(folder)], check=True)
        if os_name == "macos":
            candidates = list(folder.rglob("Godot.app/Contents/MacOS/Godot"))
        else:
            binary_name = asset.removesuffix(".zip")
            candidates = list(folder.rglob(binary_name))
        if len(candidates) != 1:
            raise RuntimeError(f"expected one Godot executable, found {candidates}")
        binary = candidates[0]
        binary.chmod(binary.stat().st_mode | 0o111)
    return binary.resolve()


def prepare_project(source: Path, library: Path, work: Path, os_name: str) -> Path:
    """Preserve the checked-in project and generated C; stage only metadata."""
    project = work / "project"
    project.mkdir()
    for name in ("project.godot", "run.gd", "extension_list.cfg"):
        shutil.copy2(source / name, project / name)
    (project / ".godot").mkdir()
    shutil.copy2(project / "extension_list.cfg", project / ".godot" / "extension_list.cfg")
    (project / "bin").mkdir()
    shutil.copy2(library, project / "bin" / f"libgdcc_probe.{EXTENSIONS[os_name]}")
    # Use the same entry point and compatibility contract as godot/probe.gdextension.
    # All six mappings are explicit: no fallback to a fixture's prebuilt output.
    metadata = [
        "[configuration]", 'entry_symbol = "gdextension_entry"',
        'compatibility_minimum = "4.5"', "reloadable = true", "", "[libraries]",
    ]
    for platform, extension in EXTENSIONS.items():
        for variant in ("debug", "release"):
            for cpu in ("x86_64", "arm64"):
                metadata.append(f'{platform}.{variant}.{cpu} = "res://bin/libgdcc_probe.{extension}"')
    (project / "probe.gdextension").write_text("\n".join(metadata) + "\n", encoding="utf-8")
    return project


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--library", required=True, type=Path)
    parser.add_argument("--target", required=True)
    parser.add_argument("--project", type=Path, default=Path("godot"))
    parser.add_argument("--work", required=True, type=Path)
    args = parser.parse_args()
    arch, os_name, _ = parse_target(args.target)
    check_native_target(arch, os_name)
    library = args.library.resolve(strict=True)
    check_binary_header(library.read_bytes(), arch, os_name)
    work = args.work.resolve()
    work.mkdir(parents=True, exist_ok=True)
    if (work / "project").exists() or (work / "godot-engine").exists():
        raise RuntimeError(f"use a fresh work directory: {work}")
    project = prepare_project(args.project.resolve(strict=True), library, work, os_name)
    godot = get_godot(os_name, arch, work)
    version = subprocess.run([str(godot), "--version"], check=True, capture_output=True,
                             text=True, encoding="utf-8", errors="replace", timeout=30)
    version_text = version.stdout.strip()
    print("Native Godot version:", version_text, flush=True)
    if "4.5.2.stable" not in version_text:
        raise RuntimeError(f"unexpected Godot version: {version_text}")
    cmd = [str(godot), "--headless", "--path", str(project), "--script", "run.gd"]
    print("Running:", subprocess.list2cmdline(cmd), flush=True)
    result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", errors="replace", timeout=180)
    output = result.stdout or ""
    (work / "godot.log").write_text(output, encoding="utf-8")
    print(output, end="", flush=True)

    lines = {line.strip() for line in output.splitlines()}
    missing = [marker for marker in EXPECTED if marker not in lines]
    passed = result.returncode == 0 and not missing
    summary = {
        "target": args.target, "godot_version": version_text,
        "library": str(library), "library_bytes": library.stat().st_size,
        "exit_code": result.returncode, "markers": [m for m in EXPECTED if m in lines],
        "missing_markers": missing, "status": "passed" if passed else "failed",
    }
    (work / "godot-result.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, indent=2))
    if not passed:
        raise RuntimeError(f"Godot fixture failed: exit={result.returncode}, missing={missing}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, RuntimeError, VerificationError, subprocess.SubprocessError) as error:
        print(f"Godot verification FAILED: {error}", file=sys.stderr)
        raise SystemExit(1)
