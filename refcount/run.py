#!/usr/bin/env python3
"""Run built native RefCounted probes: python refcount/run.py --matrix PLATFORM."""
import csv
import json
import math
import os
import platform
from pathlib import Path
from statistics import median
import subprocess
import sys

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "results"
PROCESSES = range(1, 6)
ROUNDS = range(20)
VARIANTS = ("editor", "debug", "release")
# The original editor-only archive is a separate, five-mode dataset.
MODES = ("ptrcall", "engine", "guarded", "hybrid", "pinned")
WORKLOADS = (("1", "hot"), ("1", "random"), ("2", "hot"), ("2", "random"), ("mix", "random"))
GROUPS = [(rc, access, mode) for rc, access in WORKLOADS for mode in MODES
          if mode != "pinned" or rc == "2"]


MATRIX_MODES = ("ptrcall", "engine", "guarded", "hybrid", "counted", "pinned")
MATRIX_GROUPS = [(rc, access, mode) for rc, access in WORKLOADS for mode in MATRIX_MODES
                 if mode != "pinned" or rc == "2"]


def cpu_name():
    try:
        if sys.platform == "win32":
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as key:
                return winreg.QueryValueEx(key, "ProcessorNameString")[0].strip()
        if sys.platform == "darwin":
            return subprocess.check_output(["sysctl", "-n", "machdep.cpu.brand_string"],
                                           text=True).strip()
        # Hosted Linux ARM guests may expose only implementer and part numbers.
        block = Path("/proc/cpuinfo").read_text().split("\n\n", 1)[0]
        fields = dict((k.strip(), v.strip()) for k, _, v in
                      (line.partition(":") for line in block.splitlines()))
        if "model name" in fields:
            return fields["model name"]
        if "CPU part" in fields:
            return "ARM implementer {} part {}".format(fields.get("CPU implementer"), fields["CPU part"])
    except (OSError, subprocess.CalledProcessError):
        pass
    return platform.processor() or platform.machine()


def parse(log, groups=GROUPS):
    lines = log.splitlines()
    loc = [s for s in lines if s.startswith("RC_LOC,")]
    if len(loc) != 1 or not loc[0][7:].strip():
        raise ValueError("expected one nonempty RC_LOC line")
    if lines.count("RC_CHECKS_OK") != 1:
        raise ValueError("probe checks did not complete")
    for label in ("baseline 1 all methods verified +1/-1", "baseline 2 all methods verified +0/-0"):
        if label not in log:
            raise ValueError("missing callback check " + label)

    times = {k: {} for k in groups}
    for line in lines:
        if not line.startswith("RC,"):
            continue
        _, rc, access, mode, index, ns = line.split(",")
        key = ("mix" if rc == "0" else rc, access, mode)
        index, ns = int(index), float(ns)
        if (key not in times or index not in ROUNDS or index in times[key]
                or not math.isfinite(ns) or ns <= 0):
            raise ValueError("unexpected, duplicate or invalid sample " + line)
        times[key][index] = ns
    for k, samples in times.items():
        if len(samples) != len(ROUNDS):
            raise ValueError(f"missing rounds for {k}: {sorted(set(ROUNDS) - samples.keys())}")
    return loc[0], times


def measure(exe, variant, arch, n):
    smoke = n == 0
    path = OUT / variant / ("smoke.log" if smoke else f"process-{n}.log")
    path.unlink(missing_ok=True)
    # Templates can force cwd to the executable directory and reject --path.
    # --single-threaded-scene is an editor-only option. All timings run in
    # the synchronous extension initialization callback on a single thread.
    cmd = [str(exe), "--headless", "--quit"]
    cwd = exe.parent
    if variant == "editor":
        cwd = ROOT
        cmd.extend(["--single-threaded-scene", "--path", "."])
    env = dict(os.environ, GD_RC_LOG=str(path), GD_RC_VARIANT=variant, GD_RC_ARCH=arch)
    env.pop("GD_RC_SMOKE", None)
    if smoke:
        env["GD_RC_SMOKE"] = "1"
    # The probe writes to a separate stream, including on Windows GUI builds.
    with path.with_suffix(".stdout").open("wb") as stream:
        try:
            p = subprocess.run(cmd, cwd=cwd, env=env, stdout=stream, stderr=subprocess.STDOUT,
                               timeout=60 if smoke else 240)
        except subprocess.TimeoutExpired:
            print(f"Timed out: {variant} {path.name}", file=sys.stderr)
            raise
    log = path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""
    try:
        p.check_returncode()
        return parse(log, () if smoke else MATRIX_GROUPS)
    except (ValueError, subprocess.CalledProcessError):
        print(f"{variant} {path.name} failed, exit={p.returncode}, probe log tail:\n{log[-2000:]}",
              file=sys.stderr)
        print("Godot stdout/stderr tail:\n" +
              path.with_suffix(".stdout").read_text(encoding="utf8", errors="replace")[-4000:],
              file=sys.stderr)
        raise
    finally:
        # Keep only diagnostic streams for failed processes.
        if p.returncode == 0 and "RC_CHECKS_OK" in log:
            path.with_suffix(".stdout").unlink(missing_ok=True)


def summarize(meta, processes):
    variant = meta["variant"]
    label = meta["platform"]
    folder = OUT / variant
    groups = {k: [] for k in MATRIX_GROUPS}
    with (folder / "samples.csv").open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["platform", "process", "base_refs", "access", "mode", "round", "ns_per_pair"])
        for n in PROCESSES:
            for k, samples in processes[n].items():
                groups[k].append(median(samples.values()))
                writer.writerows([label, n, *k, i, samples[i]] for i in ROUNDS)

    (folder / "metadata.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    with (folder / "summary.csv").open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["platform", "base_refs", "access", "mode", "median_ns_per_pair",
                         "speedup_vs_ptrcall", "min_process_median", "max_process_median"]
                        + [f"process_{n}" for n in PROCESSES])
        for k, t in groups.items():
            med = median(t)
            speedup = median(groups[k[:2] + ("ptrcall",)]) / med
            row = [label, *k, *(f"{v:.6f}" for v in (med, speedup, min(t), max(t)))]
            print("RC_SUMMARY", variant, *row, sep=",")
            writer.writerow([*row, *(f"{v:.6f}" for v in t)])


def main(label):
    engines = json.loads((ROOT / "runtime" / "engines.json").read_text(encoding="utf8"))
    arch = {"x64": "x86_64", "arm64": "arm64"}[label.rsplit("-", 1)[-1]]
    OUT.mkdir(exist_ok=True)
    (OUT / ".gdignore").touch()
    affinity = None
    if hasattr(os, "sched_setaffinity"):
        affinity = min(os.sched_getaffinity(0))
        os.sched_setaffinity(0, {affinity})
    common = dict(platform=label, os=platform.platform(), machine=platform.machine(),
                  cpu=cpu_name(), pinned_cpu=affinity, processes=len(PROCESSES),
                  rounds=len(ROUNDS), groups=len(MATRIX_GROUPS))
    info, failures = {}, []
    for variant in VARIANTS:
        folder = OUT / variant
        folder.mkdir(exist_ok=True)
        for filename in ("samples.csv", "summary.csv", "metadata.json", "smoke.log",
                         *(f"process-{i}.log" for i in PROCESSES)):
            (folder / filename).unlink(missing_ok=True)
        try:
            exe = Path(engines[variant]).resolve(strict=True)
            smoke_loc, _ = measure(exe, variant, arch, 0)
            info[variant] = dict(common, variant=variant, engine=exe.name, smoke=smoke_loc, locators=[])
            print("RC_META," + json.dumps(info[variant], separators=(",", ":")), flush=True)
        except (KeyError, OSError, ValueError, subprocess.SubprocessError) as exc:
            failures.append(f"{variant}: {exc}")
    if failures:
        sys.exit("Smoke failure(s): " + " | ".join(failures))

    data = {v: {} for v in VARIANTS}
    for n in PROCESSES:
        # Rotate which engine runs first, keeping the three measurements close in time.
        start = (n - 1) % len(VARIANTS)
        for variant in VARIANTS[start:] + VARIANTS[:start]:
            loc, values = measure(Path(engines[variant]), variant, arch, n)
            print(f"{variant}/{n} {loc}", flush=True)
            if loc != info[variant]["smoke"]:
                raise ValueError(f"{variant}: locator changed between smoke and process {n}")
            info[variant]["locators"].append(loc)
            data[variant][n] = values
    for variant in VARIANTS:
        summarize(info[variant], data[variant])


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "--matrix":
        sys.exit(__doc__)
    main(sys.argv[2])
