"""Rebuild the cross-platform CSV from both sets of unmodified Actions artifacts."""
import contextlib
import csv
import hashlib
import io
import json
import re
import sys
import zipfile
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / "evidence"
sys.path.insert(0, str(ROOT))
import summarize as s
from binding import summarize_handles as h


def require(value, why):
    if not value:
        raise ValueError(why)


def review(source, target, artifact, commit):
    path = source / (target + ".zip")
    require(hashlib.sha256(path.read_bytes()).hexdigest() == artifact["sha256"], path)
    lock = "os_unfair_lock" if target.startswith("macos") else "atomic_bool_cas"
    runs = {}
    bindings, times = set(), []
    with zipfile.ZipFile(path) as archive, TemporaryDirectory() as tmp:
        meta = json.loads(archive.read("machine.json"))
        require(meta["target"] == target and meta["commit"] == commit, target)
        for num in range(1, 6):
            name = f"run{num}"
            log = archive.read(name + "-probe.log").decode()
            require("live=100000 stale=100000 reused=100000 mismatches=0" in log and
                    "BENCH_PASS postcheck=ok samples=867" in log and
                    "generation_delta=1 ext_cas_retries=0 busy_failures=0" in log and
                    "engine_lock=" + lock in log, target + "/" + name)
            binding = dict(re.findall(r"(\w+)=(\S+)", log.splitlines()[0]))
            times.append(int(binding["locate_ns"]))
            bindings.add(tuple(binding[k] for k in ("entry", "cap", "table", "lock", "capacity")))
            sample = Path(tmp) / (name + ".csv")
            sample.write_bytes(archive.read(sample.name))
            run_id, rows = s.read_run(sample)
            require(run_id == str(num), name)
            runs[run_id] = rows
        require(len(bindings) == 1, f"{target} binding changed")
        with contextlib.redirect_stdout(io.StringIO()):
            summary = list(s.summarize(runs))
        ci = list(csv.reader(io.StringIO(archive.read("summary.csv").decode())))
        require(ci == [list(s.SUMMARY_FIELDS)] + [list(map(str, row)) for row in summary], f"{target} summary differs")
    cpu = re.search(r"^Model name:\s*(.+)$", meta["cpu"], re.MULTILINE)
    machine = [target, lock, cpu[1] if cpu else meta["cpu"], meta["platform"],
               meta["image"], meta["godot"], meta["sha256"], *bindings.pop(), median(times)]
    result = []
    for row in summary:
        workload, mode = row[:2]
        same_width = mode.removesuffix("validator") if mode.startswith("cas") else ""
        if mode == "validator":
            same_width = "direct"
        if same_width and mode != same_width:
            paired = [records[workload, same_width, r][0] / records[workload, mode, r][0]
                      for records in runs.values() for r in s.ROUNDS]
            ratio, wins = f"{median(paired):.6f}", sum(x > 1.0 for x in paired)
        else:
            ratio, wins = "", ""
        result.append([target, lock, *row, ratio, wins])
    print(f"{target:15s} OK  {sum(map(len, runs.values()))} samples, {len(result)} groups")
    return machine, result


def review_bindings(source, target):
    with zipfile.ZipFile(source / (target + ".zip")) as archive, TemporaryDirectory() as tmp:
        for number in range(1, 6):
            name = f"run{number}.csv"
            (Path(tmp)/name).write_bytes(archive.read("binding/" + name))
        rows = list(h.analyze(Path(tmp), 5))
        ci = list(csv.reader(io.StringIO(archive.read("binding/summary.csv").decode())))
        require(ci == [h.FIELDS] + [list(map(str, row)) for row in rows], f"{target} binding summary")
        return [[target, *row] for row in rows]


def rebuild(source, has_bindings):
    src = json.loads((source / "source.json").read_text())
    machines = [["target", "engine_lock", "cpu", "platform", "image", "godot", "executable_sha256",
                 "entry_rva", "slot_max_rva", "object_slots_rva", "lock_rva", "capacity", "locate_median_ns"]]
    results = [["target", "engine_lock", *s.SUMMARY_FIELDS, "full_over_validator", "validator_wins"]]
    bindings = [["target", *h.FIELDS]]
    for target, artifact in src["targets"].items():
        machine, rows = review(source, target, artifact, src["commit"])
        machines.append(machine)
        results.extend(rows)
        if has_bindings:
            bindings.extend(review_bindings(source, target))
    require(len(machines) == 7 and len(results) == 307, "incomplete matrix")
    tables = {"machines": machines, "summary": results}
    if has_bindings:
        require(len(bindings)==121, "missing public binding samples")
        tables["binding"] = bindings
    for name, table in tables.items():
        with (source / (name + ".csv")).open("w", encoding="utf-8", newline="") as dst:
            csv.writer(dst, lineterminator="\n").writerows(table)


if __name__ == "__main__":
    rebuild(EVIDENCE, False)
    rebuild(EVIDENCE / "repeat", True)
