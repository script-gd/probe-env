#!/usr/bin/env python3
"""Summarize matched rounds from one or more Godot ObjectDB benchmark runs.

Usage: python3 summarize.py [results_directory]

Each observation is the average time per ID in a 24-pass round. Percentiles
describe these observations, not individual query latency. Each speedup is a
median of within-round ratios, not a ratio of independently pooled medians.
The engine's cas* family uses os_unfair_lock on macOS, CAS on Linux/Windows.
private* measures an extension-local CAS, never the engine's own lock.
The CSV48 lines reproduce the complete contents of summary.csv.
"""
import csv
import io
import sys
from itertools import product
from pathlib import Path
from statistics import median, quantiles

WORKLOADS = ("sequential", "random", "mixed")
MODES = ("official", "direct", "cas4", "cas1", "hoist", "validator", "direct4",
         "cas4validator", "cas1validator", "cas2validator", "cas3validator",
         "cas2", "cas3", "private1", "private2", "private3", "private4")
ROUNDS = range(17)
PASSES = 24
QUERIES = 100_000 * PASSES
FIELDS = "run workload mode round passes queries hits wall_ns cpu_ns".split()
EXPECTED = set(product(WORKLOADS, MODES, ROUNDS))
SUMMARY_FIELDS = ("workload", "mode", "runs", "samples", "wall_ns_per_id",
                  "million_ids_per_s", "p25_ns_per_id", "p75_ns_per_id",
                  "cpu_ns_per_id", "official_over_mode", "width1_over_mode")
# The one-wide variants and paths with no batched counterparts compare to themselves.
WIDTH_ONE = {"direct4": "direct",
             **{f"cas{i}": "cas1" for i in range(1, 5)},
             **{f"cas{i}validator": "cas1validator" for i in range(1, 5)},
             **{f"private{i}": "private1" for i in range(1, 5)}}


def read_run(path):
    records = {}
    run_id = None
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if sorted(reader.fieldnames or []) != sorted(FIELDS):
            raise ValueError(f"{path}: expected fields {', '.join(FIELDS)}")
        for row in reader:
            where = f"{path}:{reader.line_num}"
            if None in row or not all(row.values()):
                raise ValueError(f"{where}: incomplete or oversized row")
            if run_id is None:
                run_id = row["run"]
            if row["run"] != run_id:
                raise ValueError(f"{where}: multiple run IDs in one file")
            try:
                rnd, passes, queries, hits, wall, cpu = map(int, (row[k] for k in FIELDS[3:]))
            except ValueError as exc:
                raise ValueError(f"{where}: {exc}") from exc
            key = row["workload"], row["mode"], rnd
            if key not in EXPECTED or key in records:
                raise ValueError(f"{where}: unexpected or duplicate sample {key}")
            expected_hits = QUERIES // 2 if key[0] == "mixed" else QUERIES
            if (passes, queries, hits) != (PASSES, QUERIES, expected_hits):
                raise ValueError(f"{where}: invalid passes, queries or hits for {key}")
            # Windows thread CPU time may be rounded to zero for a short round.
            if wall <= 0 or cpu < 0:
                raise ValueError(f"{where}: invalid timer for {key}")
            records[key] = (wall, cpu)
    missing = EXPECTED.difference(records)
    if missing:
        raise ValueError(f"{path}: missing {len(missing)} samples, including {min(missing)}")
    return run_id, records


def summarize(runs):
    print(f"{len(runs)} processes, {len(ROUNDS)} rounds/process, {QUERIES:,} queries/round")
    print("Columns: workload mode wall_ns_per_id million_ids_per_s official_over_mode "
          "p25_ns_per_id p75_ns_per_id width1_over_mode")
    for workload, mode in product(WORKLOADS, MODES):
        width_one = WIDTH_ONE.get(mode, mode)
        times, cpu, speedups, batch = [], [], [], []
        for records, rnd in product(runs.values(), ROUNDS):
            wall_ns, cpu_ns = records[workload, mode, rnd]
            times.append(wall_ns / QUERIES)
            cpu.append(cpu_ns / QUERIES)
            speedups.append(records[workload, "official", rnd][0] / wall_ns)
            batch.append(records[workload, width_one, rnd][0] / wall_ns)
        p25, _, p75 = quantiles(times, n=4, method="inclusive")
        ns = median(times)
        mps = 1000 / ns
        speed = median(speedups)
        cpu_ns = median(cpu)
        width_speed = median(batch)
        print(f"ROW {workload} {mode} {ns:.4f} {mps:.2f} {speed:.4f} "
              f"{p25:.4f} {p75:.4f} {width_speed:.4f}")
        yield [workload, mode, len(runs), len(times),
               *(f"{x:.6f}" for x in (ns, mps, p25, p75, cpu_ns, speed, width_speed))]


def main(directory):
    runs = {}
    for path in sorted(directory.glob("run*.csv")):
        run_id, records = read_run(path)
        if run_id in runs:
            raise ValueError(f"{path}: duplicate run ID {run_id}")
        runs[run_id] = records
    if not runs:
        raise ValueError(f"No run*.csv files in {directory}")
    rows = list(summarize(runs))
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow(SUMMARY_FIELDS)
    writer.writerows(rows)
    result = stream.getvalue()
    (directory / "summary.csv").write_bytes(result.encode("utf-8"))
    for line in result.splitlines():
        print("CSV48 " + line)


if __name__ == "__main__":
    if len(sys.argv) > 2:
        sys.exit(__doc__)
    try:
        main(Path(sys.argv[1] if len(sys.argv) == 2 else "results"))
    except (OSError, ValueError, csv.Error) as err:
        sys.exit(f"Benchmark data error: {err}")
