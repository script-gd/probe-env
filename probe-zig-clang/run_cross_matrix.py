#!/usr/bin/env python3
"""Build the real GDCC fixture on one native host for all six target platforms."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

from verify import check_native_target, parse_target

TARGETS = {
    "linux-x64": ("x86_64-linux-gnu.2.17", "so"),
    "linux-arm64": ("aarch64-linux-gnu.2.17", "so"),
    "windows-x64": ("x86_64-windows-gnu", "dll"),
    "windows-arm64": ("aarch64-windows-gnu", "dll"),
    "macos-x64": ("x86_64-macos.11.0", "dylib"),
    "macos-arm64": ("aarch64-macos.11.0", "dylib"),
}

SOURCES = (
    "entry.c",
    "include/godot/godot_binding.c",
    "include/gdcc/minicoro.c",
    "include/gdcc/gdcc_coroutine.c",
    "include/gdcc/gdcc_hrx.c",
)


def execute(command: list[str], cwd: Path, log: Path) -> int:
    """Stream subprocess output into a per-pair log and the Actions console."""
    print("+", subprocess.list2cmdline(command), flush=True)
    with log.open("w", encoding="utf-8") as stream:
        stream.write(subprocess.list2cmdline(command) + "\n")
        stream.flush()
        with subprocess.Popen(command, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, encoding="utf-8", errors="replace",
                              env={**os.environ, "PYTHONUTF8": "1"}, bufsize=1) as process:
            assert process.stdout is not None
            for line in process.stdout:
                print(line, end="", flush=True)
                stream.write(line)
                stream.flush()
            return process.wait()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=True, choices=TARGETS)
    parser.add_argument("--tools", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--target", choices=TARGETS, action="append",
                        help="Build just these targets; default is all six.")
    args = parser.parse_args()
    host_arch, host_os, _ = parse_target(TARGETS[args.host][0])
    check_native_target(host_arch, host_os)
    repo = Path(__file__).resolve().parent.parent
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    tools = json.loads(args.tools.read_text(encoding="utf-8"))
    if tools["host"] != args.host:
        raise RuntimeError("tool manifest host mismatch")
    entries = []
    for target_id in args.target or TARGETS:
        triple, extension = TARGETS[target_id]
        target_dir = out / target_id
        target_dir.mkdir()
        log = target_dir / "matrix-build.log"
        log.touch()
        print(f"\n===== {args.host} -> {target_id} =====", flush=True)
        start = time.monotonic()
        entry = {"host": args.host, "target_id": target_id, "target": triple,
                 "status": "failed", "compatibility_control": target_id == "windows-arm64"}
        try:
            fixture = repo / "fixture"
            sources = []
            if target_id == "windows-arm64":
                fixture = out / "win-arm64-fixture"
                result = execute([sys.executable, str(repo / "probes/clang_zig_prepare_win_arm64_fixture.py"),
                                  "--fixture", str(repo / "fixture"), "--out", str(fixture)],
                                 repo, target_dir / "fixture-preparation.log")
                if result:
                    raise RuntimeError(f"fixture preparation exited {result}")
            sources = [fixture / name for name in SOURCES]
            if target_id == "windows-arm64":
                sources.append(repo / "probes/clang_zig_win_arm64_runtime.c")
            command = [sys.executable, str(repo / "probe-zig-clang/extract_and_link.py"),
                       "--zig", tools["zig"], "--clang", tools["clang"], "--lld", tools["lld"],
                       "--target", triple, "--seed-source", str(repo / "probe-zig-clang/probe.c"),
                       "--output-basename", "libgdcc_probe", "--marker", "GDCC_PROJECT_PASS",
                       "--out", str(target_dir),
                       "--cflag=-Wno-macro-redefined", "--cflag=-Wno-pointer-sign"]
            for source in sources:
                command += ["--source", str(source)]
            for inc in (fixture, fixture / "include/gdcc", fixture / "include/godot"):
                command += ["--include", str(inc)]
            if target_id.startswith("linux-"):
                command.append("--cflag=-D_DEFAULT_SOURCE=1")
            if target_id.startswith("macos-"):
                command.append("--cflag=-D_DARWIN_C_SOURCE=1")
            result = execute(command, repo, log)
            if result:
                raise RuntimeError(f"resource/compile/link phase exited {result}")
            library = target_dir / f"libgdcc_probe.{extension}"
            result = execute([sys.executable, str(repo / "probe-zig-clang/verify.py"),
                              "--library", str(library), "--target", triple,
                              "--symbol", "gdextension_entry", "--llvm-readobj", tools["llvm_readobj"]],
                             repo, target_dir / "inspection.log")
            if result:
                # Do not publish unverified artifacts.
                library.unlink(missing_ok=True)
                raise RuntimeError(f"static verification exited {result}")
            entry["status"] = "passed"
            entry["size_bytes"] = library.stat().st_size
            entry["sha256"] = __import__("hashlib").sha256(library.read_bytes()).hexdigest()
        except (RuntimeError, OSError, ValueError, KeyError) as exc:
            entry["error"] = str(exc)
            # Each pair is independent. Continue so one failed target does not
            # hide the other five targets or discard their evidence.
            print(f"PAIR FAILED: {exc}", file=sys.stderr, flush=True)
        finally:
            entry["elapsed_seconds"] = round(time.monotonic() - start, 2)
            entries.append(entry)
            (target_dir / "matrix-result.json").write_text(json.dumps(entry, indent=2) + "\n", encoding="utf-8")
            # The original script has already proved it did not use the seed
            # cache. Remove the working target pack only after all checks;
            # retain summary.json and logs, but do not distribute SDK/stubs.
            pack = target_dir / "pack"
            if pack.is_dir():
                shutil.rmtree(pack, ignore_errors=False)
    summary = {"host": args.host, "tools": tools, "pairs": entries}
    (out / "matrix-summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, indent=2), flush=True)
    return 0 if entries and all(entry["status"] == "passed" for entry in entries) else 1


if __name__ == "__main__":
    raise SystemExit(main())
