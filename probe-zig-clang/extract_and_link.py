#!/usr/bin/env python3
"""Extract a C shared-library target kit using Zig 0.15.2, then replay it with Clang/LLD.

This is a command-line feasibility probe, not an in-process compiler or a general
sysroot exporter.  It intentionally fails on unexpected linker inputs or search
paths rather than silently using the host SDK.
"""

from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Sequence
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass


ZIG_VERSION = "0.15.2"


@dataclass(frozen=True)
class Target:
    zig: str
    os: str
    arch: str
    extension: str
    flavor: str
    driver: str


TARGETS = {
    "x86_64-linux": Target("x86_64-linux-gnu.2.17", "linux", "x86_64", ".so", "gnu", "ld.lld"),
    "aarch64-linux": Target("aarch64-linux-gnu.2.17", "linux", "aarch64", ".so", "gnu", "ld.lld"),
    "x86_64-windows": Target("x86_64-windows-gnu", "windows", "x86_64", ".dll", "link", "lld-link"),
    "aarch64-windows": Target("aarch64-windows-gnu", "windows", "aarch64", ".dll", "link", "lld-link"),
    "x86_64-macos": Target("x86_64-macos.11.0-none", "macos", "x86_64", ".dylib", "darwin", "ld64.lld"),
    "aarch64-macos": Target("aarch64-macos.11.0-none", "macos", "aarch64", ".dylib", "darwin", "ld64.lld"),
}
TARGET_ALIASES = {spec.zig: name for name, spec in TARGETS.items()}
TARGET_ALIASES.update({
    "x86_64-linux-gnu": "x86_64-linux",
    "aarch64-linux-gnu": "aarch64-linux",
    "x86_64-macos.11.0": "x86_64-macos",
    "aarch64-macos.11.0": "aarch64-macos",
    "arm64-macos": "aarch64-macos",
    "arm64-windows": "aarch64-windows",
    "arm64-linux": "aarch64-linux",
})


def executable(value: str) -> Path:
    # Do not resolve symlinks here: lld's flavor depends on argv[0].
    path = Path(value).absolute()
    if path.is_file():
        return path
    if os.name == "nt" and not path.name.lower().endswith(".exe"):
        with_exe = path.with_name(path.name + ".exe")
        if with_exe.is_file():
            return with_exe
    resolved = shutil.which(value)
    if resolved:
        return Path(resolved).absolute()
    raise RuntimeError(f"executable not found: {value}")


def tool_name(value: str) -> str:
    # Trace command names can contain either slash spelling and an optional
    # .exe suffix. Do not resolve the executable symlink; its name selects LLD.
    return value.replace("\\", "/").rsplit("/", 1)[-1].lower().removesuffix(".exe")


def lld_command(value: str, target: Target) -> list[str]:
    path = Path(value).absolute()
    suffixes = (".exe", "") if os.name == "nt" else ("",)

    def find(directory: Path, name: str) -> Path | None:
        for suffix in suffixes:
            candidate = directory / (name + suffix)
            if candidate.is_file():
                return candidate
        return None

    if path.is_dir():
        named = find(path, target.driver)
        if named is not None:
            return [str(named)]
        generic = find(path, "lld")
        if generic is not None:
            return [str(generic), "-flavor", target.flavor]
        raise RuntimeError(f"no {target.driver} or lld in {path}")
    path = executable(value)
    base = tool_name(path.name)
    if base == target.driver:
        return [str(path)]
    named = find(path.parent, target.driver)
    if named is not None:
        return [str(named)]
    if base == "lld":
        return [str(path), "-flavor", target.flavor]
    raise RuntimeError(f"{path} is not {target.driver}; use an LLD bin directory or the generic lld executable")


def within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def at_path(token: str, cwd: Path) -> Path:
    candidate = Path(token)
    return (candidate if candidate.is_absolute() else cwd / candidate).resolve()


def trace_path(token: str, cwd: Path) -> Path | None:
    """Resolve a possible pathname, never a linker/frontend option.

    Windows rejects many ordinary arguments as invalid pathnames (for
    example -MACHINE:ARM64 and -MLLVM:-float-abi=hard).  A trace also contains
    integers, emulation names, and other non-file arguments.  Explicit output
    and file-option operands are still parsed separately with strict at_path.
    """
    if not token or token.startswith(("-", "@")):
        return None
    if os.name == "nt":
        # An absolute Windows filename has a drive prefix or a UNC/rooted
        # spelling.  COFF options written as /DLL or /ENTRY:... are not files.
        _, rest = os.path.splitdrive(token)
        if any(char in rest for char in ':*?"<>|'):
            return None
    try:
        return at_path(token, cwd)
    except (OSError, ValueError):
        return None


def path_spelling(value: str | Path) -> str:
    text = str(value).replace("\\", "/")
    # GetFinalPathNameByHandle or a Windows tool can emit long-path prefixes.
    if text.lower().startswith("//?/unc/"):
        text = "//" + text[8:]
    elif text.startswith("//?/"):
        text = text[4:]
    if os.name == "nt":
        return text.casefold()
    return text


def references_path(argument: str, directory: Path) -> bool:
    # Also catches paths inside joined flags.  Case and slash spellings may
    # differ between Python and Zig/Clang on Windows.
    return path_spelling(directory) in path_spelling(argument)


def safe_trace_path(path: Path) -> None:
    # Zig 0.15.2's Compilation.dump_argv simply joins raw argv with spaces;
    # argument boundaries cannot be recovered if any path contains whitespace.
    if re.search(r"[\s\"']", str(path)) or not str(path).isascii():
        raise RuntimeError(f"Zig trace cannot safely round-trip this path: {path}. Use an ASCII path without whitespace or quotes.")


def environment(stage: Path) -> dict[str, str]:
    env = os.environ.copy()
    # Suppress environment-based implicit includes, libraries, Clang configs,
    # and accidental use of another Zig SDK.
    for key in (
        "CPATH", "C_INCLUDE_PATH", "CPLUS_INCLUDE_PATH", "OBJC_INCLUDE_PATH",
        "LIBRARY_PATH", "INCLUDE", "LIB", "LIBPATH", "SDKROOT",
        "MACOSX_DEPLOYMENT_TARGET", "CL", "_CL_", "CCC_OVERRIDE_OPTIONS",
        "CC", "CXX", "ZIG_LIBC", "ZIG_LIB_DIR", "CFLAGS", "LDFLAGS",
    ):
        env.pop(key, None)
    env["ZIG_GLOBAL_CACHE_DIR"] = str(stage / "global-cache")
    env["ZIG_LOCAL_CACHE_DIR"] = str(stage / "local-cache")
    env["ZIG_VERBOSE_CC"] = "1"
    env["ZIG_VERBOSE_LINK"] = "1"
    return env


def run(command: list[str], cwd: Path, env: dict[str, str], log: Path | None = None) -> subprocess.CompletedProcess[str]:
    print("+", subprocess.list2cmdline(command), flush=True)
    result = subprocess.run(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, encoding="utf-8", errors="replace", shell=False)
    if log is not None:
        log.write_text(result.stdout + "\n--- stderr ---\n" + result.stderr,
                       encoding="utf-8")
    if result.returncode:
        raise RuntimeError(f"command failed ({result.returncode}): {command[0]}\n"
                           f"{result.stdout[-4000:]}\n{result.stderr[-8000:]}")
    return result


def discover_headers(zig: Path, target: Target, stage: Path, env: dict[str, str], out: Path) -> tuple[Path, list[Path]]:
    result = run([str(zig), "libc", "-target", target.zig, "-includes"],
                 stage, env, out / "zig-includes.log")
    dirs = [at_path(line.strip(), stage) for line in result.stdout.splitlines() if line.strip()]
    if not dirs:
        raise RuntimeError("zig libc -includes returned no directories")
    existing = [path for path in dirs if path.is_dir()]
    if not existing:
        raise RuntimeError(f"no existing Zig include directories: {dirs}")
    # All selected headers must be part of Zig's bundled libc, not a discovered
    # host /usr/include, Xcode installation, or Windows SDK.
    roots = set()
    for path in dirs:
        if path.parent.name != "include" or path.parent.parent.name != "libc":
            raise RuntimeError(f"unexpected non-bundled libc include: {path}")
        roots.add(path.parents[2])
    if len(roots) != 1:
        raise RuntimeError(f"expected one Zig resource root, got {roots}")
    zig_lib = roots.pop()
    if not (zig_lib / "include").is_dir():
        raise RuntimeError(f"not a Zig resource directory: {zig_lib}")
    safe_trace_path(zig_lib)
    pack_headers = out / "pack" / "include"
    pack_headers.mkdir(parents=True)
    copied = []
    for path in existing:
        dest = pack_headers / path.name
        if not dest.exists():
            shutil.copytree(path, dest)
        copied.append(dest)
    return zig_lib, copied


def source_command(trace: str, source: Path, stage: Path) -> list[str]:
    candidates = []
    for line in trace.splitlines():
        argv = line.split()
        if len(argv) > 3 and tool_name(argv[1]) == "clang" and "-target" in argv:
            if any(trace_path(arg, stage) == source for arg in argv[2:]):
                candidates.append(argv)
    if len(candidates) != 1:
        raise RuntimeError(f"expected one verbose Zig source command, got {len(candidates)}")
    return candidates[0]


def compile_policy(argv: list[str], target: Target) -> tuple[str, list[str]]:
    triple = argv[argv.index("-target") + 1]
    macros = (
        "-D__GLIBC_MINOR__=",
        "-D__MSVCRT_VERSION__=",
        "-D_WIN32_WINNT=",
        "-D__CRT__NO_INLINE",
    )
    relevant = [arg for arg in argv if arg.startswith(macros)]
    relevant.extend(arg for arg in argv if arg.startswith("-mmacos-version-min="))
    if target.os == "linux" and "-D__GLIBC_MINOR__=17" not in relevant:
        raise RuntimeError("Zig seed compiler did not configure the expected glibc 2.17 headers")
    if target.os == "windows" and (
        "-D__MSVCRT_VERSION__=0xE00" not in relevant
        or not any(arg.startswith("-D_WIN32_WINNT=") for arg in relevant)
    ):
        raise RuntimeError("Zig seed compiler did not configure the expected MinGW/UCRT macros")
    return triple, relevant


def as_paths(value: Path | Sequence[Path]) -> list[Path]:
    return [value] if isinstance(value, Path) else list(value)


def seed_replacements(seed_obj: Path | Sequence[Path],
                      independent_obj: Path | Sequence[Path]) -> dict[Path, list[Path]]:
    seeds = as_paths(seed_obj)
    replacements = as_paths(independent_obj)
    if not seeds or not replacements or len(set(seeds)) != len(seeds):
        raise RuntimeError("invalid translation-unit object mapping")
    if len(set(replacements)) != len(replacements):
        raise RuntimeError("independent translation-unit output collision")
    # A separate seed fixture can discover a complete target kit using a
    # known-working link, independent of whether the project itself compiles.
    if len(seeds) == 1:
        return {seeds[0]: replacements}
    if len(seeds) != len(replacements):
        raise RuntimeError("multiple seed objects require a one-to-one mapping")
    return {seed: [replacement] for seed, replacement in zip(seeds, replacements)}


def linker_command(trace: str, target: Target, seed_obj: Path | Sequence[Path],
                   seed_output: Path, stage: Path) -> list[str]:
    seeds = set(as_paths(seed_obj))
    if not seeds:
        raise RuntimeError("no seed objects")
    exact: list[list[str]] = []
    fallback: list[list[str]] = []
    for line in trace.splitlines():
        args = line.split()
        if not args:
            continue
        if target.os == "macos":
            if len(args) < 2 or tool_name(args[0]) != "zig" or tool_name(args[1]) != "ld":
                continue
            argv = args[2:]
            if "-dylib" not in argv:
                continue
        else:
            if tool_name(args[0]) != target.driver:
                continue
            argv = args[1:]
            if target.os == "linux" and "-shared" not in argv:
                continue
            if target.os == "windows" and not any(arg.upper() in {"-DLL", "/DLL"} for arg in argv):
                continue
        observed = set()
        for arg in argv:
            if target.os == "windows" and arg.upper().startswith(("-WHOLEARCHIVE:", "/WHOLEARCHIVE:")):
                observed.add(at_path(arg.split(":", 1)[1], stage))
            else:
                candidate = trace_path(arg, stage)
                if candidate is not None:
                    observed.add(candidate)
        if not seeds.issubset(observed):
            continue
        fallback.append(argv)
        output = None
        if target.os == "windows":
            for arg in argv:
                if arg.upper().startswith(("-OUT:", "/OUT:")):
                    output = arg.split(":", 1)[1]
        elif "-o" in argv:
            output = argv[argv.index("-o") + 1]
        if output is not None and at_path(output, stage) == seed_output:
            exact.append(argv)
    candidates = exact or fallback
    if len(candidates) != 1:
        raise RuntimeError(f"expected unique final {target.driver} seed link (found {len(candidates)})")
    return candidates[0]


class Pack:
    def __init__(self, root: Path, allowed: list[Path]):
        self.root = root
        self.allowed = allowed
        self.inputs: dict[Path, Path] = {}

    def copy(self, value: Path) -> Path:
        value = value.resolve()
        if value in self.inputs:
            return self.inputs[value]
        if not value.is_file() or not any(within(value, parent) for parent in self.allowed):
            raise RuntimeError(f"refusing missing or non-Zig linker input: {value}")
        dest = self.root / "runtime" / value.name
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists() and dest.read_bytes() != value.read_bytes():
            digest = hashlib.sha256(value.read_bytes()).hexdigest()[:12]
            dest = dest.parent / digest / value.name
            dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.exists():
            shutil.copy2(value, dest)
        self.inputs[value] = dest
        return dest


def replay_elf_coff(argv: list[str], target: Target, stage: Path,
                     seed_obj: Path | Sequence[Path], independent_obj: Path | Sequence[Path],
                     output: Path, pack: Pack) -> list[str]:
    """Replay exact link arguments, except replace seed input and relocate immutable files.

    The probe deliberately requires explicit Zig-bundled input paths, not a
    general compiler-driver path-search implementation.
    """
    relocated: list[str] = []
    replacements = seed_replacements(seed_obj, independent_obj)
    replaced: Counter[Path] = Counter()
    i = 0
    while i < len(argv):
        arg = argv[i]
        i += 1
        upper = arg.upper()
        if arg == "-o":
            if i >= len(argv):
                raise RuntimeError("missing -o value")
            relocated.extend(["-o", str(output)])
            i += 1
            continue
        if target.os == "windows":
            if upper.startswith(("-OUT:", "/OUT:")):
                relocated.append("-OUT:" + str(output))
                continue
            if upper.startswith(("-IMPLIB:", "/IMPLIB:")):
                relocated.append("-IMPLIB:" + str(output.with_suffix(".lib")))
                continue
            if upper.startswith(("-PDB:", "/PDB:")):
                relocated.append("-PDB:" + str(output.with_suffix(".pdb")))
                continue
            if upper.startswith(("-PDBALTPATH:", "/PDBALTPATH:")):
                relocated.append("-PDBALTPATH:" + output.with_suffix(".pdb").name)
                continue
            if upper.startswith(("-LIBPATH:", "/LIBPATH:")):
                raise RuntimeError(f"unexpected library search path: {arg}")
            if upper.startswith(("-WHOLEARCHIVE:", "/WHOLEARCHIVE:", "-DEF:", "/DEF:")):
                flag, value = arg.split(":", 1)
                item = at_path(value, stage)
                if item in replacements:
                    relocated.extend(flag + ":" + str(replacement)
                                     for replacement in replacements[item])
                    replaced[item] += 1
                else:
                    relocated.append(flag + ":" + str(pack.copy(item)))
                continue
        if target.os == "linux":
            if arg in {"-soname", "--soname", "-h"}:
                if i >= len(argv):
                    raise RuntimeError("missing ELF SONAME")
                relocated.extend([arg, output.name])
                i += 1
                continue
            if arg.startswith(("--soname=", "-soname=")):
                relocated.append(arg.split("=", 1)[0] + "=" + output.name)
                continue
            if arg in {"-L", "--library-path", "--sysroot", "-rpath", "--rpath", "-rpath-link", "--rpath-link"} or arg.startswith(
                ("-L", "--library-path=", "--sysroot=", "-rpath=", "--rpath=", "-rpath-link=", "--rpath-link=")
            ):
                raise RuntimeError(f"unexpected ELF library/runtime search option: {arg}")
            # A dynamic-loader path belongs to the *target* runtime, not the
            # extracted SDK. Its value is never read from the host.
            if arg in {"-dynamic-linker", "--dynamic-linker"}:
                if i >= len(argv):
                    raise RuntimeError("missing dynamic loader argument")
                relocated.extend([arg, argv[i]])
                i += 1
                continue
            if arg.startswith("-l") and len(arg) > 2:
                raise RuntimeError(f"unexpected implicit library input: {arg}")
        if arg.startswith("@"):
            raise RuntimeError(f"unexpected response-file argument: {arg}")

        item = trace_path(arg, stage)
        if item in replacements:
            relocated.extend(map(str, replacements[item]))
            replaced[item] += 1
        elif item is not None and item.is_file():
            relocated.append(str(pack.copy(item)))
        else:
            # No implicit bare archive or object names: they must be resolved
            # by Zig's observed seed link, not by the host environment.
            if not arg.startswith("-") and re.search(r"\.(?:a|o|obj|lib|so(?:\.[0-9]+)*|tbd|dylib|dll)$", arg, re.I):
                raise RuntimeError(f"unresolved linker input: {arg}")
            if references_path(arg, stage):
                raise RuntimeError(f"unhandled staging path in linker argument: {arg}")
            relocated.append(arg)
    if any(replaced[seed] != 1 for seed in replacements):
        raise RuntimeError(f"expected one replacement for every seed object, got {dict(replaced)}")
    if target.os == "linux":
        # ELF shared libraries may otherwise link with an unresolved function
        # without a failing exit status. This fixture should resolve all calls.
        relocated.extend(["-z", "defs"])
    return relocated


def build_macho_args(argv: list[str], target: Target, stage: Path, zig_lib: Path,
                     seed_obj: Path | Sequence[Path], independent_obj: Path | Sequence[Path],
                     output: Path, pack: Pack) -> list[str]:
    # Zig's verbose "zig ld" is only a rendering of its internal Mach-O
    # linker. Do not feed it verbatim to lld. Retain target runtime archives
    # from the observed command and explicitly supply the bundled libSystem.
    try:
        platform_index = argv.index("-platform_version")
        _, minimum, sdk = argv[platform_index + 1:platform_index + 4]
    except (ValueError, IndexError) as e:
        raise RuntimeError("could not read Darwin deployment/SDK version") from e
    out_pos = argv.index("-o") + 1 if "-o" in argv else -1
    replacements = seed_replacements(seed_obj, independent_obj)
    replaced: Counter[Path] = Counter()
    objects: list[str] = []
    archives: list[str] = []
    for i, arg in enumerate(argv):
        if i == out_pos or arg.startswith("-"):
            continue
        item = trace_path(arg, stage)
        if item is None:
            continue
        if item in replacements:
            objects.extend(map(str, replacements[item]))
            replaced[item] += 1
            continue
        if item.is_file() and item.suffix in {".a", ".o", ".obj"}:
            archives.append(str(pack.copy(item)))
        elif item.is_file() and item.suffix not in {".tbd", ".dylib"}:
            raise RuntimeError(f"unexpected Darwin linker input: {item}")
    if any(replaced[seed] != 1 for seed in replacements):
        raise RuntimeError(f"expected one Darwin replacement for every seed object, got {dict(replaced)}")
    tbd = pack.copy(zig_lib / "libc" / "darwin" / "libSystem.tbd")
    pack.copy(zig_lib / "libc" / "darwin" / "SDKSettings.json")
    arch = "arm64" if target.arch == "aarch64" else "x86_64"
    return [
        "-arch", arch, "-platform_version", "macos", minimum, sdk,
        "-dylib", "-install_name", "@rpath/" + output.name,
        "-adhoc_codesign", "-Z", "-syslibroot", str(pack.root),
        "-o", str(output), *objects, str(tbd), *archives,
    ]


def record_path(path: Path, out: Path) -> str:
    return path.resolve().relative_to(out).as_posix()


def project_include_args(source: Path, include_dirs: Sequence[Path]) -> list[str]:
    # Source snapshots live in an isolated staging/output directory. Restore
    # the original source directory's include lookup before shared -I paths.
    directories = dict.fromkeys([source.parent, *include_dirs])
    return [value for folder in directories for value in ("-I", str(folder))]


def validate_cflags(flags: Sequence[str]) -> None:
    # These are common C frontend flags, not another driver/link command.
    # Keep target, SDK, output mode, LTO, and linker choice under probe control.
    reserved = {
        "-c", "-S", "-E", "-o", "-shared", "-dynamiclib", "-static",
        "-target", "--target", "-resource-dir", "-isysroot", "--sysroot",
        "-fsyntax-only", "-emit-llvm", "-save-temps", "-fno-integrated-as",
        "-I", "-isystem", "-iquote", "-idirafter", "-include", "-imacros",
        "-Xclang", "-Xlinker", "-L", "-l", "-flto",
    }
    prefixes = (
        "--target=", "-target=", "-resource-dir=", "-isysroot", "--sysroot=",
        "-fuse-ld=", "-Wl,", "-L", "-l", "-flto=", "-I", "-isystem",
        "-iquote", "-idirafter", "-include", "-imacros", "@",
    )
    for flag in flags:
        if (not flag.startswith("-") or any(ch.isspace() for ch in flag) or
                flag in reserved or flag.startswith(prefixes)):
            raise RuntimeError(f"unsupported --cflag={flag!r}; use a single C frontend flag and --include for include paths")


def library_basename(value: str, target: Target) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_+.-]+", value) or value in {".", ".."}:
        raise RuntimeError(f"invalid output basename: {value}")
    return value if value.endswith(target.extension) else value + target.extension


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--zig", required=True, help="Path to a Zig 0.15.2 executable")
    parser.add_argument("--clang", required=True, help="Path to independent Clang (20.1.8 preferred)")
    parser.add_argument("--lld", required=True, help="Path to the LLD bin directory, generic lld, or correct flavor")
    parser.add_argument("--target", required=True, help="One of " + ", ".join(TARGETS))
    parser.add_argument("--out", required=True, type=Path, help="Per-target output directory (no spaces)")
    parser.add_argument("--source", required=True, action="append", type=Path,
                        help="Project C translation unit (repeat for multiple units)")
    parser.add_argument("--seed-source", type=Path,
                        help="Optional independent known-good C seed that discovers the Zig target kit")
    parser.add_argument("--include", action="append", default=[], type=Path,
                        help="Project include directory (repeat as needed)")
    parser.add_argument("--cflag", "--c-flag", action="append", default=[],
                        help="Common project C frontend flag; repeat as --cflag=-DFOO=1")
    parser.add_argument("--output-basename", "--name", default="libprobe",
                        help="Output library basename, optionally including its target suffix")
    parser.add_argument("--marker", default=None,
                        help="Optional experiment marker recorded in summary.json")
    args = parser.parse_args()
    target_name = TARGET_ALIASES.get(args.target, args.target)
    if target_name not in TARGETS:
        parser.error(f"unsupported target: {args.target}")
    target = TARGETS[target_name]
    out = args.out.resolve()
    sources = [source.resolve() for source in args.source]
    includes = [directory.resolve() for directory in args.include]
    separate_seed = args.seed_source is not None
    seed_inputs = [args.seed_source.resolve()] if separate_seed else sources
    zig = executable(args.zig)
    clang = executable(args.clang)
    lld = lld_command(args.lld, target)
    safe_trace_path(out)
    safe_trace_path(zig)
    for source in dict.fromkeys([*sources, *seed_inputs]):
        if not source.is_file():
            raise RuntimeError(f"source does not exist: {source}")
        safe_trace_path(source)
    for directory in includes:
        if not directory.is_dir():
            raise RuntimeError(f"include directory does not exist: {directory}")
        safe_trace_path(directory)
    if len(set(sources)) != len(sources):
        raise RuntimeError("duplicate translation unit")
    validate_cflags(args.cflag)
    out.mkdir(parents=True, exist_ok=True)
    if (out / "pack").exists() or (out / "summary.json").exists():
        raise RuntimeError(f"use a fresh output directory: {out}")

    library_name = library_basename(args.output_basename, target)
    suffix = ".obj" if target.os == "windows" else ".o"
    output = out / library_name
    independent_objs = [
        out / (("independent" if len(sources) == 1 else f"independent-{index:03d}") + suffix)
        for index, _ in enumerate(sources)
    ]
    log_names = ["zig-includes.log"]
    with tempfile.TemporaryDirectory(prefix="stage-", dir=out) as temp:
        stage = Path(temp).resolve()
        safe_trace_path(stage)
        env = environment(stage)
        version = run([str(zig), "version"], stage, env).stdout.strip()
        if version != ZIG_VERSION:
            raise RuntimeError(f"this probe pins Zig {ZIG_VERSION}, found {version}")
        clang_version = run([str(clang), "--version"], stage, env).stdout.strip()
        resource_output = run([str(clang), "-print-resource-dir"], stage, env).stdout.strip()
        clang_resource = Path(resource_output).resolve()
        if not (clang_resource / "include").is_dir():
            raise RuntimeError(f"invalid Clang resource directory: {clang_resource}")
        zig_lib, headers = discover_headers(zig, target, stage, env, out)

        seed_sources = []
        seed_objs = []
        seed_output = stage / library_name
        common = ["-target", target.zig, "-mcpu=baseline", "-O2", "-fno-lto",
                  "-fno-sanitize=all", "-fno-stack-protector", "-s"]
        pic = [] if target.os == "windows" else ["-fPIC"]
        seed_policies = []
        seed_compile_commands = []
        for index, original in enumerate(seed_inputs):
            stem = "seed" if len(seed_inputs) == 1 else f"seed-{index:03d}"
            seed_source = stage / (stem + ".c")
            seed_obj = stage / (stem + suffix)
            shutil.copy2(original, seed_source)
            seed_sources.append(seed_source)
            seed_objs.append(seed_obj)
            # The optional separate seed is deliberately compiled with the
            # original probe policy, not the project's build flags; it is
            # used only to discover the SDK/link inputs.
            seed_extra = [] if separate_seed else args.cflag
            seed_includes = project_include_args(original, [] if separate_seed else includes)
            name = "zig-seed-compile.log" if len(seed_inputs) == 1 else f"zig-seed-compile-{index:03d}.log"
            log_names.append(name)
            command = [str(zig), "cc", *common, *pic, "-std=c23", *seed_extra,
                       *seed_includes, "-c", str(seed_source), "-lc", "-o", str(seed_obj)]
            seed_compile = run(command, stage, env, out / name)
            seed_compile_commands.append(command)
            if not seed_obj.is_file():
                raise RuntimeError(f"Zig did not produce {seed_obj}")
            seed_compile_argv = source_command(seed_compile.stderr, seed_source, stage)
            seed_policies.append(compile_policy(seed_compile_argv, target))
        triple, policy = seed_policies[0]
        if any(item != (triple, policy) for item in seed_policies):
            raise RuntimeError("Zig produced inconsistent target policy across seed translation units")
        log_names.append("zig-seed-link.log")
        seed_link = run([str(zig), "cc", *common, "-shared", *map(str, seed_objs), "-lc",
                         "-o", str(seed_output)], stage, env, out / "zig-seed-link.log")
        if not seed_output.is_file():
            raise RuntimeError(f"Zig did not produce {seed_output}")
        shutil.copy2(seed_output, out / ("zig-reference-" + library_name))

        seed_ld_argv = linker_command(seed_link.stderr, target, seed_objs, seed_output, stage)
        pack = Pack(out / "pack", [zig_lib, stage / "global-cache", stage / "local-cache"])
        if target.os == "macos":
            ld_args = build_macho_args(seed_ld_argv, target, stage, zig_lib,
                                       seed_objs, independent_objs, output, pack)
        else:
            ld_args = replay_elf_coff(seed_ld_argv, target, stage, seed_objs,
                                      independent_objs, output, pack)
        if any(references_path(arg, stage) for arg in ld_args):
            raise RuntimeError("relocated linker still references staging cache")
        # The independent phase must not be able to use the seed objects or
        # Zig cache. Delete the staging directory after all inputs are packed.
        independent_sources = []
        for index, original in enumerate(sources):
            if len(sources) == 1:
                snapshot = out / "independent.c"
            else:
                snapshot = out / "independent-sources" / f"{index:03d}" / original.name
                snapshot.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(original, snapshot)
            independent_sources.append(snapshot)
        shutil.rmtree(stage)
        independent_env = {key: value for key, value in env.items()
                           if not key.startswith("ZIG_")}
        include_args = [value for folder in headers for value in ("-isystem", str(folder))]
        # Own Clang resource headers are version-matched to the independent
        # Clang; Zig's bundled lib/include is deliberately not added here.
        independent_compile_commands = []
        for index, (original, independent_source, independent_obj) in enumerate(
            zip(sources, independent_sources, independent_objs)
        ):
            cc = [str(clang), "--no-default-config", "-target", triple,
                  "-resource-dir", str(clang_resource), "-nostdinc",
                  "-isystem", str(clang_resource / "include"), *include_args,
                  *policy, "-std=c23", "-O2", "-fno-lto", "-fno-sanitize=all", "-fno-stack-protector",
                  *pic, *args.cflag, *project_include_args(original, includes),
                  "-c", str(independent_source), "-o", str(independent_obj)]
            name = "independent-clang.log" if len(sources) == 1 else f"independent-clang-{index:03d}.log"
            log_names.append(name)
            run(cc, out, independent_env, out / name)
            independent_compile_commands.append(cc)
            if not independent_obj.is_file():
                raise RuntimeError(f"independent Clang did not produce {independent_obj}")
        # LLD receives argv directly, with every seed file rewritten to the pack.
        log_names.append("independent-link.log")
        run([*lld, *ld_args], out, independent_env, out / "independent-link.log")
        if not output.is_file():
            raise RuntimeError(f"independent LLD did not produce {output}")
        files = [
            {
                "path": record_path(dest, out),
                "bytes": dest.stat().st_size,
                "sha256": hashlib.sha256(dest.read_bytes()).hexdigest(),
                "original": str(original),
            }
            for original, dest in sorted(pack.inputs.items(), key=lambda item: str(item[1]))
        ]
        summary = {
            "status": "linked",
            "marker": args.marker,
            "target": target_name,
            "zig_target": target.zig,
            "clang_target": triple,
            "zig_version": version,
            "clang_version": clang_version,
            "clang_resource_dir": str(clang_resource),
            "artifact": record_path(output, out),
            "artifact_bytes": output.stat().st_size,
            "reference_artifact": "zig-reference-" + library_name,
            "object": record_path(independent_objs[0], out) if len(sources) == 1 else None,
            "objects": [record_path(path, out) for path in independent_objs],
            "sources": [
                {
                    "original": str(original),
                    "snapshot": record_path(snapshot, out),
                    "sha256": hashlib.sha256(snapshot.read_bytes()).hexdigest(),
                    "object": record_path(obj, out),
                }
                for original, snapshot, obj in zip(sources, independent_sources, independent_objs)
            ],
            "seed_sources": [str(path) for path in seed_inputs],
            "separate_seed": separate_seed,
            "project_include_directories": [str(path) for path in includes],
            "project_cflags": args.cflag,
            "include_directories": [record_path(path, out) for path in headers],
            "compile_policy": policy,
            "seed_compile_commands": seed_compile_commands,
            "independent_compile_args": independent_compile_commands[0] if len(sources) == 1 else None,
            "independent_compile_commands": independent_compile_commands,
            "seed_cache_deleted_before_independent_build": True,
            "seed_link_args": seed_ld_argv,
            "independent_link_args": ld_args,
            "packed_runtime_files": files,
            "pack_bytes": sum(path.stat().st_size for path in (out / "pack").rglob("*") if path.is_file()),
            "logs": log_names,
            "limitations": ["external CLI feasibility probe; no JNI/in-process implementation",
                            "target-machine loading and symbol/version checks are separate",
                            "link-time glibc stubs must never be installed as runtime libc"],
        }
        (out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        print(json.dumps({"status": "linked", "artifact": str(output),
                          "summary": str(out / "summary.json")}, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (RuntimeError, OSError, ValueError, IndexError) as error:
        print(f"error: {error}", file=sys.stderr)
        raise SystemExit(1)
