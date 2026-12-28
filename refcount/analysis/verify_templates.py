"""Offline audit of the six GitHub Actions template archives. Requires Python 3.9+."""
import csv
import hashlib
import io
import json
from pathlib import Path
import re
from statistics import median
import sys
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parent / "templates"
EVIDENCE = ROOT / "evidence"
sys.path.insert(0, str(ROOT.parent.parent))
import build
import run

KEY = ["base_refs", "access", "mode"]
STATS = ["median_ns_per_pair", "speedup_vs_ptrcall", "min_process_median", "max_process_median",
         *(f"process_{i}" for i in run.PROCESSES)]
LAYOUT = ["bind", "rc", "pending", "ref", "unref", "get"]


def check(condition, reason):
    if not condition:
        raise ValueError(reason)


def csv_rows(z, path, header):
    rows = csv.reader(io.StringIO(z.read(path).decode("utf8")))
    check(next(rows) == header, f"{path}: invalid header")
    return list(rows)


def check_machine(machine, target, source, hashes):
    check(machine["target"] == target, "machine target")
    check(machine["commit"] == source["commit"] and re.fullmatch("[0-9a-f]{40}", source["commit"]),
          "source commit")
    check(machine["archive_sha256"] == build.ASSETS[target][1], "editor archive digest")
    check(machine["template_archive"] == build.TEMPLATES and
          machine["template_archive_sha256"] == build.TEMPLATE_SHA256, "template archive digest")
    check(set(machine["templates"]) == {"debug", "release"}, "template set")
    recorded = {machine["exe_sha256"], machine["probe_sha256"]}
    arch = "x86_64" if target.endswith("-x64") else "arm64"
    for variant, info in machine["templates"].items():
        member, exe = info["member"], info["exe_sha256"]
        if target.startswith("macos-"):
            allowed = [f"templates/macos.zip::macos_template.app/Contents/MacOS/godot_macos_{variant}.{cpu}"
                       for cpu in ("universal", arch)]
        elif target.startswith("windows-"):
            allowed = [f"templates/windows_{variant}_{arch}.exe"]
        else:
            allowed = [f"templates/linux_{variant}.{arch}"]
        check(member in allowed, f"{variant} template member {member}")
        check(hashes.setdefault(member, exe) == exe, f"{member}: inconsistent executable hash")
        recorded.add(exe)
    # The runner retains hashes rather than shipping Godot or the compiled extension.
    check(len(recorded) == 4 and all(re.fullmatch("[0-9a-f]{64}", s) for s in recorded),
          "invalid or repeated binary hash")


def checked_log(z, path, groups):
    log = z.read(path).decode("utf8")
    check(log.splitlines().count("RC_COUNTED_OK") == 1, f"{path}: counted checks")
    check("RC_REJECT" not in log, f"{path}: rejected probe")
    return run.parse(log, groups)


def audit_variant(z, label, variant):
    prefix = variant + "/"
    meta = json.loads(z.read(prefix + "metadata.json"))
    check((meta["platform"], meta["variant"]) == (label, variant), "metadata target")
    check((meta["processes"], meta["rounds"], meta["groups"]) == (5, 20, 27), "matrix dimensions")
    smoke, _ = checked_log(z, prefix + "smoke.log", ())
    check(smoke == meta["smoke"] and meta["locators"] == [smoke] * 5, "metadata locators")
    fields = smoke.split(",")[1:]
    layout = dict(s.split("=", 1) for s in fields)
    check(len(fields) == len(layout) and layout["variant"] == variant, "locator keys")
    for k, alignment in (("bind", 8), ("rc", 4), ("pending", 4)):
        check(int(layout[k]) > 0 and int(layout[k]) % alignment == 0, f"unaligned {k}")
    check(int(layout["pending"]) == int(layout["rc"]) + 8, "unexpected counter spacing")
    check(int(layout["pending"])+4 <= 360, "counter outside probe window")
    check(int(layout["bind"]) == (72 if variant=="release" else 88), "method field")
    addresses = {int(layout[k], 0) for k in ("ref", "unref", "get")}
    check(len(addresses) == 3 and min(addresses) > 0, "invalid method addresses")

    data = {}
    for n in run.PROCESSES:
        loc, values = checked_log(z, prefix + f"process-{n}.log", run.MATRIX_GROUPS)
        check(loc == smoke, f"process {n}: locator mismatch")
        for key, samples in values.items():
            for index, value in samples.items():
                data[n, key, index] = value

    raw = csv_rows(z, prefix + "samples.csv", ["platform", "process", *KEY, "round", "ns_per_pair"])
    check(len(raw) == len(data) == 2700, "wrong sample count")
    by_index = {}
    for platform, proc, rc, access, mode, index, ns in raw:
        check(platform == label, "sample platform")
        by_index[int(proc), (rc, access, mode), int(index)] = float(ns)
    check(by_index == data, "missing, duplicated or mismatched samples")

    # Recompute all medians from raw log samples, including within-process medians.
    medians = {k: [median(data[n, k, i] for i in run.ROUNDS) for n in run.PROCESSES]
               for k in run.MATRIX_GROUPS}
    archived = csv_rows(z, prefix + "summary.csv", ["platform", *KEY, *STATS])
    summary = []
    for k, proc in medians.items():
        med = median(proc)
        ratio = median(medians[k[:2] + ("ptrcall",)]) / med
        summary.append([label, *k, *(f"{x:.6f}" for x in (med, ratio, min(proc), max(proc), *proc))])
    check(archived == summary, "recomputed statistics disagree with summary.csv")
    return [label, variant, meta["cpu"], *(layout[k] for k in LAYOUT)], [
        [label, variant, *row[1:]] for row in summary
    ]


def audit_archive(path, target, source, hashes):
    check(hashlib.sha256(path.read_bytes()).hexdigest() == source["sha256"], "artifact SHA-256")
    with ZipFile(path) as z:
        check(len(z.namelist()) == len(set(z.namelist())), "duplicate artifact filename")
        check_machine(json.loads(z.read("machine.json")), target, source, hashes)
        layout, summary = [], []
        for variant in run.VARIANTS:
            try:
                loc, rows = audit_variant(z, target, variant)
            except Exception as exc:
                raise ValueError(f"{variant}: {exc}") from exc
            layout.append(loc)
            summary.extend(rows)
        check(len({row[2] for row in layout}) == 1, "CPU label changed")
        return layout, summary


def crosscheck_editor(target, current):
    # The earlier, allocation-header based locator ran against identical
    # editors. Never use its offsets to select candidates while benchmarking.
    old = ROOT.parent / "evidence"
    previous = json.loads((old/"source.json").read_text(encoding="utf8"))[target]
    archived = old / (target + ".zip")
    check(hashlib.sha256(archived.read_bytes()).hexdigest()==previous["sha256"], "previous editor artifact")
    with ZipFile(archived) as before, ZipFile(current) as after:
        def read(z, name):
            return json.loads(z.read(name))
        check(read(before,"machine.json")["exe_sha256"] == read(after,"machine.json")["exe_sha256"],
              "editor binary differs from original run")
        def layout(meta):
            check(len(set(meta["locators"])) == 1, "unstable editor locator")
            return dict(item.split("=") for item in meta["locators"][0].split(",")[1:])
        a=layout(read(before,"metadata.json"))
        b=layout(read(after,"editor/metadata.json"))
        check(all(a[k]==b[k] for k in ("rc","bind","ref","unref","get")), "editor locator regression")


def write_csv(name, header, rows):
    with (ROOT / name).open("w", encoding="utf8", newline="") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(header)
        writer.writerows(rows)


def main():
    sources = json.loads((EVIDENCE / "source.json").read_text(encoding="utf8"))
    check(set(sources) == set(build.ASSETS) and len(sources) == 6, "expected all six platforms")
    check(len({s["artifact_id"] for s in sources.values()}) == 6, "reused artifact ID")
    layouts, summaries, hashes = [], [], {}
    for target in build.ASSETS:
        try:
            path = EVIDENCE / (target + ".zip")
            loc, rows = audit_archive(path, target, sources[target], hashes)
            crosscheck_editor(target, path)
        except Exception as exc:
            raise ValueError(f"{target}: {exc}") from exc
        layouts.extend(loc)
        summaries.extend(rows)
        print(f"{target}: {len(loc)} variants, {len(rows)} groups and {len(rows)*100:,} samples verified")
    check(len(layouts) == 18 and len(summaries) == 486, "incomplete comparison")
    write_csv("layout.csv", ["platform", "variant", "cpu", *LAYOUT], layouts)
    write_csv("summary.csv", ["platform", "variant", *KEY, *STATS], summaries)
    print("Verified 6 archives, 18 smoke tests, 90 timed processes, 486 groups and 48,600 samples.")


if __name__ == "__main__":
    main()
