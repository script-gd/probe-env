#!/usr/bin/env python3
"""Full source-built, native JNI distribution library (LLVM 20.1.8, -Os + ThinLTO).

Each supported host builds its own native machine code from the same pinned
source and embedded Support patches. Optional compression, XML and terminal
dependencies are disabled in every distribution build; unlike the earlier
Linux size matrix this avoids additional packaging-time host DLLs/DSOs.
Only system C/C++ runtimes are permitted. No stock LLVM component archive
participates in the link.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import time

from build_patched_support import VERSION, BASE_URL, invoke, answer, sha_file, patched_sources
from build_size_matrix import SOURCE_ASSET, SOURCE_SHA256, disk_info, save
from audit_native_size import read_sections

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "probe-zig-clang"))
from setup_matrix_tools import host_check, native_binary  # noqa: E402

PROJECT = Path(__file__).resolve().parent / "distribution-native"
HOSTS = tuple(f"{os_name}-{arch}" for os_name in ("linux", "windows", "macos")
              for arch in ("x64", "arm64"))
NAMES = {"linux": "libgdcc_jni_probe.so", "windows": "gdcc_jni_probe.dll",
         "macos": "libgdcc_jni_probe.dylib"}
TUS = {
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
OPTIONAL_OFF = ("ZLIB", "ZSTD", "LIBXML2", "LIBEDIT", "FFI", "CURL", "LIBPFM",
                "Z3_SOLVER", "DIA_SDK", "TERMINFO")


def fetch_source_native(work: Path, windows: bool) -> tuple[Path, dict]:
    archive = work / SOURCE_ASSET
    url = f"{BASE_URL}/{SOURCE_ASSET}"
    invoke(["curl.exe" if windows else "curl", "--fail", "--location", "--retry", "3",
            "--output", archive, url])
    actual = sha_file(archive)
    if actual != SOURCE_SHA256:
        raise RuntimeError(f"Source hash mismatch: {actual} != {SOURCE_SHA256}")
    print(f"Verified {SOURCE_ASSET} SHA-256 {actual}", flush=True)
    source = work / "source"
    source.mkdir()
    extracted = False
    # Native bsdtar copes well with deep test paths on Windows. Its input was
    # digest verified above. Strip off only the enclosing archive directory.
    if windows and (tar := shutil.which("tar.exe")):
        cmd = [tar, "-xf", str(archive), "-C", str(source), "--strip-components=1"]
        print("+", subprocess.list2cmdline(cmd), flush=True)
        p = subprocess.run(cmd, check=False)
        if p.returncode == 0 and (source / "llvm/CMakeLists.txt").is_file():
            extracted = True
        else:
            shutil.rmtree(source)
            source.mkdir()
    if not extracted:
        if windows:
            # Only the source subprojects and build infrastructure needed
            # for this target. Skip test-data symlinks and long test paths,
            # not production source files; tests/docs/examples are OFF.
            allowed = {"llvm", "clang", "lld", "cmake", "third-party", "libunwind"}
            excluded = {"test", "tests", "unittests", "docs", "examples", "benchmarks"}
            with tarfile.open(archive, "r:xz") as tf:
                for m in tf:
                    parts = m.name.replace("\\", "/").split("/")
                    if len(parts) < 2 or parts[1] not in allowed:
                        continue
                    if len(parts) > 2 and parts[1] in {"llvm", "clang", "lld"} and parts[2] in excluded:
                        continue
                    # Strip the archive directory just like --strip-components=1.
                    # Fail rather than silently discard a production source link.
                    import copy
                    m = copy.copy(m)
                    m.name = "/".join(parts[1:])
                    if m.islnk():
                        m.linkname = "/".join(m.linkname.replace("\\", "/").split("/")[1:])
                    tf.extract(m, source, filter="data")
        else:
            with tarfile.open(archive, "r:xz") as tf:
                tf.extractall(source, filter="data")
            roots = [p for p in source.iterdir() if p.is_dir() and
                     (p / "llvm/CMakeLists.txt").is_file()]
            if len(roots) != 1:
                raise RuntimeError(f"Unexpected source layout: {roots}")
            source = roots[0]
    if not all((source / part / "CMakeLists.txt").is_file()
               for part in ("llvm", "clang", "lld")):
        raise RuntimeError(f"Source extraction incomplete: {source}")
    if not (source / "libunwind/include").is_dir():
        raise RuntimeError("Source extraction missing libunwind headers")
    return source, {"asset": SOURCE_ASSET, "url": url, "sha256": actual,
                    "bytes": archive.stat().st_size}


def command_arguments(e: dict, windows: bool) -> list[str]:
    if "arguments" in e:
        return e["arguments"]
    return [x.strip('"') for x in shlex.split(e["command"], posix=not windows)]


def representative_flags(build: Path, windows: bool) -> dict:
    entries = json.loads((build / "compile_commands.json").read_text(encoding="utf-8"))
    result = {}
    for key, suffix in TUS.items():
        candidates = [e for e in entries if str(Path(e["file"]).resolve()).replace("\\", "/")
                      .endswith(suffix)]
        if len(candidates) != 1:
            raise RuntimeError(f"Expected one compile command for {key}, got {len(candidates)}")
        e = candidates[0]
        args = command_arguments(e, windows)
        normalized = [a.removeprefix("/clang:") for a in args]
        opts = [a for a in normalized if re.fullmatch(r"(?:-O(?:[0-3]|s|z|g|fast)?|/O[012dx])", a)]
        ltos = [a for a in normalized if a.startswith("-flto") or a == "-fno-lto"]
        if not opts or opts[-1] not in ("-Os", "/O1"):
            raise RuntimeError(f"{key}: expected effective -Os, got {opts}")
        # Windows recipe explicitly passes /clang:-Os; don't accidentally
        # accept a mere MSVC /O1 command when the GNU spelling was omitted.
        if "-Os" not in opts:
            raise RuntimeError(f"{key}: required -Os not in command: {opts}")
        if not ltos or ltos[-1] != "-flto=thin":
            raise RuntimeError(f"{key}: expected ThinLTO, got {ltos}")
        patched = any(a in ("-DLLVM_GDCC_EMBEDDED=1", "/DLLVM_GDCC_EMBEDDED=1") for a in args)
        if key in ("CrashRecoveryContext", "Signals", "Process") and not patched:
            raise RuntimeError(f"{key}: missing LLVM_GDCC_EMBEDDED definition")
        if windows and any(a.lower() in ("/md", "/mdd", "-md", "-mdd") for a in args):
            raise RuntimeError(f"{key}: /MT required, not DLL CRT")
        if windows and not any(a.lower() in ("/mt", "-mt") for a in args):
            raise RuntimeError(f"{key}: expected static /MT in compiler flags")
        output = e.get("output")
        if not output:
            for i, a in enumerate(args):
                if a == "-o" and i + 1 < len(args):
                    output = args[i + 1]
                    break
                if a.lower() == "/fo" and i + 1 < len(args):
                    output = args[i + 1]
                    break
                if a.lower().startswith("/fo") and len(a) > 3:
                    output = a[3:].strip('"')
                    break
        if not output:
            # Windows CMake embeds quotation marks after /Fo in a command
            # string. Recover the exact literal even with spaces.
            match = re.search(r'(?i)(?:^|\s)/Fo(?:"([^"]+)"|([^\s]+))', e.get("command", ""))
            if match:
                output = match.group(1) or match.group(2)
        if not output:
            raise RuntimeError(f"Cannot identify representative object for {key}")
        path = Path(e["directory"]) / output
        result[key] = {"source": e["file"], "optimization_flags": opts, "lto_flags": ltos,
                       "embedded_patch": patched, "output": str(path), "argv": args}
    return result


def check_objects(flags: dict) -> dict:
    result = {}
    for label, entry in flags.items():
        obj = Path(entry["output"])
        with obj.open("rb") as f:
            magic = f.read(4)
        if magic not in (b"BC\xc0\xde", b"\xde\xc0\x17\x0b"):
            raise RuntimeError(f"{label}: not actual LLVM bitcode ({magic.hex()}): {obj}")
        result[label] = {"path": str(obj), "bytes": obj.stat().st_size,
                         "format": "LLVM bitcode", "magic": magic.hex()}
    return result


def final_link_command(build: Path, name: str, windows: bool, mac: bool) -> str:
    data = invoke(["ninja", "-C", build, "-t", "commands", "gdcc_jni_probe"], capture=True)
    lines = data.decode("utf-8", errors="replace").splitlines()
    matches = []
    for line in lines:
        if name not in line:
            continue
        if windows:
            if re.search(r'/out:(?:"[^"]*|[^\s"]*)' + re.escape(name), line, re.I):
                matches.append(line)
        elif re.search(r'(?:^|\s)-o\s+(?:"[^"]*|[^\s"]*)' + re.escape(name), line):
            matches.append(line)
    if len(matches) != 1:
        raise RuntimeError(f"Expected one final {name} link command: {len(matches)}")
    command = matches[0]
    if windows:
        if not re.search(r"lld-link(?:\.exe)?", command, re.I):
            raise RuntimeError("Final Windows DLL must use lld-link")
        if "/def:" not in command.lower() or "/opt:ref" not in command.lower():
            raise RuntimeError("Final Windows DLL missing export/ref policy")
    else:
        if "-flto=thin" not in command or "-Os" not in command or "-fuse-ld=" not in command:
            raise RuntimeError("Final link missing -Os, ThinLTO, or matching LLD invocation")
        if mac and "-exported_symbols_list," not in command:
            raise RuntimeError("Final Mach-O export list missing")
        if not mac and "--version-script=" not in command:
            raise RuntimeError("Final ELF export list missing")
    # The direct graph uses in-tree CMake targets; ensure source component
    # archives are in the target's generated dependency graph even when a
    # response file hides their names from the link invocation.
    ninja = (build / "build.ninja").read_text(encoding="utf-8")
    components = ["clangDriver", "clangFrontend", "clangCodeGen", "LLVMSupport",
                  "lldELF", "lldCOFF", "lldMinGW", "lldMachO"]
    for component in components:
        nm = f"{component}.lib" if windows else f"lib{component}.a"
        if nm not in ninja:
            raise RuntimeError(f"Source dependency graph missing {nm}")
    return command


def dependency_audit(library: Path, host: str, toolbin: Path) -> dict:
    os_name = host.split("-")[0]
    exe = ".exe" if os_name == "windows" else ""
    reports = {}
    if os_name == "linux":
        report = answer([toolbin / "llvm-readelf", "-d", library])
        deps = sorted(set(re.findall(r"\(NEEDED\).*?\[([^\]]+)\]", report)))
        allowed = {"libc.so.6", "libm.so.6", "libstdc++.so.6", "libgcc_s.so.1",
                   "ld-linux-x86-64.so.2", "ld-linux-aarch64.so.1", "libpthread.so.0",
                   "librt.so.1", "libdl.so.2"}
        bad = [d for d in deps if d not in allowed]
        ldd = answer(["ldd", library])
        reports.update(dynamic=report, ldd=ldd)
        if "not found" in ldd:
            raise RuntimeError("Unresolved ELF dependency")
        symbols = answer([toolbin / "llvm-nm", "--dynamic", "--defined-only", "--extern-only", library])
        exports = sorted({line.split()[-1] for line in symbols.splitlines() if line.strip()})
    elif os_name == "macos":
        report = answer(["otool", "-L", library])
        deps = []
        for line in report.splitlines()[1:]:
            dep = line.strip().split(" (compatibility version", 1)[0]
            if dep.endswith("/" + library.name) or dep == library.name:
                continue
            if dep:
                deps.append(dep)
        deps = sorted(set(deps))
        bad = [d for d in deps if not d.startswith(("/usr/lib/", "/System/Library/"))]
        symbols = answer([toolbin / "llvm-nm", "--defined-only", "--extern-only", library])
        exports = sorted({line.split()[-1] for line in symbols.splitlines() if line.strip()})
        # llvm-nm uses the Mach-O assembler underscore on this platform.
        exports = [x.removeprefix("_") for x in exports]
        reports.update(dylibs=report)
    else:
        imports = answer([toolbin / ("llvm-readobj" + exe), "--coff-imports", library])
        deps = sorted(set(re.findall(r"(?im)^\s*Name:\s*(\S+\.dll)\s*$", imports)))
        allowed = {"kernel32.dll", "kernelbase.dll", "ntdll.dll", "advapi32.dll",
                   "shell32.dll", "shlwapi.dll", "version.dll", "psapi.dll", "dbghelp.dll",
                   "user32.dll", "gdi32.dll", "ws2_32.dll", "ole32.dll", "oleaut32.dll",
                   "bcrypt.dll", "bcryptprimitives.dll", "crypt32.dll", "secur32.dll",
                   "iphlpapi.dll", "normaliz.dll", "winmm.dll", "rpcrt4.dll",
                   "msvcrt.dll", "ucrtbase.dll"}
        bad = [d for d in deps if d.lower() not in allowed and
               not d.lower().startswith(("api-ms-win-", "ext-ms-win-"))]
        symbols = answer([toolbin / ("llvm-readobj" + exe), "--coff-exports", library])
        exports = sorted(set(re.findall(r"(?m)^\s*Name:\s*(\S+)\s*$", symbols)))
        reports.update(imports=imports)
    if not deps:
        raise RuntimeError("Dependency inspection produced no system imports; check parser")
    if bad:
        raise RuntimeError(f"Non-system native dependencies: {bad}")
    if exports != ["Java_Probe_invoke"]:
        raise RuntimeError(f"Unexpected exported symbols: {exports[:20]}")
    reports["symbol_report"] = symbols
    return {"dependencies": deps, "dynamic_exports": exports, "reports": reports,
            "only_system_dependencies": True}


def clang_settings(host: str, toolbin: Path, jobs: int, thin_jobs: int) -> tuple[list[str], dict]:
    os_name, arch = host.split("-")
    win, mac = os_name == "windows", os_name == "macos"
    suffix = ".exe" if win else ""
    cc = toolbin / ("clang-cl.exe" if win else "clang")
    cxx = cc if win else toolbin / "clang++"
    linker = toolbin / ("lld-link.exe" if win else "ld64.lld" if mac else "ld.lld")
    ar = toolbin / ("llvm-lib.exe" if win else "llvm-ar")
    nm = toolbin / ("llvm-nm" + suffix)
    ranlib = toolbin / "llvm-ranlib"
    for tool in [cc, cxx, linker, ar, nm] + ([] if win else [ranlib]):
        if not tool.is_file():
            raise RuntimeError(f"Missing bootstrap tool: {tool}")
    compiler_record = answer([cc, "--version"])
    linker_record = answer([linker, "--version"])
    bootstrap = "22.1.8" if win else VERSION
    if not re.search(r"\bclang version " + re.escape(bootstrap) + r"\b", compiler_record):
        raise RuntimeError(f"Bootstrap compiler must be LLVM {bootstrap}")
    if not re.search(r"\bLLD " + re.escape(bootstrap) + r"\b", linker_record):
        raise RuntimeError(f"Bootstrap linker must be LLD {bootstrap}")
    flags = [
        f"-DCMAKE_C_COMPILER={cc}", f"-DCMAKE_CXX_COMPILER={cxx}",
        f"-DCMAKE_LINKER={linker}", f"-DCMAKE_AR={ar}", f"-DCMAKE_NM={nm}",
        "-DCMAKE_EXPORT_COMPILE_COMMANDS=ON",
    ]
    opt = "/clang:-Os /DNDEBUG" if win else "-Os -DNDEBUG"
    flags += [f"-DCMAKE_C_FLAGS_RELEASE={opt}", f"-DCMAKE_CXX_FLAGS_RELEASE={opt}"]
    if win:
        flags += [
            "-DCMAKE_C_FLAGS=-DLLVM_GDCC_EMBEDDED=1",
            "-DCMAKE_CXX_FLAGS=-DLLVM_GDCC_EMBEDDED=1",
            "-DCMAKE_MSVC_RUNTIME_LIBRARY=MultiThreaded",
            "-DCMAKE_POLICY_DEFAULT_CMP0091=NEW",
            "-DLLVM_ENABLE_PDB=OFF",
        ]
        link_flags = (f"/opt:lldltojobs={thin_jobs} "
                      "/lldltocachepolicy:cache_size_bytes=1g")
        # Windows CMake invokes lld-link directly. LLVM_USE_LINKER would
        # pass GNU driver's -fuse-ld to lld-link; don't set it here.
    else:
        flags += [f"-DCMAKE_RANLIB={ranlib}", "-DLLVM_USE_LINKER=lld"]
        c_flags = "-DLLVM_GDCC_EMBEDDED=1"
        cxx_flags = c_flags
        # CMake project() tests compiler before LLVM_USE_LINKER applies.
        link_flags = (f"-fuse-ld={linker} -Wl,--thinlto-jobs={thin_jobs} "
                      "-Wl,--thinlto-cache-policy=cache_size_bytes=1g")
        if mac:
            sdk = Path(answer(["xcrun", "--sdk", "macosx", "--show-sdk-path"]))
            xcode_cxx = Path(answer(["xcrun", "--sdk", "macosx", "--find", "clang++"]))
            headers = xcode_cxx.parent.parent / "include/c++/v1"
            if not (headers / "__config").is_file():
                headers = sdk / "usr/include/c++/v1"
            cxx_tbd = sdk / "usr/lib/libc++.tbd"
            if not (headers / "__config").is_file() or not cxx_tbd.is_file():
                raise RuntimeError(f"Xcode libc++ headers/SDK stub missing: {headers}, {cxx_tbd}")
            # Conda's own libc++ isn't an acceptable extra dependency.
            # Build against Apple's installed header set and link precisely
            # its SDK stub, which encodes /usr/lib/libc++.1.dylib.
            c_flags += " --no-default-config"
            cxx_flags += f' --no-default-config -nostdinc++ -isystem "{headers}"'
            flags += [
                f"-DCMAKE_OSX_SYSROOT={sdk}",
                f"-DCMAKE_OSX_ARCHITECTURES={'x86_64' if arch == 'x64' else 'arm64'}",
                "-DCMAKE_OSX_DEPLOYMENT_TARGET=11.0",
                f'-DCMAKE_CXX_STANDARD_LIBRARIES:STRING=-nostdlib++ "{cxx_tbd}"',
                "-DCMAKE_SKIP_RPATH=ON",
            ]
        flags += [f"-DCMAKE_C_FLAGS={c_flags}", f"-DCMAKE_CXX_FLAGS={cxx_flags}"]
    flags += [f"-DCMAKE_SHARED_LINKER_FLAGS={link_flags}",
              f"-DCMAKE_EXE_LINKER_FLAGS={link_flags}"]
    # Never use prebuilt TableGen of a different LLVM source version.
    native_tablegens = ("llvm-tblgen", "llvm-min-tblgen", "clang-tblgen")
    if bootstrap == VERSION and all((toolbin / name).is_file() for name in native_tablegens):
        flags.append(f"-DLLVM_NATIVE_TOOL_DIR={toolbin}")
        tablegen = "matching installed native tools"
    else:
        tablegen = "built from pinned source"
    return flags, {"compiler": compiler_record, "linker": linker_record,
                   "version": bootstrap, "tablegen": tablegen}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--host", choices=HOSTS, required=True)
    ap.add_argument("--llvm-bin", type=Path, required=True)
    ap.add_argument("--work", type=Path, required=True)
    ap.add_argument("--stage", "--out", dest="stage", type=Path)
    ap.add_argument("--jobs", type=int, default=min(os.cpu_count() or 1, 4))
    ap.add_argument("--thinlto-jobs", type=int, default=2)
    ap.add_argument("--cmake-arg", action="append", default=[])
    ap.add_argument("--c-only-feature", action="append", default=[],
                    choices=("bytecode", "targets", "offload", "parallel", "objc", "cxx"),
                    help="Apply a real source ablation; may repeat. Experimental Linux x64 only.")
    ap.add_argument("--c-only-preflight", action="store_true",
                    help="Compile modified source objects before the complete native target.")
    args = ap.parse_args()
    host_check(args.host)
    if args.c_only_feature and args.host != "linux-x64":
        ap.error("C-only source ablations are initially limited to Linux x64")
    if args.c_only_preflight and not args.c_only_feature:
        ap.error("preflight requires --c-only-feature")
    if args.jobs < 1 or args.thinlto_jobs < 1:
        ap.error("job counts must be positive")
    os_name = args.host.split("-")[0]
    win, mac = os_name == "windows", os_name == "macos"
    toolbin = args.llvm_bin.resolve(strict=True)
    work = args.work.resolve()
    work.mkdir(parents=True, exist_ok=False)
    stage = (args.stage or Path("dist-native") / args.host).resolve()
    if stage.exists():
        raise RuntimeError(f"Stage is not fresh: {stage}")
    build = work / "build"
    name = NAMES[os_name]
    metadata_path = work / "metadata.json"
    metadata = {
        "status": "started", "host": args.host, "llvm_version": VERSION,
        "opt": "Os", "lto": "thin", "jobs": args.jobs, "thinlto_jobs": args.thinlto_jobs,
        "targets": ["X86", "AArch64"], "optional_dependencies_disabled": list(OPTIONAL_OFF),
        "feature_difference_from_linux_size_matrix":
            "zlib/zstd/libxml2/libedit disabled uniformly for distribution",
        "disk_initial": disk_info(work),
    }
    save(metadata_path, metadata)
    start = time.monotonic()
    try:
        tool_flags, compiler_info = clang_settings(args.host, toolbin, args.jobs, args.thinlto_jobs)
        metadata["bootstrap"] = compiler_info
        source, source_record = fetch_source_native(work, win)
        if win:
            from build_patched_support_windows import patched_sources_windows
            units, patches = patched_sources_windows(source, work)
        else:
            units, patches = patched_sources(source)
        metadata.update(source=source_record, patched_units=units, patches=patches,
                        source_preparation_seconds=time.monotonic() - start)
        if args.c_only_feature:
            import importlib.util
            patcher = PROJECT.parent / "c-only" / "apply.py"
            spec = importlib.util.spec_from_file_location("gdcc_c_only_apply", patcher)
            if spec is None or spec.loader is None:
                raise RuntimeError(f"Cannot load {patcher}")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            patch_report = module.apply(source, args.c_only_feature)
            save(work / "c-only-patch-report.json", patch_report)
            metadata.update(c_only_features=patch_report["features"],
                            c_only_changed_files=patch_report["changed_files_total"])
            save(metadata_path, metadata)
            tool_flags += ["-DGDCC_CLANG_C_ONLY=ON",
                           "-DCMAKE_C_FLAGS=-DLLVM_GDCC_EMBEDDED=1 -DGDCC_CLANG_C_ONLY=1",
                           "-DCMAKE_CXX_FLAGS=-DLLVM_GDCC_EMBEDDED=1 -DGDCC_CLANG_C_ONLY=1"]
        cmake = ["cmake", "-S", source / "llvm", "-B", build, "-G", "Ninja",
                 "-DCMAKE_BUILD_TYPE=Release", *tool_flags,
                 "-DLLVM_ENABLE_PROJECTS=clang;lld",
                 "-DLLVM_EXTERNAL_PROJECTS=gdcc_jni",
                 f"-DLLVM_EXTERNAL_GDCC_JNI_SOURCE_DIR={PROJECT}",
                 "-DLLVM_TARGETS_TO_BUILD=X86;AArch64",
                 "-DLLVM_EXPERIMENTAL_TARGETS_TO_BUILD=", "-DLLVM_ENABLE_RUNTIMES=",
                 "-DLLVM_ENABLE_PIC=ON", "-DCMAKE_POSITION_INDEPENDENT_CODE=ON",
                 "-DBUILD_SHARED_LIBS=OFF", "-DLLVM_BUILD_LLVM_DYLIB=OFF",
                 "-DLLVM_LINK_LLVM_DYLIB=OFF", "-DCLANG_LINK_CLANG_DYLIB=OFF",
                 "-DLLVM_ENABLE_ASSERTIONS=OFF", "-DLLVM_ENABLE_DUMP=OFF",
                 "-DLLVM_ENABLE_RTTI=OFF", "-DLLVM_ENABLE_EH=OFF",
                 "-DLLVM_ENABLE_UNWIND_TABLES=ON", "-DLLVM_ENABLE_THREADS=ON",
                 "-DLLVM_ENABLE_PLUGINS=OFF", "-DLLVM_EXPORT_SYMBOLS_FOR_PLUGINS=OFF",
                 "-DLLVM_INCLUDE_TESTS=OFF", "-DLLVM_INCLUDE_BENCHMARKS=OFF",
                 "-DLLVM_INCLUDE_EXAMPLES=OFF", "-DLLVM_INCLUDE_DOCS=OFF",
                 "-DLLVM_INCLUDE_TOOLS=ON", "-DLLVM_BUILD_TOOLS=OFF",
                 "-DCLANG_BUILD_TOOLS=OFF", "-DLLD_BUILD_TOOLS=OFF",
                 "-DLLVM_BUILD_UTILS=OFF", "-DLLVM_ENABLE_BINDINGS=OFF",
                 "-DLLVM_PARALLEL_LINK_JOBS=1", "-DLLVM_ENABLE_LTO=Thin",
                 "-DLLVM_ENABLE_FATLTO=OFF",
                 *[f"-DLLVM_ENABLE_{dep}=OFF" for dep in OPTIONAL_OFF],
                 *args.cmake_arg]
        metadata["cmake_argv"] = list(map(str, cmake))
        save(metadata_path, metadata)
        configure_start = time.monotonic()
        invoke(cmake)
        verified = representative_flags(build, win)
        save(work / "compile-flags.json", verified)
        link = final_link_command(build, name, win, mac)
        (work / "jni-link-command.txt").write_text(link + "\n", encoding="utf-8")
        metadata.update(status="configured", configure_seconds=time.monotonic() - configure_start,
                        compile_flags_verified=True, final_link_flags_verified=True,
                        disk_after_configure=disk_info(work))
        save(metadata_path, metadata)
        build_start = time.monotonic()
        if args.c_only_preflight:
            # Let Ninja satisfy generated header/TableGen dependencies, but
            # compile patched translation units before the many unrelated
            # unmodified LLVM TUs. Reuse every successful object in the full build.
            changed = {str((source / p).resolve()) for p in patch_report["changed_paths"]}
            bridge = str((PROJECT.parent / "bridge.cpp").resolve())
            commands = json.loads((build / "compile_commands.json").read_text(encoding="utf-8"))
            outputs = list(dict.fromkeys(e["output"] for e in commands
                if "output" in e and str(Path(e["file"]).resolve()) in changed | {bridge}))
            if not outputs:
                raise RuntimeError("No patched TU preflight targets found")
            save(work / "c-only-preflight-targets.json", outputs)
            print(f"Beginning C-only preflight for {len(outputs)} objects", flush=True)
            # Ninja accepts relative object paths from compile_commands output.
            invoke(["ninja", "-C", build, "-j", str(args.jobs), "-k", "3", *outputs])
            print("C-only object preflight completed", flush=True)
        invoke(["cmake", "--build", build, "--target", "gdcc_jni_probe",
                "--parallel", str(args.jobs)])
        library = build / "lib" / name
        if not library.is_file():
            raise RuntimeError(f"Built library missing: {library}")
        native_binary(library, args.host)
        objects = check_objects(verified)
        save(work / "object-formats.json", objects)
        stage.mkdir(parents=True)
        staged = stage / name
        shutil.copy2(library, staged)
        if mac:
            invoke(["/usr/bin/strip", "-S", "-x", staged])
            invoke(["codesign", "--force", "--sign", "-", staged])
            invoke(["codesign", "--verify", "--strict", staged])
        else:
            invoke([toolbin / ("llvm-strip.exe" if win else "llvm-strip"),
                    "--strip-unneeded", staged])
        native_binary(staged, args.host)
        deps = dependency_audit(staged, args.host, toolbin)
        licenses = stage / "licenses"
        licenses.mkdir()
        for project in ("llvm", "clang", "lld"):
            src = source / project / "LICENSE.TXT"
            shutil.copy2(src, licenses / f"{project}-LICENSE.TXT")
        try:
            raw_sections = read_sections(library)
            stripped_sections = read_sections(staged)
        except Exception as e:
            raw_sections = stripped_sections = {"optional_section_parse_error": str(e)}
        metadata.update(status="built", build_seconds=time.monotonic() - build_start,
                        total_seconds=time.monotonic() - start,
                        native_lib=name, raw_bytes=library.stat().st_size,
                        raw_sha256=sha_file(library), stripped_bytes=staged.stat().st_size,
                        bytes=staged.stat().st_size, sha256=sha_file(staged),
                        stripped_sha256=sha_file(staged), actual_objects_verified=True,
                        disk_after_build=disk_info(work),
                        raw_sections=raw_sections, stripped_sections=stripped_sections,
                        **deps)
        save(metadata_path, metadata)
        save(stage / "metadata.json", metadata)
        print(json.dumps(metadata, indent=2, ensure_ascii=False), flush=True)
    except BaseException as error:
        metadata.update(status="failed", failure=str(error),
                        total_seconds=time.monotonic() - start, disk_at_failure=disk_info(work))
        save(metadata_path, metadata)
        raise


if __name__ == "__main__":
    main()
