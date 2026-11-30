#!/usr/bin/env python3
"""Replay the real GDCC cross-toolchain fixture through JNI instead of CLI tools.

The original extractor creates independent reference builds and, importantly,
a reusable target resource pack. All reference objects and libraries are
deleted before the Java process starts. Tests use an LLVM-enabled native JNI
library built separately; Python does not implement its compilation or linking.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "probe-zig-clang"))
from run_cross_matrix import TARGETS, SOURCES
from verify import check_native_target, parse_target

LINKER = {"linux": "ld.lld", "windows": "lld-link", "macos": "ld64.lld"}
OP_CLANG, OP_LLD, OP_FATAL, OP_EXIT, OP_SNAPSHOT = range(5)


@dataclass(frozen=True)
class Case:
    label: str
    op: int
    expected: str
    argv: tuple[str, ...] = ()

    def line(self) -> str:
        assert re.fullmatch(r"[a-zA-Z0-9_-]+", self.label)
        encoded = [base64.b64encode(arg.encode("utf-8")).decode("ascii")
                   for arg in self.argv]
        return "\t".join([self.label, str(self.op), self.expected, *encoded])


def write_json(path: Path, data: object) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def clean_env() -> dict[str, str]:
    env = os.environ.copy()
    for key in (
        "CPATH", "C_INCLUDE_PATH", "CPLUS_INCLUDE_PATH", "OBJC_INCLUDE_PATH",
        "LIBRARY_PATH", "INCLUDE", "LIB", "LIBPATH", "SDKROOT",
        "MACOSX_DEPLOYMENT_TARGET", "CL", "_CL_", "CCC_OVERRIDE_OPTIONS",
        "CC", "CXX", "ZIG_LIBC", "ZIG_LIB_DIR", "CFLAGS", "LDFLAGS",
        "JAVA_TOOL_OPTIONS", "JDK_JAVA_OPTIONS", "_JAVA_OPTIONS",
    ):
        env.pop(key, None)
    for key in list(env):
        if key.startswith("ZIG_"):
            env.pop(key, None)
    env["PYTHONUTF8"] = "1"
    return env


def run(command: list[str], cwd: Path, log: Path, timeout: float = 600,
        echo: bool = True) -> int:
    print("+", subprocess.list2cmdline(command), flush=True)
    log.parent.mkdir(parents=True, exist_ok=True)
    try:
        result = subprocess.run(command, cwd=cwd, env=clean_env(),
                                stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                encoding="utf-8", errors="replace", timeout=timeout)
        output = result.stdout or ""
        code = result.returncode
    except subprocess.TimeoutExpired as exc:
        output = exc.stdout or b""
        if isinstance(output, bytes):
            output = output.decode("utf-8", errors="replace")
        output += f"\nPROCESS TIMED OUT ({timeout} seconds)\n"
        code = 124
    log.write_text(output, encoding="utf-8")
    if echo:
        print(output, end="", flush=True)
    return code


def checked(command: list[str], cwd: Path, log: Path,
            timeout: float = 600) -> None:
    code = run(command, cwd, log, timeout)
    if code:
        raise RuntimeError(f"command failed (exit={code}): {command[0]}; log: {log}")


def fixture_commands(target_id: str, out: Path, tools: dict) -> tuple[dict, list[Case]]:
    triple, extension = TARGETS[target_id]
    _, os_name, _ = parse_target(triple)
    out.mkdir()
    fixture = REPO / "fixture"
    extra_sources = []
    compatibility_control = target_id == "windows-arm64"
    if compatibility_control:
        fixture = out / "win-arm64-fixture"
        checked([sys.executable, str(REPO / "probes/clang_zig_prepare_win_arm64_fixture.py"),
                 "--fixture", str(REPO / "fixture"), "--out", str(fixture)],
                REPO, out / "fixture-preparation.log")
        extra_sources.append(REPO / "probes/clang_zig_win_arm64_runtime.c")
    sources = [fixture / name for name in SOURCES] + extra_sources
    command = [
        sys.executable, str(REPO / "probe-zig-clang/extract_and_link.py"),
        "--zig", tools["zig"], "--clang", tools["clang"], "--lld", tools["lld"],
        "--target", triple, "--seed-source", str(REPO / "probe-zig-clang/probe.c"),
        "--output-basename", "libgdcc_probe", "--marker", "GDCC_PROJECT_PASS",
        "--out", str(out), "--cflag=-Wno-macro-redefined", "--cflag=-Wno-pointer-sign",
    ]
    for source in sources:
        command += ["--source", str(source)]
    for inc in (fixture, fixture / "include/gdcc", fixture / "include/godot"):
        command += ["--include", str(inc)]
    if os_name == "linux":
        command.append("--cflag=-D_DEFAULT_SOURCE=1")
    if os_name == "macos":
        command.append("--cflag=-D_DARWIN_C_SOURCE=1")
    checked(command, REPO, out / "cli-reference.log", timeout=900)
    summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    assert summary["seed_cache_deleted_before_independent_build"]
    artifact = out / summary["artifact"]
    objects = [out / name for name in summary["objects"]]
    compile_commands = summary["independent_compile_commands"]
    if len(objects) != len(compile_commands) or not objects:
        raise RuntimeError("expected one command per independent object")
    entry = {
        "target_id": target_id, "target": triple,
        "compatibility_control": compatibility_control,
        "status": "prepared", "artifact": str(artifact),
        "cli_reference_sha256": sha256(artifact),
        "cli_reference_bytes": artifact.stat().st_size,
        "object_paths": [str(path) for path in objects],
        "cli_object_hashes": [sha256(path) for path in objects],
        "staging_cache_deleted": True,
    }
    # Remove every final CLI-produced object and dynamic-library file, as well
    # as the Zig seed library; the JNI result cannot mistakenly validate one
    # of the earlier binaries. Keep the resource pack and source snapshots.
    for path in (artifact, out / summary["reference_artifact"], *objects):
        path.unlink()
        if path.exists():
            raise RuntimeError(f"reference output still exists: {path}")
    entry["deleted_reference_outputs"] = True
    cases = [Case(f"{target_id}-compile-{i:02d}", OP_CLANG, "ok", tuple(argv))
             for i, argv in enumerate(compile_commands)]
    # LLD's dispatch API selects linker flavor using argv[0], independent of
    # whether the CLI had a generic lld executable with -flavor.
    cases.append(Case(f"{target_id}-link", OP_LLD, "ok",
                      (LINKER[os_name], *summary["independent_link_args"])))
    return entry, cases


def write_plan(path: Path, cases: list[Case]) -> None:
    path.write_text("\n".join(case.line() for case in cases) + "\n", encoding="utf-8")


def read_results(protocol: Path, directory: Path, cases: list[Case]) -> dict:
    results = {}
    checks = {}
    alive = None
    stress = None
    directory.mkdir()
    lines = protocol.read_text(encoding="utf-8", errors="replace").splitlines() if protocol.is_file() else []
    for line in lines:
        columns = line.split("\t")
        if columns[0] == "JNI_RESULT" and len(columns) == 5:
            _, label, code, again, encoded = columns
            if label in results or not re.fullmatch(r"[a-zA-Z0-9_-]+", label):
                raise RuntimeError(f"invalid or duplicate JNI result label: {label}")
            diagnostics = base64.b64decode(encoded, validate=True)
            file = directory / (label + ".diagnostics.log")
            file.write_bytes(diagnostics)
            results[label] = {"code": int(code), "can_run_again": again == "true",
                              "diagnostic_bytes": len(diagnostics),
                              "diagnostics": str(file)}
            # Save decoded messages instead of requiring manual Base64 decoding.
            if diagnostics:
                print(f"[{label}] {diagnostics.decode('utf-8', 'replace')}", flush=True)
        elif columns[0] in ("JNI_CASE_OK", "JNI_CASE_FAIL") and len(columns) == 2:
            checks[columns[1]] = columns[0] == "JNI_CASE_OK"
        elif columns[0] == "JAVA_ALIVE" and len(columns) == 3:
            alive = {"cases": int(columns[1]), "failures": int(columns[2])}
        elif columns[0] == "JAVA_STRESS" and len(columns) == 5:
            stress = dict(zip(("iterations", "null_checks", "gc_requests", "checksum"),
                              map(int, columns[1:])))
    expected = {case.label for case in cases}
    # Require every result *and* every Java assertion to be present.
    labels_ok = set(results) == expected and set(checks) == expected
    passed = (labels_ok and all(checks.values())
              and alive == {"cases": len(cases), "failures": 0})
    for label, result in results.items():
        result["java_assertion_passed"] = checks.get(label, False)
    return {"passed": passed, "java_alive": alive, "java_stress": stress, "results": results,
            "missing_results": sorted(expected - set(results)),
            "missing_checks": sorted(expected - set(checks))}


def run_plan(name: str, cases: list[Case], java: str, classes: Path,
             library: Path, out: Path, *, jit: bool = False,
             require_signal_clean: bool = False, stress: bool = False) -> dict:
    directory = out / name
    directory.mkdir()
    plan = directory / "plan.tsv"
    write_plan(plan, cases)
    log = directory / "java.log"
    protocol = directory / "protocol.tsv"
    # Stock CRC is tested in interpreted Java only; patched builds may
    # explicitly require normal JIT and stress Java execution concurrently.
    jvm_args = ["-Xcheck:jni", "--enable-native-access=ALL-UNNAMED"]
    if not jit:
        jvm_args.insert(0, "-Xint")
    if stress:
        jvm_args.extend(["-Dgdcc.probe.stress=true", "-Xmx256m"])
    code = run([java, *jvm_args, "-cp", str(classes), "Probe",
                str(library), str(plan), str(protocol)],
               directory, log, timeout=600, echo=False)
    report = read_results(protocol, directory / "results", cases)
    report.update(exit_code=code, plan=str(plan), log=str(log), protocol=str(protocol))
    console = log.read_text(encoding="utf-8", errors="replace")
    report["jni_warnings_detected"] = "WARNING in native method" in console
    report["signal_handler_warnings"] = sorted(set(re.findall(
        r"Warning: (SIG\w+) handler modified!", console)))
    report["protocol_assertions_passed"] = report["passed"]
    before, after = (report["results"].get(label)
                     for label in ("signal-before", "signal-after"))
    report["signal_snapshots_equal"] = (
        Path(before["diagnostics"]).read_bytes() == Path(after["diagnostics"]).read_bytes()
        if before and after else None)
    report["passed"] &= code == 0 and not report["jni_warnings_detected"]
    if stress:
        observed = report["java_stress"] or {}
        report["passed"] &= (observed.get("iterations", 0) > 0
                             and observed.get("null_checks", 0) > 0
                             and observed.get("gc_requests", 0) > 0)
    if require_signal_clean:
        report["passed"] &= (report["signal_snapshots_equal"] is True
                             and not report["signal_handler_warnings"])
    if not report["passed"]:
        print(f"Java plan {name} failed; inspect {log}", file=sys.stderr, flush=True)
    write_json(directory / "result.json", report)
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--native-lib", type=Path, required=True)
    parser.add_argument("--tools", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--java", default="java")
    parser.add_argument("--javac", default="javac")
    parser.add_argument("--target", action="append", choices=TARGETS,
                        help="Restrict local experiments; default covers all six targets")
    parser.add_argument("--skip-godot", action="store_true",
                        help="Skip native Godot execution (incomplete local experiment)")
    parser.add_argument("--jit", action="store_true",
                        help="Use normal HotSpot JIT + background Java/GC stress (patched build)")
    parser.add_argument("--require-signal-clean", action="store_true",
                        help="Fail if snapshot differs or HotSpot reports modified handlers")
    parser.add_argument("--repeat", type=int, default=0,
                        help="Additional tiny C object + ELF link repetitions in normal JVM")
    args = parser.parse_args()
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    library = args.native_lib.resolve(strict=True)
    tools = json.loads(args.tools.read_text(encoding="utf-8"))
    targets = args.target or list(TARGETS)
    if len(set(targets)) != len(targets):
        parser.error("targets must be unique")
    host = tools["host"]
    host_arch, host_os, _ = parse_target(TARGETS[host][0])
    check_native_target(host_arch, host_os)
    classes = out / "classes"
    classes.mkdir()
    # Resolve executable paths once: test plans run with a fresh working
    # directory, not the repository cwd.
    java = shutil.which(args.java)
    javac = shutil.which(args.javac)
    if java is None or javac is None:
        raise RuntimeError("both java and javac are required")
    java, javac = str(Path(java).resolve()), str(Path(javac).resolve())
    checked([javac, "-encoding", "UTF-8", "-d", str(classes),
             str(Path(__file__).with_name("Probe.java"))],
            REPO, out / "javac.log", timeout=120)
    checked([java, "-version"], REPO, out / "java-version.log", timeout=30)
    entries = []
    good_cases = []
    for target in targets:
        start = time.monotonic()
        print(f"\n=== Extract/reference: {host} -> {target} ===", flush=True)
        try:
            entry, cases = fixture_commands(target, out / target, tools)
            good_cases.extend(cases)
        except (OSError, RuntimeError, ValueError, KeyError, AssertionError) as exc:
            entry = {"target_id": target, "target": TARGETS[target][0],
                     "status": "failed", "stage": "cli-reference", "error": str(exc)}
            print(f"{target}: {exc}", file=sys.stderr, flush=True)
        entry["extraction_seconds"] = round(time.monotonic() - start, 2)
        entries.append(entry)
        write_json(out / "targets-progress.json", entries)

    # Ordinary errors should not poison a compiler service. Both bad commands
    # have their own output paths, so no valid output can be reused by accident.
    bad_source = out / "intentionally_invalid.c"
    bad_source.write_text("int this_is_invalid( {\n", encoding="utf-8")
    bad_compile = Case("bad-c-syntax", OP_CLANG, "error", (
        tools["clang"], "--no-default-config", "-x", "c", "-c", str(bad_source),
        "-o", str(out / "invalid.o"),
    ))
    bad_link = Case("missing-elf-object", OP_LLD, "error", (
        "ld.lld", "-shared", "-o", str(out / "missing.so"),
        str(out / "does_not_exist.o"),
    ))
    if not good_cases:
        print("No reference builds available; negative and fatal cases will still run.",
              file=sys.stderr)
    # Controlled tiny translation unit, no system headers or runtime calls,
    # used to increase repeated JNI call coverage. Select an explicit ELF
    # target so the exact same compile/link operation works on all host OSes.
    repeated = []
    if args.repeat:
        if args.repeat < 0 or args.repeat > 500:
            parser.error("--repeat is limited to 0..500")
        repeat_target = f"{host_arch}-unknown-linux-gnu"
        source = out / "repeat.c"
        source.write_text("int gdcc_repeat(void) { return 42; }\n", encoding="utf-8")
        obj = out / "repeat.o"
        so = out / "repeat.so"
        for i in range(args.repeat):
            repeated += [
                Case(f"repeat-{i:03d}-compile", OP_CLANG, "ok",
                     (tools["clang"], "--no-default-config", "-target", repeat_target,
                      "-x", "c", "-O2", "-fPIC", "-c", str(source), "-o", str(obj))),
                Case(f"repeat-{i:03d}-link", OP_LLD, "ok",
                     ("ld.lld", "-shared", "--no-undefined", str(obj), "-o", str(so))),
            ]
    normal_cases = [
        Case("signal-before", OP_SNAPSHOT, "snapshot"),
        bad_compile, bad_link,
        *good_cases,
        *repeated,
        Case("bad-c-after-success", OP_CLANG, "error", bad_compile.argv),
        Case("bad-link-after-success", OP_LLD, "error", bad_link.argv),
        Case("signal-after", OP_SNAPSHOT, "snapshot"),
    ]
    # At least one successful replay follows the errors in the same JVM.
    # The final bad cases also show that later reuse does not hide diagnostics.
    normal = run_plan("normal-jvm", normal_cases, java, classes, library, out,
                      jit=args.jit, require_signal_clean=args.require_signal_clean,
                      stress=args.jit)
    # Fatal controls are separate, disposable JVMs. A real crash is not tested
    # inside any JVM whose successful outputs are relied on later.
    fatal_reports = {}
    # A real LLD error path (not just a synthetic LLVM fatal call): Mach-O
    # disallows -undefined warning in its default two-level namespace. LLVM
    # 20.1.8 reports this via lld's fatal(), so canRunAgain must be false.
    macho_entry = next((x for x in entries if x["target_id"] == "macos-x64"
                        and x["status"] == "prepared"), None)
    macho_object = ()
    if macho_entry:
        candidate = Path(macho_entry["object_paths"][0])
        if candidate.is_file():
            macho_object = (str(candidate),)
    lld_fatal_argv = ("ld64.lld", "-dylib", "-arch", "x86_64",
                      "-platform_version", "macos", "11.0", "15.5",
                      "-undefined", "warning", "-o", str(out / "fatal-macho.dylib"),
                      *macho_object)
    for name, trigger in (
        ("fatal-jvm", Case("trigger", OP_FATAL, "fatal")),
        ("exit-jvm", Case("trigger", OP_EXIT, "fatal")),
        ("lld-fatal-jvm", Case("trigger", OP_LLD, "fatal", lld_fatal_argv)),
    ):
        fatal_reports[name] = run_plan(name, [
            Case("signal-before", OP_SNAPSHOT, "snapshot"),
            trigger,
            Case("poison-reject-clang", OP_CLANG, "poisoned", bad_compile.argv),
            Case("poison-reject-lld", OP_LLD, "poisoned", bad_link.argv),
            Case("signal-after", OP_SNAPSHOT, "snapshot"),
        ], java, classes, library, out, jit=args.jit,
            require_signal_clean=args.require_signal_clean)

    # Validate final binaries using the previous inspection helper. All six
    # static checks are performed even though Godot can only load the host's
    # binary in this CI job.
    for entry in entries:
        if entry["status"] != "prepared":
            continue
        target_id = entry["target_id"]
        directory = out / target_id
        artifact = Path(entry["artifact"])
        labels = [case.label for case in good_cases
                  if case.label.startswith(target_id + "-")]
        failed = [label for label in labels
                  if not normal["results"].get(label, {}).get("java_assertion_passed")]
        entry["jni_labels"] = labels
        entry["failed_labels"] = failed
        try:
            if failed or not artifact.is_file():
                raise RuntimeError(f"JNI replay failed or artifact missing: {failed}")
            objects = [Path(path) for path in entry["object_paths"]]
            if not all(path.is_file() for path in objects):
                raise RuntimeError("JNI did not produce all independent objects")
            entry["jni_object_hashes"] = [sha256(path) for path in objects]
            entry["jni_sha256"] = sha256(artifact)
            entry["jni_bytes"] = artifact.stat().st_size
            entry["binary_equals_cli_reference"] = (
                entry["jni_sha256"] == entry["cli_reference_sha256"]
            )
            checked([sys.executable, str(REPO / "probe-zig-clang/verify.py"),
                     "--library", str(artifact), "--target", entry["target"],
                     "--symbol", "gdextension_entry", "--llvm-readobj",
                     tools["llvm_readobj"]], REPO, directory / "jni-inspection.log")
            entry["status"] = "passed"
        except (OSError, RuntimeError) as exc:
            entry["status"] = "failed"
            entry["stage"] = "jni-replay"
            entry["error"] = str(exc)
            print(f"{target_id}: {exc}", file=sys.stderr, flush=True)
        write_json(directory / "jni-result.json", entry)

    native = {"status": "not-run", "target_id": host}
    active = next((entry for entry in entries if entry["target_id"] == host
                   and entry["status"] == "passed"), None)
    if not args.skip_godot and active is not None:
        code = run([sys.executable, str(REPO / "probe-zig-clang/run_godot.py"),
                    "--library", active["artifact"], "--target", active["target"],
                    "--project", str(REPO / "godot"), "--work", str(out / "godot")],
                   REPO, out / "godot.log", timeout=900)
        native["status"] = "passed" if code == 0 else "failed"
        native["exit_code"] = code
    elif not args.skip_godot:
        native["status"] = "failed"
        native["error"] = "host-target JNI binary not produced"

    passed = all(entry["status"] == "passed" for entry in entries)
    passed &= normal["passed"] and all(x["passed"] for x in fatal_reports.values())
    passed &= args.skip_godot or native["status"] == "passed"
    summary = {
        "status": "passed" if passed else "failed",
        "host": host, "native_library": str(library),
        "native_library_sha256": sha256(library),
        "native_library_bytes": library.stat().st_size,
        "targets": entries, "normal_jvm": normal, **fatal_reports,
        "native_godot": native,
        "scope": {
            "java_mode": (["-Xint"] if not args.jit else []) + ["-Xcheck:jni", "--enable-native-access=ALL-UNNAMED"],
            "require_signal_clean": args.require_signal_clean,
            "additional_repeats": args.repeat,
            "background_java_stress": args.jit,
            "real_segmentation_fault_recovery_claimed": False,
            "all_six_targets": len(targets) == len(TARGETS),
            "godot_skipped": args.skip_godot,
        },
    }
    write_json(out / "jni-probe-summary.json", summary)
    print(json.dumps(summary, indent=2, ensure_ascii=False), flush=True)
    return 0 if passed else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        print(f"JNI probe failed: {exc}", file=sys.stderr, flush=True)
        raise SystemExit(1)
