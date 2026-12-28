"""Download the verified native editor and compile the probe without debug symbols."""
import hashlib
import json
import os
from pathlib import Path
import platform
import subprocess as sp
import sys
import zipfile

ROOT = Path(__file__).resolve().parent
RUNTIME = ROOT / "runtime"
RESULTS = ROOT / "results"
URL = "https://github.com/godotengine/godot-builds/releases/download/4.8-stable/"
# SHA-256 digests of the release archives, not the individual executables.
ASSETS = {
    "linux-x64": ("linux.x86_64", "df6cc1aa1dab73ae61bfe9607a4cbcd8e9d8312f1c2792bc7234c2c3bb3b8893"),
    "linux-arm64": ("linux.arm64", "0d9b5588338eec74d190e0b48f2c5667a67dbfc6571be2ef1372a1363fdda8eb"),
    "windows-x64": ("win64.exe", "a7e86c1dcbf8a1846f5f26c3d35a2bdd222459b5fc74c52f13f4422941e38001"),
    "windows-arm64": ("windows_arm64.exe", "3fa3b3305fc8b419947a8e08a9cba71dd373ad1787434cc4999577090b633af5"),
    "macos-x64": ("macos.x86_64", "257f25b6b488a922db01ada7bb417284d77b8655cde27bb7f52a2835db39fdde"),
    "macos-arm64": ("macos.arm64", "dfeed8673bc0795672fd895cec7ec0b0a7fe11185b1bff75cfe9883af6f1868a"),
}


def call(*args):
    print("+", *args, flush=True)
    sp.run(args, cwd=ROOT, check=True, timeout=300)


def capture(*args):
    return sp.check_output(args, text=True, errors="replace", timeout=60).strip()


def sha256(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def install_editor(target):
    suffix, digest = ASSETS[target]
    name = "Godot_v4.8-stable_" + suffix
    archive = RUNTIME / (name + ".zip")
    if not archive.is_file() or sha256(archive) != digest:
        call("curl", "-fsSL", "--retry", "3", "--max-time", "240", "-o", archive, URL + archive.name)
    if sha256(archive) != digest:
        raise SystemExit("Godot release SHA-256 mismatch")
    if target.startswith("macos-"):
        call("ditto", "-x", "-k", archive, RUNTIME)
        exe = RUNTIME / "Godot.app/Contents/MacOS/Godot"
    else:
        with zipfile.ZipFile(archive) as z:
            z.extractall(RUNTIME)
        exe = RUNTIME / name
    if os.name != "nt":
        exe.chmod(0o755)
    return exe


def compile_probe(system, arch):
    if system == "windows":
        vswhere = Path(os.environ["ProgramFiles(x86)"]) / "Microsoft Visual Studio/Installer/vswhere.exe"
        vs = capture(vswhere, "-latest", "-products", "*", "-prerelease", "-property", "installationPath")
        if not vs:
            raise SystemExit("Missing Visual Studio installation")
        dev = Path(vs) / "Common7/Tools/VsDevCmd.bat"
        cmd = RUNTIME / "compile.cmd"
        cmd.write_text(
            f'@echo off\ncall "{dev}" -arch={arch} -host_arch={arch} -no_logo\n'
            'if errorlevel 1 exit /b 1\n'
            'cl /O2 /std:c++17 /UNDEBUG /DNOMINMAX /D_CRT_SECURE_NO_WARNINGS /EHsc /utf-8 /LD '
            'probe.cpp /Fe:ext/probe.dll /link /INCREMENTAL:NO\n',
            encoding="ascii",
        )
        call("cmd.exe", "/d", "/c", cmd)
    else:
        mac = system == "macos"
        cc = "clang++" if mac else "g++"
        call(cc, "--version")
        link = ["-dynamiclib", "-o", "ext/libprobe.dylib"] if mac else ["-shared", "-o", "ext/libprobe.so", "-ldl"]
        call(cc, "-O3", "-std=c++17", "-UNDEBUG", "-fvisibility=hidden", "-fPIC", "probe.cpp", *link)
        if mac:
            call("codesign", "--force", "--sign", "-", "ext/libprobe.dylib")


def main():
    system = {"Windows": "windows", "Darwin": "macos", "Linux": "linux"}[platform.system()]
    arch = os.getenv("RUNNER_ARCH", platform.machine()).lower()
    arch = {"amd64": "x64", "x86_64": "x64", "aarch64": "arm64"}.get(arch, arch)
    target = f"{system}-{arch}"
    if target not in ASSETS or (len(sys.argv) > 1 and sys.argv[1] != target):
        raise SystemExit(f"Unsupported host or target mismatch: {target}")
    for directory in (RUNTIME, RESULTS):
        directory.mkdir(exist_ok=True)
        (directory / ".gdignore").touch()
    exe = install_editor(target)
    if system == "windows":
        cpu = capture("powershell", "-NoProfile", "-Command", "(Get-CimInstance Win32_Processor).Name")
    elif system == "macos":
        cpu = capture("sysctl", "-n", "machdep.cpu.brand_string")
    else:
        cpu = capture("lscpu")
    metadata = dict(target=target, platform=platform.platform(), cpu=cpu, image=os.getenv("ImageVersion"),
                    editor=exe.name, archive_sha256=ASSETS[target][1], exe_sha256=sha256(exe),
                    commit=os.getenv("GITHUB_SHA"))
    print(json.dumps(metadata))
    (RESULTS / "machine.json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")
    header = ROOT / "gdextension_interface.h"
    header.unlink(missing_ok=True)
    call(exe, "--headless", "--dump-gdextension-interface")
    if not header.is_file():
        raise SystemExit("Missing GDExtension header")
    compile_probe(system, arch)
    (RUNTIME / "engine.txt").write_text(str(exe), encoding="utf-8")
    print("Native editor:", exe)


if __name__ == "__main__":
    main()
