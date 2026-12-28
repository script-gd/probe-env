#!/usr/bin/env python3
"""Run a built native RefCounted probe: python refcount/run.py ENGINE PLATFORM."""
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
MODES = ("ptrcall", "engine", "guarded", "hybrid", "pinned")
WORKLOADS = (("1", "hot"), ("1", "random"), ("2", "hot"), ("2", "random"), ("mix", "random"))
GROUPS = [(rc, access, mode) for rc, access in WORKLOADS for mode in MODES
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


def parse(log):
    lines = log.splitlines()
    loc = [s for s in lines if s.startswith("RC_LOC,")]
    if len(loc) != 1 or not loc[0][7:].strip():
        raise ValueError("expected one nonempty RC_LOC line")
    if lines.count("RC_CHECKS_OK") != 1:
        raise ValueError("probe checks did not complete")
    for label in ("baseline 1 all methods verified +1/-1", "baseline 2 all methods verified +0/-0"):
        if label not in log:
            raise ValueError("missing callback check " + label)

    times = {k: {} for k in GROUPS}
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


def measure(exe, n):
    # A separate C stream works with the Windows GUI executable and redirected CI logs.
    path = OUT / f"process-{n}.log"
    path.unlink(missing_ok=True)
    cmd = [str(exe), "--headless", "--single-threaded-scene", "--path", "."]
    p = subprocess.run(cmd, cwd=ROOT, env=dict(os.environ, GD_RC_LOG=str(path)),
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8",
                       errors="replace", timeout=180)
    log = path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""
    try:
        p.check_returncode()
        return parse(log)
    except (ValueError, subprocess.CalledProcessError):
        print(f"Process {n} failed, exit={p.returncode}, probe log tail:\n{log[-2000:]}",
              file=sys.stderr)
        print("Godot stdout/stderr tail:\n" + p.stdout[-4000:], file=sys.stderr)
        raise


def main(exe, label):
    OUT.mkdir(exist_ok=True)
    (OUT / ".gdignore").touch()
    for filename in ("samples.csv", "summary.csv", "metadata.json"):
        (OUT / filename).unlink(missing_ok=True)
    affinity = None
    if hasattr(os, "sched_setaffinity"):
        affinity = min(os.sched_getaffinity(0))
        os.sched_setaffinity(0, {affinity})
    meta = dict(platform=label, os=platform.platform(), machine=platform.machine(),
                cpu=cpu_name(), pinned_cpu=affinity, engine=exe.name,
                processes=len(PROCESSES), rounds=len(ROUNDS), groups=len(GROUPS))
    print("RC_META," + json.dumps(meta, separators=(",", ":")), flush=True)
    meta["locators"] = []
    groups = {k: [] for k in GROUPS}
    with (OUT / "samples.csv").open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["platform", "process", "base_refs", "access", "mode", "round", "ns_per_pair"])
        for n in PROCESSES:
            loc, times = measure(exe, n)
            print(loc, flush=True)
            meta["locators"].append(loc)
            for k, samples in times.items():
                groups[k].append(median(samples.values()))
                writer.writerows([label, n, *k, i, samples[i]] for i in ROUNDS)

    (OUT / "metadata.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    with (OUT / "summary.csv").open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["platform", "base_refs", "access", "mode", "median_ns_per_pair",
                         "speedup_vs_ptrcall", "min_process_median", "max_process_median"]
                        + [f"process_{n}" for n in PROCESSES])
        for k, t in groups.items():
            med = median(t)
            speedup = median(groups[k[:2] + ("ptrcall",)]) / med
            row = [label, *k, *(f"{v:.6f}" for v in (med, speedup, min(t), max(t)))]
            print("RC_SUMMARY", *row, sep=",")
            writer.writerow([*row, *(f"{v:.6f}" for v in t)])


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    main(Path(sys.argv[1]).resolve(strict=True), sys.argv[2])
