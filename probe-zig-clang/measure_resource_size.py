#!/usr/bin/env python3
"""Measure the actual six GDCC target packs and Clang builtin headers.

Uses the same Zig/Clang/LLD resource extraction and real GDCC fixture as the
JNI validation; never includes compiled fixture outputs or the native JNI
library in the resource inventory. Files are counted by logical bytes
(symlinked file content is materialized, not counted as a symlink entry).
ZIP Deflate level 6 measurements include actual archive metadata.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from dataclasses import dataclass
import hashlib
import json
import shlex
from pathlib import Path
import subprocess
import sys
import zipfile

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "probe-clang-jni"))
from run_jni_probe import TARGETS, fixture_commands  # noqa: E402


def save_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")


@dataclass(frozen=True)
class File:
    path: Path
    logical: str
    bytes: int
    sha256: str


def inventory(root: Path, prefix: str = "") -> list[File]:
    if not root.is_dir():
        raise RuntimeError(f"missing resource directory: {root}")
    items: list[File] = []
    for path in sorted(root.rglob("*")):
        if path.is_symlink() and path.is_dir():
            raise RuntimeError(f"unexpected directory symlink in resource tree: {path}")
        if not path.is_file():
            continue
        logical = prefix + path.relative_to(root).as_posix()
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        items.append(File(path, logical, path.stat().st_size, digest))
    if not items:
        raise RuntimeError(f"empty resource tree: {root}")
    return items


def stats(files: list[File]) -> dict:
    return {"files": len(files), "bytes": sum(f.bytes for f in files)}


def zipped(files: list[File], destination: Path,
           *, manifest: bytes | None = None, keep: bool = False) -> int:
    names: set[str] = set()
    with zipfile.ZipFile(destination, "w", compression=zipfile.ZIP_DEFLATED,
                         compresslevel=6, allowZip64=True) as z:
        if manifest is not None:
            names.add("manifest.json")
            z.writestr("manifest.json", manifest)
        for f in files:
            if f.logical in names:
                raise RuntimeError(f"duplicate archive path: {f.logical}")
            names.add(f.logical)
            z.write(f.path, arcname=f.logical)
    size = destination.stat().st_size
    if not keep:
        destination.unlink()
    return size


def relocate(files: list[File], prefix: str) -> list[File]:
    return [File(f.path, prefix + f.logical, f.bytes, f.sha256) for f in files]


def summarize_groups(files: list[File], part: int) -> dict[str, dict]:
    groups: dict[str, list[File]] = defaultdict(list)
    for f in files:
        parts = f.logical.split("/")
        key = parts[part] if len(parts) > part + 1 else "(root files)"
        groups[key].append(f)
    return {key: stats(group) for key, group in sorted(groups.items())}


def fixture_dependencies(summary: dict, pack: Path, builtin: Path,
                         output: Path) -> dict:
    """Exact preprocessor dependency closure for this fixture only."""
    output.mkdir(parents=True)
    header_root = (pack / "include").resolve()
    builtin_root = builtin.resolve()
    used: dict[str, set[Path]] = {"target_headers": set(), "clang_builtin": set()}
    for i, argv in enumerate(summary["independent_compile_commands"]):
        command: list[str] = []
        it = iter(argv)
        for arg in it:
            if arg == "-c":
                continue
            if arg == "-o":
                next(it)
                continue
            command.append(arg)
        dep = output / f"{i:03d}.d"
        command += ["-M", "-MT", "gdcc-resource-deps", "-MF", str(dep)]
        log = subprocess.run(command, cwd=REPO, capture_output=True, encoding="utf-8",
                             errors="replace", check=True, timeout=120)
        (output / f"{i:03d}.log").write_text(log.stdout + log.stderr, encoding="utf-8")
        # Flatten Makefile line continuations, then decode path escapes.
        text = dep.read_text(encoding="utf-8").replace(chr(92) + chr(10), " ")
        prefix = "gdcc-resource-deps:"
        if not text.startswith(prefix):
            raise RuntimeError(f"unexpected dependency format: {dep}")
        for value in shlex.split(text[len(prefix):]):
            path = Path(value)
            path = (REPO / path).resolve() if not path.is_absolute() else path.resolve()
            if path.is_relative_to(header_root):
                used["target_headers"].add(path)
            elif path.is_relative_to(builtin_root):
                used["clang_builtin"].add(path)
    result = {"status": "measured",
              "scope": "GDCC fixture-specific transitive header dependency closure; not a complete system SDK"}
    for key, root in (("target_headers", header_root), ("clang_builtin", builtin_root)):
        actual = used[key]
        result[key] = {"files": len(actual), "bytes": sum(p.stat().st_size for p in actual),
                       "relative_paths": sorted(p.relative_to(root).as_posix() for p in actual)}
    return result


def measurement(out: Path, tools: dict, packs: Path | None = None,
                keep: bool = False, with_closure: bool = True) -> dict:
    if tools.get("host") != "linux-x64":
        raise RuntimeError("this measurement pins the Linux x64 tool host")
    if tools.get("versions", {}).get("zig") != "0.15.2" or tools.get("versions", {}).get("clang") != "20.1.8":
        raise RuntimeError("expected Zig 0.15.2 and Clang 20.1.8")
    bundles = out / "bundles"
    bundles.mkdir()
    if packs is None:
        packs = out / "targets"
        packs.mkdir()
        for target in TARGETS:
            print(f"Extracting actual GDCC target resource pack: {target}", flush=True)
            entry, _ = fixture_commands(target, packs / target, tools)
            if entry["status"] != "prepared":
                raise RuntimeError(f"unexpected preparation status: {target}")
    resource_root = Path(subprocess.check_output(
        [tools["clang"], "--no-default-config", "-print-resource-dir"],
        text=True, encoding="utf-8").strip()).resolve()
    builtin_root = resource_root / "include"
    if not (builtin_root / "stddef.h").is_file():
        raise RuntimeError(f"missing Clang builtin headers: {builtin_root}")
    clang_files = inventory(builtin_root, "clang/include/")
    shared_header_dirs: dict[str, list[dict]] = defaultdict(list)
    all_targets: list[File] = []
    target_results: dict[str, dict] = {}
    for target, (triple, _) in TARGETS.items():
        target_dir = packs / target
        summary = json.loads((target_dir / "summary.json").read_text(encoding="utf-8"))
        if summary.get("status") != "linked":
            raise RuntimeError(f"{target}: extractor did not complete linking")
        if not summary.get("seed_cache_deleted_before_independent_build"):
            raise RuntimeError(f"{target}: independent replay not verified")
        files = inventory(target_dir / "pack")
        actual = stats(files)
        if actual["bytes"] != summary["pack_bytes"]:
            raise RuntimeError(f"{target}: measured {actual['bytes']} bytes != extractor {summary['pack_bytes']}")
        header = [f for f in files if f.logical.startswith("include/")]
        runtime = [f for f in files if f.logical.startswith("runtime/")]
        if len(header) + len(runtime) != len(files):
            raise RuntimeError(f"{target}: unexpected non-header/runtime resource files")
        records = {r["path"].removeprefix("pack/"): r for r in summary["packed_runtime_files"]}
        if set(records) != {f.logical for f in runtime}:
            raise RuntimeError(f"{target}: runtime inventory mismatches extractor's manifest")
        for f in runtime:
            r = records[f.logical]
            if r["bytes"] != f.bytes or r["sha256"] != f.sha256:
                raise RuntimeError(f"{target}: runtime hash/size mismatch: {f.logical}")
        target_results[target] = {
            "target": triple,
            "headers": {**stats(header), "zip_bytes": zipped(header, bundles / f"{target}-headers.zip", keep=keep)},
            "runtime": {**stats(runtime), "zip_bytes": zipped(runtime, bundles / f"{target}-runtime.zip", keep=keep)},
            **actual,
            "zip_bytes": zipped(files, bundles / f"{target}.zip", keep=keep),
            "include_directory_breakdown": summarize_groups(header, 1),
            "include_directories": summary["include_directories"],
            "runtime_files": summary["packed_runtime_files"],
            "extractor_summary": str((target_dir / "summary.json").relative_to(out)) if target_dir.is_relative_to(out) else str(target_dir / "summary.json"),
            "verified_reference_artifact_bytes": summary["artifact_bytes"],
            "seed_cache_deleted_before_independent_build": True,
        }
        headers_by_dir: dict[str, list[File]] = defaultdict(list)
        for f in header:
            headers_by_dir[f.logical.split("/")[1]].append(f)
        for dirname, group in headers_by_dir.items():
            sig = hashlib.sha256()
            for f in sorted(group, key=lambda f: f.logical):
                sig.update((f.logical + "\0" + f.sha256 + "\n").encode("utf-8"))
            shared_header_dirs[dirname].append({"target": target, "sha256_of_inventory": sig.hexdigest(),
                                                **stats(group)})
        if with_closure:
            try:
                target_results[target]["fixture_header_closure"] = fixture_dependencies(
                    summary, target_dir / "pack", builtin_root,
                    out / "dependencies" / target)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                target_results[target]["fixture_header_closure"] = {"status": "failed", "detail": str(exc)}
                print(f"Optional dependency closure failed ({target}): {exc}", file=sys.stderr)
        all_targets.extend(relocate(files, "targets/" + target + "/pack/"))
        print(f"{target}: {actual['bytes']} bytes ({len(files)} files)", flush=True)

    other_resource_files: list[File] = []
    inventory_errors: list[str] = []
    for child in sorted(resource_root.iterdir()):
        if child.name == "include":
            continue
        try:
            if child.is_dir():
                other_resource_files.extend(inventory(child, child.name + "/"))
            elif child.is_file():
                with child.open("rb") as stream:
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
                other_resource_files.append(File(child, child.name, child.stat().st_size, digest))
        except (OSError, RuntimeError) as exc:
            inventory_errors.append(str(exc))
    whole_root = [File(f.path, f.logical.removeprefix("clang/"), f.bytes, f.sha256)
                  for f in clang_files] + other_resource_files
    common = {}
    for dirname, entries in sorted(shared_header_dirs.items()):
        if len(entries) > 1:
            identical = len({e["sha256_of_inventory"] for e in entries}) == 1
            common[dirname] = {
                "identical_across_targets": identical,
                "copies": entries,
                "duplicate_bytes_if_shared": (len(entries) - 1) * entries[0]["bytes"] if identical else None,
            }
    clang_result = {
        **stats(clang_files),
        "zip_bytes": zipped(clang_files, bundles / "clang-builtin.zip", keep=keep),
        "include_subtrees": summarize_groups(clang_files, 2),
        "largest_builtin_files": [{"path": f.logical, "bytes": f.bytes}
                                  for f in sorted(clang_files, key=lambda f: (-f.bytes, f.logical))[:15]],
        "excluded_non_include_resource_files": {**stats(other_resource_files),
                                               "status": "partial" if inventory_errors else "measured",
                                               "errors": inventory_errors},
        "resource_dir_inventory": summarize_groups(whole_root, 0),
        "resource_dir_total": {**stats(whole_root), "status": "partial" if inventory_errors else "measured"},
        "resource_dir": str(resource_root),
        "included_in_bundle": "include/ only (Zig extracted runtime/link resources replace host Clang compiler-rt and other installed resources)",
    }
    duplicated = all_targets + clang_files
    shared: dict[str, File] = {}
    file_map: dict[str, str] = {}
    for f in duplicated:
        if f.logical in file_map:
            raise RuntimeError(f"duplicate logical path: {f.logical}")
        if f.sha256 in shared:
            if shared[f.sha256].bytes != f.bytes:
                raise RuntimeError("same SHA256 with inconsistent byte count")
        else:
            shared[f.sha256] = File(f.path, "files/" + f.sha256, f.bytes, f.sha256)
        file_map[f.logical] = f.sha256
    manifest = {
        "schema": 1,
        "versions": tools["versions"],
        "host": tools["host"],
        "file_map": dict(sorted(file_map.items())),
        "target_include_directories": {target: info["include_directories"] for target, info in target_results.items()},
        "payload_layout": "files/<sha256>",
        "note": "Each path maps to identical file content; a consumer must provide the original path views for relative header includes.",
    }
    # Compact JSON for the actual deduplicated archive's index; the same
    # exact bytes are persisted so archive and metadata measurements agree.
    manifest_bytes = (json.dumps(manifest, ensure_ascii=False, sort_keys=True,
                                 separators=(",", ":")) + "\n").encode("utf-8")
    (out / "resource-manifest.json").write_bytes(manifest_bytes)
    shared_files = sorted(shared.values(), key=lambda f: f.logical)
    full = stats(duplicated)
    dedup = stats(shared_files)
    all_pack = {
        "targets_only": {**stats(all_targets),
                         "zip_bytes": zipped(all_targets, bundles / "all-targets-duplicated.zip", keep=keep)},
        "targets_plus_clang_builtin": {**full,
                                      "zip_bytes": zipped(duplicated, bundles / "resources-duplicated.zip", keep=keep)},
        "content_deduplicated_targets_plus_clang_builtin": {
            **dedup,
            "unique_payload_bytes": dedup["bytes"],
            "manifest_bytes": len(manifest_bytes),
            "payload_plus_manifest_bytes": dedup["bytes"] + len(manifest_bytes),
            "zip_bytes_including_manifest": zipped(shared_files, bundles / "resources-shared.zip",
                                                   manifest=manifest_bytes, keep=keep),
            "duplicate_file_bytes_removed": full["bytes"] - dedup["bytes"],
            "duplicate_file_entries_removed": full["files"] - dedup["files"],
        }
    }
    return {
        "status": "measured",
        "host": tools["host"],
        "versions": tools["versions"],
        "units": "exact logical file bytes; ZIP Deflate level 6 including ZIP metadata",
        "targets": target_results,
        "clang_builtin": clang_result,
        "bundles": all_pack,
        "shared_header_directory_comparison": common,
        "scope": [
            "includes exactly the target packs generated by the real GDCC fixture, not a general OS SDK",
            "target runtime files are link-time resources, not target-machine runtime libc installations",
            "excludes native compiler library and external host runtime dependencies, Java code, GDCC fixture and compiled fixture outputs",
            "content-deduplication is a measured candidate bundle format, not a validated GDCC packaging change",
        ],
    }


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--tools", type=Path, required=True, help="setup_matrix_tools.py JSON")
    p.add_argument("--out", type=Path, required=True, help="fresh output directory")
    p.add_argument("--packs", type=Path, help="reuse six previously generated target pack dirs instead of re-extracting")
    p.add_argument("--skip-fixture-closure", action="store_true", help="skip optional -M fixture dependency measurement")
    p.add_argument("--keep-bundles", action="store_true", help="keep temporary measured ZIP files")
    args = p.parse_args()
    tools = json.loads(args.tools.read_text(encoding="utf-8"))
    out = args.out.resolve()
    out.mkdir(parents=True)
    packs = args.packs.resolve() if args.packs else None
    result = measurement(out, tools, packs=packs, keep=args.keep_bundles,
                         with_closure=not args.skip_fixture_closure)
    save_json(out / "resource-summary.json", result)
    print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
