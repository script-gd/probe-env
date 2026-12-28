"""Validate every callback experiment, then summarize paired wall times."""
import csv
import sys
from itertools import product
from pathlib import Path
from statistics import median, quantiles

LIVE = {"sequential": 100000, "random": 100000, "rare": 99000, "mixed": 50000, "hot": 100000}
MODES = ["official", "official_null", "handle", "handle_null"]
N = 2400000
EXPECTED = set(product(LIVE, MODES, range(16)))
FIELDS = ["workload", "mode", "samples", "ns_per_check", "million_per_s",
          "p25_ns", "p75_ns", "paired_speedup", "bind_ns_per_live_node"]


def analyze(directory, count):
    data, setup = {}, []
    for run in range(1, count + 1):
        times, binds = {}, set()
        with (directory / f"run{run}.csv").open(newline="") as f:
            for row in csv.DictReader(f):
                w, m, r = key = row["workload"], row["mode"], int(row["round"])
                if key not in EXPECTED or key in times or int(row["run"]) != run:
                    raise ValueError((run, key))
                hits = LIVE[w]*24
                if m.endswith("_null"):
                    hits = N-hits
                ns = int(row["wall_ns"])
                if ns <= 0 or int(row["queries"]) != N or int(row["hits"]) != hits:
                    raise ValueError(row)
                times[key] = ns
                binds.add(int(row["bind_100k_ns"]))
        if times.keys() != EXPECTED or len(binds) != 1 or min(binds) <= 0:
            raise ValueError(f"Incomplete run {run}")
        data[run] = times
        setup.append(binds.pop()/100000)
    for w, m in product(LIVE, MODES):
        base = "official_null" if m.endswith("_null") else "official"
        pairs = [(t[w, m, r], t[w, base, r]) for t in data.values() for r in range(16)]
        times = [x/N for x, _ in pairs]
        low, middle, high = quantiles(times, n=4, method="inclusive")
        speed = median(y/x for x, y in pairs)
        yield [w, m, len(times), *(f"{z:.6f}" for z in
               (middle, 1000/middle, low, high, speed, median(setup)))]


if __name__ == "__main__":
    directory = Path(sys.argv[1])
    results = list(analyze(directory, int(sys.argv[2])))
    with (directory / "summary.csv").open("w", newline="") as f:
        writer = csv.writer(f, lineterminator="\n")
        writer.writerow(FIELDS)
        writer.writerows(results)
    for row in results:
        print("HANDLE", *row)
