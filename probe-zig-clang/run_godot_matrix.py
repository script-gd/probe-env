#!/usr/bin/env python3
"""Run every producer-host's GDCC artifact on one native target Godot runner.

The pinned Godot archive is downloaded, verified and extracted once per target.
Each library is tested in a new Godot project/process, and a failing or missing
artifact cannot prevent the remaining producer hosts from being reported.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys

from run_godot import EXPECTED, EXTENSIONS, get_godot, prepare_project
from verify import check_binary_header, check_native_target, parse_target, VerificationError


HOST_IDS = (
    "linux-x64", "linux-arm64", "windows-x64", "windows-arm64",
    "macos-x64", "macos-arm64",
)
ARTIFACT_PREFIX = "matrix-binary"
RESULT_FILE = "godot-matrix-result.json"


def write_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def target_id(arch: str, os_name: str) -> str:
    return f"{os_name}-{'x64' if arch == 'x86_64' else 'arm64'}"


def expected_libraries(artifacts: Path, target: str, extension: str,
                       hosts: tuple[str, ...]) -> dict[str, Path]:
    return {
        host: artifacts / f"{ARTIFACT_PREFIX}-{host}-{target}" / f"libgdcc_probe.{extension}"
        for host in hosts
    }


def parse_explicit_libraries(values: list[str], hosts: tuple[str, ...]) -> dict[str, Path]:
    paths: dict[str, Path] = {}
    for value in values:
        host, separator, path = value.partition("=")
        if not separator or not path or host not in hosts or host in paths:
            raise ValueError(f"expected a unique HOST=PATH for an expected producer host, got {value!r}")
        paths[host] = Path(path)
    return paths


def native_godot_version(godot: Path) -> str:
    version = subprocess.run([str(godot), "--version"], check=True, capture_output=True,
                             text=True, encoding="utf-8", errors="replace", timeout=30)
    version_text = version.stdout.strip()
    if "4.5.2.stable" not in version_text:
        raise RuntimeError(f"unexpected Godot version: {version_text}")
    return version_text


def output_text(value: str | bytes | None) -> str:
    # TimeoutExpired.output can contain bytes even with subprocess text=True.
    return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else (value or "")


def record_failure(record: dict, stage: str, error: str, status: str = "failed") -> None:
    record.update(status=status, stage=stage, error=error)


def test_library(godot: Path, source: Path, library: Path, work: Path,
                 os_name: str, result: dict) -> None:
    output = ""
    try:
        project = prepare_project(source, library, work, os_name)
        cmd = [str(godot), "--headless", "--path", str(project), "--script", "run.gd"]
        print("Running:", subprocess.list2cmdline(cmd), flush=True)
        result["command"] = cmd
    except (OSError, RuntimeError, ValueError) as exc:
        record_failure(result, "project-preparation", str(exc))
    else:
        try:
            process = subprocess.run(cmd, cwd=work, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     text=True, encoding="utf-8", errors="replace", timeout=180)
            output = process.stdout or ""
            result["exit_code"] = process.returncode
        except subprocess.TimeoutExpired as exc:
            output = output_text(exc.output)
            record_failure(result, "godot-run", f"Godot timed out after {exc.timeout} seconds")
        except (OSError, subprocess.SubprocessError) as exc:
            record_failure(result, "godot-run", str(exc))
        else:
            lines = {line.strip() for line in output.splitlines()}
            missing = [marker for marker in EXPECTED if marker not in lines]
            if process.returncode == 0 and not missing:
                result.update(status="passed", stage="godot-run")
            else:
                record_failure(result, "godot-run",
                               f"Godot exit={process.returncode}, missing markers={missing}")

    (work / "godot.log").write_text(output, encoding="utf-8")
    lines = {line.strip() for line in output.splitlines()}
    result["markers"] = [marker for marker in EXPECTED if marker in lines]
    result["missing_markers"] = [marker for marker in EXPECTED if marker not in lines]
    print(output, end="", flush=True)


def run_matrix(target: str, work: Path, project: Path, libraries: dict[str, Path],
               hosts: tuple[str, ...] = HOST_IDS) -> dict:
    arch, os_name, _ = parse_target(target)
    check_native_target(arch, os_name)
    target_name = target_id(arch, os_name)
    work = work.resolve()
    work.mkdir(parents=True, exist_ok=True)
    if any((work / name).exists() for name in ("cases", "godot-engine", RESULT_FILE)):
        raise RuntimeError(f"use a fresh work directory: {work}")
    cases = work / "cases"
    cases.mkdir()
    project = project.resolve()
    records: list[dict] = []
    valid_libraries: dict[str, Path] = {}

    for host in hosts:
        case = cases / host
        case.mkdir()
        library = libraries.get(host)
        record = {
            "producer_host": host,
            "target": target,
            "target_id": target_name,
            "artifact_name": f"{ARTIFACT_PREFIX}-{host}-{target_name}",
            "library": str(library.resolve()) if library else None,
            "library_bytes": None,
            "library_sha256": None,
            "exit_code": None,
            "markers": [],
            "missing_markers": list(EXPECTED),
            "status": "pending",
            "stage": "binary-header",
            "log": f"cases/{host}/godot.log",
            "result_file": f"cases/{host}/godot-result.json",
        }
        records.append(record)
        if library is None or not library.is_file():
            record_failure(record, "artifact-discovery", "required producer artifact missing", status="missing")
            continue
        try:
            library = library.resolve(strict=True)
            binary = library.read_bytes()
            record["library_bytes"] = len(binary)
            record["library_sha256"] = hashlib.sha256(binary).hexdigest()
            check_binary_header(binary, arch, os_name)
            valid_libraries[host] = library
        except (OSError, VerificationError, ValueError) as exc:
            record_failure(record, "binary-header", str(exc))

    godot = None
    version_text = None
    setup_error = None
    if valid_libraries:
        try:
            godot = get_godot(os_name, arch, work)
            version_text = native_godot_version(godot)
            print("Native Godot version:", version_text, flush=True)
        except (OSError, RuntimeError, subprocess.SubprocessError, ValueError) as exc:
            setup_error = str(exc)
            print("Godot setup FAILED:", setup_error, file=sys.stderr, flush=True)

    for record in records:
        host = record["producer_host"]
        case = cases / host
        if record["status"] == "pending":
            print(f"=== {host} -> {target_name} ===", flush=True)
            if setup_error is not None or godot is None:
                record_failure(record, "godot-setup", setup_error or "Godot not available")
            else:
                test_library(godot, project, valid_libraries[host], case, os_name, record)
        if not (case / "godot.log").exists():
            (case / "godot.log").write_text(
                f"Godot not run: {record.get('stage')}: {record.get('error', '')}\n", encoding="utf-8"
            )
        record["godot_version"] = version_text
        write_json(case / "godot-result.json", record)
        print(f"{host} -> {target_name}: {record['status']}", flush=True)
        if record.get("error"):
            print(record["error"], file=sys.stderr, flush=True)

    counts = {status: sum(record["status"] == status for record in records)
              for status in ("passed", "failed", "missing")}
    summary = {
        "status": "passed" if counts["passed"] == len(hosts) else "failed",
        "target": target,
        "target_id": target_name,
        "godot_version": version_text,
        "godot_setup_error": setup_error,
        "expected_producer_hosts": list(hosts),
        "expected_count": len(hosts),
        "counts": counts,
        "results": records,
    }
    write_json(work / RESULT_FILE, summary)
    print(json.dumps(summary, indent=2, ensure_ascii=False), flush=True)
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", required=True, help="Zig target triple")
    parser.add_argument("--project", type=Path, default=Path("godot"))
    parser.add_argument("--work", required=True, type=Path)
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--artifacts", type=Path,
                        help="Download root containing matrix-binary-HOST-TARGET directories")
    inputs.add_argument("--library", action="append", default=[], metavar="HOST=PATH",
                        help="Explicit producer library path, repeatable for local use")
    parser.add_argument("--expected-host", action="append", choices=HOST_IDS,
                        help="Override expected producer hosts for a smaller local matrix (default: all six)")
    args = parser.parse_args()
    hosts = tuple(args.expected_host or HOST_IDS)
    if len(hosts) != len(set(hosts)):
        parser.error("--expected-host values must be unique")
    arch, os_name, _ = parse_target(args.target)
    paths = (
        expected_libraries(args.artifacts, target_id(arch, os_name), EXTENSIONS[os_name], hosts)
        if args.artifacts is not None else parse_explicit_libraries(args.library, hosts)
    )
    summary = run_matrix(args.target, args.work, args.project, paths, hosts)
    return 0 if summary["status"] == "passed" else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        print(f"Godot matrix verification FAILED: {error}", file=sys.stderr)
        raise SystemExit(1)
