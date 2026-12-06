#!/usr/bin/env python3
"""Compare an actual six-host C-only fat JAR with the original distribution."""
from __future__ import annotations

import argparse
from collections import defaultdict
import csv
import hashlib
import json
from pathlib import Path
import zipfile


HOSTS = (
    "linux-x64", "linux-arm64", "windows-x64", "windows-arm64", "macos-x64", "macos-arm64",
)
C_ONLY_FEATURES = frozenset(("bytecode", "targets", "objc", "offload", "parallel", "cxx"))
JAR_NAME = "gdcc-clang-os-thinlto-all.jar"
BASELINE_RUN = "https://github.com/script-gd/probe-env/actions/runs/46584570464"
BASELINE_COMMIT = "f32a8bfed223e9121baeb271963f1f323ad5c81a"
BASELINE_BYTES = 177_235_122
BASELINE_SHA256 = "fbed21d88bc656455a9b4dc2d448653c0029581895db148a7861798fc35cac4c"
RESOURCE_RUN = "https://github.com/script-gd/probe-env/actions/runs/46575266276"
RESOURCE_SHA256 = "24fcafebebc513e53adef46d5a2e5aeeb1fcc92cc14bcf4ba5f48b2cf97f63ef"
NATIVE_PREFIX = "META-INF/gdcc/native/"
RESOURCE_PREFIX = "META-INF/gdcc/resources/"
NON_NATIVE_GROUPS = ("resources", "java", "licenses", "metadata")
SIZE_KEYS = ("files", "uncompressed_bytes", "compressed_payload_bytes")


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def read_distribution(path: Path) -> tuple[dict, dict]:
    report = json.loads(path.read_text(encoding="utf-8"))
    require(report["status"] == "complete" and report["six_host_fat_jar_created"]
            and set(report["native_hosts"]) == set(HOSTS) and not report["missing_hosts"],
            f"incomplete six-host distribution: {path}")
    require(report["llvm_version"] == "20.1.8" and report["compression"] == "ZIP_DEFLATED"
            and report["compression_level"] == 6, f"unexpected LLVM or compression settings: {path}")
    require(report["resources"]["source_zip_sha256"] == RESOURCE_SHA256,
            f"unexpected cross-compilation resource archive: {path}")
    jars = [jar for jar in report["jars"] if jar["name"] == JAR_NAME]
    require(len(jars) == 1 and set(jars[0]["hosts"]) == set(HOSTS)
            and jars[0]["crc_and_sha256_verified"], f"missing verified six-host fat JAR: {path}")
    return report, jars[0]


def native_sizes(report: dict, fat_jar: dict, native_root: Path | None = None) -> dict:
    sizes = {}
    for host in HOSTS:
        native = report["native_hosts"][host]
        jni = native["jni"]
        require(native["files"] == [jni] and jni["is_jni"],
                f"expected exactly one JNI library and no bundled dependencies: {host}")
        metadata = native["metadata"]
        require(metadata.get("actual_objects_verified") is True
                and metadata.get("only_system_dependencies") is True,
                f"missing ThinLTO or dependency audit evidence: {host}")
        host_jars = [jar for jar in report["jars"] if jar["hosts"] == [host]]
        require(len(host_jars) == 1 and host_jars[0]["crc_and_sha256_verified"],
                f"missing verified per-host JAR: {host}")
        entry = host_jars[0]["entry_groups"]["native"]
        require(entry["files"] == 1 and entry["uncompressed_bytes"] == jni["bytes"],
                f"per-host JAR native entry differs from its staged JNI library: {host}")
        sizes[host] = {
            "name": jni["name"],
            "sha256": jni["sha256"],
            "strip_input_bytes": metadata["raw_bytes"],
            "uncompressed_bytes": entry["uncompressed_bytes"],
            "compressed_payload_bytes": entry["compressed_payload_bytes"],
        }
        if native_root is not None:
            staged = json.loads((native_root / host / "metadata.json").read_text(encoding="utf-8-sig"))
            features = staged.get("c_only_features", [])
            require(len(features) == len(C_ONLY_FEATURES) and set(features) == C_ONLY_FEATURES,
                    f"missing six-feature C-only build evidence: {host}")
            require(staged["host"] == host and staged["stripped_sha256"] == jni["sha256"]
                    and staged["stripped_bytes"] == jni["bytes"],
                    f"staged C-only build metadata does not identify the packed library: {host}")
            sizes[host]["c_only_features"] = features
    group = fat_jar["entry_groups"]["native"]
    require(group["files"] == len(HOSTS) and all(
        group[key] == sum(size[key] for size in sizes.values()) for key in SIZE_KEYS[1:]
    ), "per-host native entry sizes do not add up to the fat JAR's native group")
    return sizes


def zip_groups(path: Path, jar: dict, hosts: dict) -> dict:
    require(path.stat().st_size == jar["bytes"], f"fat JAR file size differs from packer report: {path}")
    with path.open("rb") as stream:
        require(hashlib.file_digest(stream, "sha256").hexdigest() == jar["sha256"],
                f"fat JAR SHA-256 differs from packer report: {path}")

    expected_native = {
        f"{NATIVE_PREFIX}{host}/{entry['name']}": entry for host, entry in hosts.items()
    }
    groups = defaultdict(lambda: dict.fromkeys(SIZE_KEYS, 0))
    with zipfile.ZipFile(path) as archive:
        infos = archive.infolist()
        names = {info.filename for info in infos}
        require(len(names) == len(infos) == jar["entries"], "fat JAR entry inventory mismatch")
        native_names = {name for name in names if name.startswith(NATIVE_PREFIX)}
        require(native_names == set(expected_native), "fat JAR native paths do not match all six hosts")
        for info in infos:
            require(info.compress_type == zipfile.ZIP_DEFLATED, f"unexpected ZIP method: {info.filename}")
            if info.filename in expected_native:
                group = "native"
                entry = expected_native[info.filename]
                require(info.file_size == entry["uncompressed_bytes"]
                        and info.compress_size == entry["compressed_payload_bytes"],
                        f"native entry sizes differ from the per-host JAR: {info.filename}")
            elif info.filename.startswith(RESOURCE_PREFIX):
                group = "resources"
            elif info.filename.startswith("META-INF/licenses/"):
                group = "licenses"
            elif info.filename.endswith(".class"):
                group = "java"
            else:
                require(info.filename in {"META-INF/MANIFEST.MF", "META-INF/gdcc/native.index"},
                        f"unexpected fat JAR entry: {info.filename}")
                group = "metadata"
            groups[group]["files"] += 1
            groups[group]["uncompressed_bytes"] += info.file_size
            groups[group]["compressed_payload_bytes"] += info.compress_size
    require(dict(groups) == jar["entry_groups"], "actual fat JAR entry groups differ from packer report")
    compressed = sum(group["compressed_payload_bytes"] for group in groups.values())
    require(compressed == jar["compressed_payload_bytes"]
            and jar["bytes"] - compressed == jar["zip_header_directory_overhead_bytes"],
            "actual fat JAR ZIP overhead differs from packer report")
    return dict(groups)


def savings(before: int, after: int) -> dict:
    return {"baseline_bytes": before, "trimmed_bytes": after, "saved_bytes": before - after,
            "saved_percent": (before - after) * 100 / before}


def compare(baseline_path: Path, distribution: Path, native_root: Path) -> dict:
    baseline, baseline_jar = read_distribution(baseline_path)
    require(baseline_jar["bytes"] == BASELINE_BYTES and baseline_jar["sha256"] == BASELINE_SHA256,
            "baseline report does not identify the original six-host fat JAR")
    trimmed, trimmed_jar = read_distribution(distribution / "summary.json")
    baseline_hosts = native_sizes(baseline, baseline_jar)
    trimmed_hosts = native_sizes(trimmed, trimmed_jar, native_root)
    trimmed_groups = zip_groups(distribution / JAR_NAME, trimmed_jar, trimmed_hosts)
    baseline_groups = baseline_jar["entry_groups"]
    for key in ("files", "uncompressed_bytes"):
        require(baseline_groups["resources"][key] == trimmed_groups["resources"][key],
                f"shared resource entries differ in {key}")
    require(baseline["licenses"]["entries"] == trimmed["licenses"]["entries"]
            and baseline["java"]["release"] == trimmed["java"]["release"],
            "license entry paths or Java target release differ")

    host_results = {}
    for host in HOSTS:
        before, after = baseline_hosts[host], trimmed_hosts[host]
        require(before["name"] == after["name"] and before["sha256"] != after["sha256"],
                f"expected a distinct trimmed build at the same JNI path: {host}")
        host_results[host] = {
            "name": after["name"],
            "baseline_sha256": before["sha256"],
            "trimmed_sha256": after["sha256"],
            "c_only_features": after["c_only_features"],
            **{key: savings(before[key], after[key]) for key in before if key.endswith("_bytes")},
        }

    return {
        "status": "complete",
        "llvm_version": trimmed["llvm_version"],
        "native_optimization": trimmed["native_optimization"],
        "compression": trimmed["compression"],
        "compression_level": trimmed["compression_level"],
        "baseline_run": BASELINE_RUN,
        "baseline_commit": BASELINE_COMMIT,
        "shared_resources_run": RESOURCE_RUN,
        "shared_resources_sha256": RESOURCE_SHA256,
        "javac_versions": {"baseline": baseline["java"]["javac_version"],
                           "trimmed": trimmed["java"]["javac_version"]},
        "fat_jar": {
            "name": JAR_NAME,
            "baseline_sha256": baseline_jar["sha256"],
            "trimmed_sha256": trimmed_jar["sha256"],
            **savings(baseline_jar["bytes"], trimmed_jar["bytes"]),
            "native_payload": {
                key: savings(baseline_groups["native"][key], trimmed_groups["native"][key])
                for key in SIZE_KEYS[1:]
            },
            "non_native_payload": {
                group: {key: savings(baseline_groups[group][key], trimmed_groups[group][key])
                        for key in SIZE_KEYS[1:]}
                for group in NON_NATIVE_GROUPS
            },
            "zip_overhead": savings(baseline_jar["zip_header_directory_overhead_bytes"],
                                    trimmed_jar["zip_header_directory_overhead_bytes"]),
        },
        "native_hosts": host_results,
    }


def write_csv(path: Path, report: dict) -> None:
    jar = report["fat_jar"]
    rows = [("fat_jar", "file", jar), ("fat_jar", "zip_overhead", jar["zip_overhead"])]
    rows.extend(("fat_jar", f"native_{unit}", measurement)
                for unit, measurement in jar["native_payload"].items())
    for group, measurements in jar["non_native_payload"].items():
        rows.extend(("fat_jar", f"{group}_{unit}", measurement) for unit, measurement in measurements.items())
    for host, entry in report["native_hosts"].items():
        rows.extend((host, unit, entry[unit])
                    for unit in ("strip_input_bytes", "uncompressed_bytes", "compressed_payload_bytes"))
    fields = ("baseline_bytes", "trimmed_bytes", "saved_bytes", "saved_percent")
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(("scope", "measurement", *fields))
        writer.writerows((scope, measurement, *(result[field] for field in fields))
                         for scope, measurement, result in rows)


def write_markdown(path: Path, report: dict) -> None:
    jar = report["fat_jar"]
    native = jar["native_payload"]["compressed_payload_bytes"]
    lines = [
        "## Six-host all-in-one fat JAR", "",
        "LLVM 20.1.8, `-Os` + ThinLTO, ZIP DEFLATE level 6. Sizes are bytes.", "",
        "| Measurement | Baseline | Trimmed | Saved | Saved % |",
        "| --- | ---: | ---: | ---: | ---: |",
    ]
    measurements = [("Actual fat JAR", jar), ("Compressed JNI entries", native)]
    measurements.extend((f"Compressed {group}", jar["non_native_payload"][group]["compressed_payload_bytes"])
                        for group in NON_NATIVE_GROUPS)
    measurements.append(("ZIP headers and directory", jar["zip_overhead"]))
    for label, measurement in measurements:
        lines.append(f"| {label} | {measurement['baseline_bytes']:,} | {measurement['trimmed_bytes']:,} | "
                     f"{measurement['saved_bytes']:,} | {measurement['saved_percent']:.2f}% |")
    lines += [
        "", "| Host | Baseline JNI | Trimmed JNI | Saved | Baseline DEFLATE | Trimmed DEFLATE | Saved |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for host, entry in report["native_hosts"].items():
        values = [entry[measurement][key] for measurement in ("uncompressed_bytes", "compressed_payload_bytes")
                  for key in ("baseline_bytes", "trimmed_bytes", "saved_bytes")]
        lines.append("| " + " | ".join((host, *(f"{value:,}" for value in values))) + " |")
    lines += [
        "", f"Both JARs use [the same cross-compilation resource archive]({RESOURCE_RUN}).",
        f"[Baseline GitHub Actions run]({BASELINE_RUN}).", "",
    ]
    path.write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True, help="Original packer summary.json")
    parser.add_argument("--distribution", type=Path, required=True, help="New packer output directory")
    parser.add_argument("--native-root", type=Path, required=True, help="Staged C-only per-host metadata")
    parser.add_argument("--out", type=Path, required=True, help="Comparison report output directory")
    args = parser.parse_args()
    report = compare(args.baseline, args.distribution, args.native_root)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "fat-jar-comparison.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    write_csv(args.out / "fat-jar-comparison.csv", report)
    markdown = args.out / "fat-jar-comparison.md"
    write_markdown(markdown, report)
    print(markdown.read_text(encoding="utf-8"), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
