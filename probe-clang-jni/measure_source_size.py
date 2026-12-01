#!/usr/bin/env python3
"""Measure a source-built Linux JNI shared library, without relinking it.

Keep raw and stripped file measurements distinct. The archive-to-JNI build
is performed by build_size_matrix.py. ZIP Deflate level 6 is the same metric
as audit_native_size.py, not a loadable compressed native binary.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import re
import shlex
import shutil
from pathlib import Path

from audit_native_size import read_sections, run, save, zip_bytes
from audit_link_map import summarize_map


def digest(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def assert_elf_x64(path: Path) -> None:
    with path.open("rb") as f:
        h = f.read(64)
    if h[:6] != b"\x7fELF\x02\x01" or h[18:20] != b"\x3e\0":
        raise RuntimeError(f"Expected native x86-64 ELF library: {path}")


def build_flags(build_dir: Path, opt: str, lto: str) -> dict:
    """Record evidence for representatives of every linked subsystem.

    Host-only TableGen executables may use different flags. Verify the real
    bridge, three patched Support TUs, Clang Driver/Sema/CodeGen and all three
    LLD drivers, not configure-only cache claims.
    """
    entries = json.loads((build_dir / "compile_commands.json").read_text())
    required = {
        "bridge": "/probe-clang-jni/bridge.cpp",
        "CrashRecoveryContext": "/llvm/lib/Support/CrashRecoveryContext.cpp",
        "Signals": "/llvm/lib/Support/Signals.cpp",
        "Process": "/llvm/lib/Support/Process.cpp",
        "clangDriver": "/clang/lib/Driver/Driver.cpp",
        "clangSema": "/clang/lib/Sema/Sema.cpp",
        "clangCodeGen": "/clang/lib/CodeGen/CodeGenModule.cpp",
        "lldELF": "/lld/ELF/Driver.cpp",
        "lldCOFF": "/lld/COFF/Driver.cpp",
        "lldMachO": "/lld/MachO/Driver.cpp",
    }
    result = {}
    for label, suffix in required.items():
        matches = [e for e in entries if str(Path(e["file"]).resolve()).endswith(suffix)]
        if len(matches) != 1:
            raise RuntimeError(f"Expected one compile command for {label} ({suffix}), got {len(matches)}")
        e = matches[0]
        args = e.get("arguments") or shlex.split(e["command"])
        opts = [a for a in args if re.fullmatch(r"-O(?:[0-3]|s|z|g|fast)?",a)]
        ltos = [a for a in args if a == "-fno-lto" or a.startswith("-flto")]
        if not opts or opts[-1] != "-" + opt:
            raise RuntimeError(f"{label}: expected effective -{opt}, found {opts}")
        if lto == "thin" and (not ltos or ltos[-1] != "-flto=thin"):
            raise RuntimeError(f"{label}: expected ThinLTO compile, found {ltos}")
        if lto == "none" and ltos and ltos[-1] != "-fno-lto":
            raise RuntimeError(f"{label}: unexpected LTO compile: {ltos}")
        if label in ("CrashRecoveryContext", "Signals", "Process") and "-DLLVM_GDCC_EMBEDDED=1" not in args:
            raise RuntimeError(f"{label}: missing embedded patch definition")
        result[label] = {"source": e["file"], "optimization_flags": opts, "lto_flags": ltos,
                         "embedded_patch": "-DLLVM_GDCC_EMBEDDED=1" in args, "argv": args}
    return result


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--native-lib", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--llvm-bin", type=Path, required=True)
    ap.add_argument("--opt", choices=("O3","Os","Oz"), required=True)
    ap.add_argument("--lto", choices=("none","thin"), required=True)
    ap.add_argument("--build-dir", type=Path, required=True)
    a = ap.parse_args()
    lib=a.native_lib.resolve(strict=True); build_dir=a.build_dir.resolve(strict=True)
    llvm=a.llvm_bin.resolve(strict=True); out=a.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    compact_dir=out/"compact"; compact_dir.mkdir()
    compact=compact_dir/lib.name
    assert_elf_x64(lib)
    evidence=build_flags(build_dir,a.opt,a.lto)
    save(out/"compile-flags.json", evidence)

    raw=read_sections(lib)
    assert raw["format"]=="elf" and sum(raw["groups"].values())==raw["file_bytes"]
    save(out/"raw-sections.json",raw)
    shutil.copy2(lib,compact)
    run([llvm/"llvm-strip", "--strip-unneeded", compact],out/"strip.log")
    stripped=read_sections(compact)
    assert stripped["format"]=="elf" and sum(stripped["groups"].values())==stripped["file_bytes"]
    save(out/"stripped-sections.json",stripped)
    assert_elf_x64(compact)
    raw_zip=zip_bytes(lib,out/"raw.zip")
    stripped_zip=zip_bytes(compact,out/"stripped.zip")
    result={
        "host":"linux-x64", "opt":a.opt,"lto":a.lto,
        "raw_bytes":raw["file_bytes"],"stripped_bytes":stripped["file_bytes"],
        "raw_zip_bytes":raw_zip,"stripped_zip_bytes":stripped_zip,
        "sha256_raw":digest(lib),"sha256_stripped":digest(compact),
        "sections_raw":raw["groups"],"sections_stripped":stripped["groups"],
        "native_lib":str(lib),"compact_lib":str(compact),
        "compile_flags_verified":True,"status":"measured",
    }
    save(out/"size-summary.json", result)

    maps=sorted(build_dir.glob("**/jni-link.map"))
    if len(maps)==1:
        path=maps[0]
        with path.open("rb") as f,gzip.open(out/"jni-link.map.gz","wb",compresslevel=5) as g:
            shutil.copyfileobj(f,g)
        # ThinLTO codegen emits combined lto.tmp input objects, so archive
        # attribution isn't necessarily meaningful; section bytes still exact.
        try:
            save(out/"map-summary.json",summarize_map(path,"elf"))
        except Exception as exc:
            (out/"map-error.log").write_text(str(exc)+"\n",encoding="utf-8")
    else:
        (out/"map-error.log").write_text(f"Expected one map, found {maps}\n")

    nm=run([llvm/"llvm-nm","--dynamic","--defined-only","--format=posix",compact],
           out/"dynamic-exports.log").stdout
    exports={line.split()[0].split("@",1)[0] for line in nm.splitlines() if len(line.split())>1}
    if exports != {"Java_Probe_invoke"}:
        raise RuntimeError(f"Unexpected JNI dynamic exports: {sorted(exports)[:30]} ({len(exports)})")
    deps=run(["ldd",compact],out/"ldd.log").stdout
    if re.search(r"\b(?:libLLVM|libclang|liblld)[^\s]*\.so",deps,re.I) or "not found" in deps:
        raise RuntimeError("Unexpected shared LLVM/Clang/LLD or unresolved dependency: "+deps)
    run([llvm/"llvm-readelf","-d",compact],out/"dynamic-section.log")
    result.update(status="measured_and_abi_checked",dynamic_exports=sorted(exports))
    save(out/"size-summary.json",result)
    print(json.dumps(result,indent=2),flush=True)


if __name__=="__main__":
    main()
