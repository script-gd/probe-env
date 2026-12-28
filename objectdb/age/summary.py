#!/usr/bin/env python3
"""Validate and summarize the age-biased Godot 4.8 trial archive.

Usage: python3 age/summary.py results [runs_per_rate]

Each observation is one round's wall time divided by its query count.
All ratios are medians of matched comparisons within a process and round.
The null predicates use official_null as their baseline. full_over_validator
is defined for the five direct validator variants only.
"""
from collections import Counter
import csv
import re
import sys
from itertools import product
from pathlib import Path
from statistics import median, quantiles

RATES = (25, 50, 75, 90)
WORKLOADS = ("ordered", "random")
MODES = ("official", "direct", "cas4", "cas1", "hoist", "validator", "direct4",
         "cas4validator", "cas1validator", "cas2validator", "cas3validator",
         "cas2", "cas3", "private1", "private2", "private3", "private4",
         "official_null", "handle", "handle_null")
ROUNDS = range(20)
N = 100_000
FIELDS = "run pct workload mode round passes queries hits wall_ns cpu_ns".split()
EXPECTED = set(product(WORKLOADS, MODES, ROUNDS))
SUMMARY_FIELDS = ("pct", "workload", "mode", "runs", "samples", "wall_ns_per_id",
                  "million_ids_per_s", "p25_ns_per_id", "p75_ns_per_id",
                  "official_over_mode", "width1_over_mode", "full_over_validator")
WIDTH_ONE = {"direct4": "direct",
             **{f"cas{i}": "cas1" for i in range(1, 5)},
             **{f"cas{i}validator": "cas1validator" for i in range(1, 5)},
             **{f"private{i}": "private1" for i in range(1, 5)}}
FULL = {"validator": "direct", **{f"cas{i}validator": f"cas{i}" for i in range(1, 5)}}


def check_log(path, pct):
    text = path.read_text(encoding="utf-8-sig")
    markers = (rf"\bBENCH_PASS postcheck=ok samples={len(EXPECTED)}\b",
               r"\bgeneration_delta=1\b", r"\bbusy_failures=0\b")
    if "BENCH_FAIL" in text or not all(re.search(pattern, text) for pattern in markers):
        raise ValueError(f"{path}: failed or missing integrity checks")

    def rows(prefix):
        return [dict(re.findall(r"(\w+)=(\S+)", line)) for line in text.splitlines()
                if line.startswith(prefix + " ")]

    bins, history = rows("BIN"), rows("HISTORY")
    if len(bins) != 10 or len(history) != 1:
        raise ValueError(f"{path}: expected 10 bins and one history")
    issued = 99_900 * 100 // (100 - pct)
    expired = issued - 99_900
    h = history[0]
    want = dict(issued=issued, expired=expired, live=99_900, permanent=100, reused=expired)
    if (any(h.get(k) != str(v) for k, v in want.items()) or
            not N * (100 - pct) // 100 <= int(h.get("sample_slots", 0)) <= 99_900):
        raise ValueError(f"{path}: inconsistent issued IDs, reuse or sample slot count")
    for d, b in enumerate(bins):
        per_mille = 10 * pct + (9 - 2*d) * min(pct, 100 - pct)
        want = dict(d=d, issued=issued // 10, stale=issued * per_mille // 10_000,
                    sampled=N // 10, expired=N * per_mille // 10_000)
        if any(b.get(k) != str(v) for k, v in want.items()):
            raise ValueError(f"{path}: incorrect age distribution for bin {d}")


def read_run(path, pct, run, passes=None):
    check_log(path.with_suffix(".log"), pct)
    records = {}
    sequences = {(w, r): [] for w in WORKLOADS for r in ROUNDS}
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.reader(stream)
        if next(reader, None) != FIELDS:
            raise ValueError(f"{path}: bad CSV header")
        for row in reader:
            where = f"{path}:{reader.line_num}"
            if len(row) != len(FIELDS) or row[:2] != [str(run), str(pct)]:
                raise ValueError(f"{where}: bad row length, run or rate")
            try:
                rnd, count, queries, hits, wall, cpu = map(int, row[4:])
            except ValueError as err:
                raise ValueError(f"{where}: {err}") from err
            key = row[2], row[3], rnd
            if key not in EXPECTED or key in records:
                raise ValueError(f"{where}: unexpected or duplicate sample {key}")
            if passes is None:
                passes = count
            hit_pct = pct if row[3].endswith("_null") else 100-pct
            if (count <= 0 or count != passes or queries != N * passes or
                    hits != queries * hit_pct // 100 or wall <= 0 or cpu < 0):
                raise ValueError(f"{where}: invalid passes, queries, hits or timers for {key}")
            records[key] = wall
            sequences[row[2], rnd].append(row[3])
    if len(records) != len(EXPECTED):
        raise ValueError(f"{path}: missing {len(EXPECTED) - len(records)} samples")
    expected_pairs = Counter((a,b) for a in MODES for b in MODES if a != b)
    for w in WORKLOADS:
        seq = [sequences[w,r] for r in ROUNDS]
        pairs = Counter(pair for line in seq for pair in zip(line, line[1:]))
        if pairs != expected_pairs or any(set(col) != set(MODES) for col in zip(*seq)):
            raise ValueError(f"{path}: incomplete position or predecessor balance for {w}")
    return passes, records


def summarize(directory, runs=5):
    if runs < 1:
        raise ValueError("Expected positive runs per rate")
    passes = None
    for pct in RATES:
        trials = []
        for run in range(1, runs + 1):
            path = directory / f"p{pct}-r{run}.csv"
            passes, records = read_run(path, pct, run, passes)
            trials.append(records)
        for workload, mode in product(WORKLOADS, MODES):
            base = "official_null" if mode.endswith("_null") else "official"
            width_one = WIDTH_ONE.get(mode, mode)
            times, speed, batch, full = [], [], [], []
            for data, rnd in product(trials, ROUNDS):
                ns = data[workload, mode, rnd]
                times.append(ns / (passes * N))
                speed.append(data[workload, base, rnd] / ns)
                batch.append(data[workload, width_one, rnd] / ns)
                if mode in FULL:
                    full.append(data[workload, FULL[mode], rnd] / ns)
            low, middle, high = quantiles(times, n=4, method="inclusive")
            values = (middle, 1000 / middle, low, high, median(speed), median(batch))
            yield [pct, workload, mode, runs, len(times),
                   *(f"{v:.6f}" for v in values), f"{median(full):.6f}" if full else ""]


def main(directory, runs=5):
    rows = list(summarize(directory, runs))
    with (directory / "summary.csv").open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f, lineterminator="\n")
        writer.writerow(SUMMARY_FIELDS)
        writer.writerows(rows)
    print(f"Validated {len(RATES) * runs * len(EXPECTED)} samples, {len(rows)} groups")
    for row in rows:
        if row[1] == "random" and row[2] in ("official", "cas1validator", "cas4validator", "handle"):
            print("AGE", *row)


if __name__ == "__main__":
    if len(sys.argv) not in (2, 3):
        sys.exit(__doc__)
    try:
        main(Path(sys.argv[1]), int(sys.argv[2]) if len(sys.argv) == 3 else 5)
    except (OSError, ValueError, csv.Error) as err:
        sys.exit(f"Age benchmark data error: {err}")
