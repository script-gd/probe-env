# Independent Clang + Zig target resources probe

This is a deliberately small cross-toolchain experiment for GDCC. It does not
implement JNI or embed the compilers yet. Instead it tests the prerequisite:
can stock LLVM/Clang/LLD generate a loadable shared library using target libc
headers and link-time resources that Zig 0.15.2 prepares?

## Experiment

1. Use installed Zig 0.15.2 to discover the target include directory order
   (`zig libc -target ... -includes`) and seed the target runtime cache.
2. Build a reference object/library with Zig (ABI baseline and CRT/DSO inputs).
3. Export the required include roots and link inputs to an isolated pack.
4. Compile the **same independent C source** with upstream Clang 20, using its
   own resource headers, explicit target and only the discovered target libc
   includes. Do not use Zig's Clang command or host SDK during this phase.
5. Use upstream LLD to link the independent object into a dynamic library.
   For Linux and Windows, replay the appropriate Zig link plan with the seed
   object replaced and extracted link inputs relocated. On macOS, construct
   a Mach-O LLD link plan with the Zig libSystem.tbd.
6. Inspect the binary on Linux for the requested target CPU + object format,
   export, and dynamic dependencies; load and execute it on a native runner.

The C fixture exercises malloc/free, snprintf + strtol, errno, a libm call,
TLS, atomic operations, and real platform memory APIs (mmap or VirtualAlloc).
Its exported entry point `zig_clang_probe(int)` returns the square of the
input on success; negative values indicate a runtime check failure.

## CI matrix

All six binaries are cross-built on Linux x86-64 with **separately installed
Clang/LLD 20**; Zig is pinned at 0.15.2. The second matrix loads each resulting
library in a native Python process on the corresponding OS/CPU, and checks
multiple calls. The build matrix and native-load matrix are fail-fast disabled
so a failure on one target does not hide the others.

| Target | Zig query | Native load runner |
|---|---|---|
| Linux x64 | x86_64-linux-gnu.2.17 | ubuntu-24.04 |
| Linux ARM64 | aarch64-linux-gnu.2.17 | ubuntu-24.04-arm |
| Windows x64 | x86_64-windows-gnu | windows-2025 |
| Windows ARM64 | aarch64-windows-gnu | windows-11-arm |
| macOS x64 | x86_64-macos.11.0 | macos-15-intel |
| macOS ARM64 | aarch64-macos.11.0 | macos-15 |

See [the workflow](../.github/workflows/clang-zig-cross.yml). Build artifacts
include each final test library and separate evidence logs/JSON. The workflow
deliberately does **not** upload Zig's headers, CRT, or link-time stub libraries
as distributable assets.

## Local reproduction

On a Linux x64 host with Zig 0.15.2 and standalone LLVM 20 tools:

```sh
python3 probe-zig-clang/extract_and_link.py \
  --zig /path/to/zig \
  --clang /usr/lib/llvm-20/bin/clang \
  --lld /usr/lib/llvm-20/bin \
  --target x86_64-linux-gnu.2.17 \
  --source probe-zig-clang/probe.c \
  --out build/clang-zig-cross

python3 probe-zig-clang/verify.py \
  --library build/clang-zig-cross/libprobe.so \
  --target x86_64-linux-gnu.2.17 \
  --llvm-readobj /usr/lib/llvm-20/bin/llvm-readobj --load
```

The script removes the temporary Zig seed/cache directory before the independent build, and saves the exact compiler/linker argv, output size and runtime resource hashes in summary.json.

Use a new output directory per target. The Zig 0.15.2 verbose argument dump is
not shell-escaped; use ASCII paths without spaces for the seed/extraction
process. The script uses argument arrays, not a shell, to invoke compilers.

## Fast checks

Run the synthetic trace relocation and target parser tests without either toolchain:

```sh
python3 -m unittest discover -s probe-zig-clang -p 'test_*.py' -v
```

These checks do not replace the CI build/load matrix.

## Scope and caveats

- This checks toolchain compatibility and a small pure-C runtime fixture, not
  full GDCC, JNI, optimization/LTO parity, hardened-runtime signing, or ABI
  compatibility with every older OS release. The CI native runners are modern.
- The Zig seed build may use Zig's own compiler or linker; the library in the
  final artifact must come from independent Clang + LLD.
- Zig's glibc stubs are linked only; they are **never runtime libraries**.
  Native loading must use the OS's actual libc. The workflow does not set a
  runtime library search path pointing at the extracted pack.
- Windows uses Zig's GNU/UCRT ABI and preserves the seed's matching CRT/import
  libraries. This does not claim compatibility with every MSVC C++ library.
- macOS uses Zig's vendored C headers and TAPI stubs, not a copied proprietary
  Xcode SDK. This does not provide arbitrary Apple frameworks.
- Non-LTO artifacts only for this experiment. Zig and LLVM tool versions are
  recorded so bitcode-version mismatches are not hidden.

Relevant source anchors:

- [Zig LibCDirs](https://github.com/ziglang/zig/blob/0.15.2/lib/std/zig/LibCDirs.zig)
- [Zig libc command](https://github.com/ziglang/zig/blob/0.15.2/lib/compiler/libc.zig)
- [Zig Clang arguments](https://github.com/ziglang/zig/blob/0.15.2/src/Compilation.zig#L6922-L6998)
- [Zig LLD driver arguments](https://github.com/ziglang/zig/blob/0.15.2/src/link/Lld.zig)
- [Zig glibc stubs](https://github.com/ziglang/zig/blob/0.15.2/src/libs/glibc.zig)

## Actual GDCC-generated GDExtension experiment

The additional [GDCC workflow](../.github/workflows/clang-zig-gdcc.yml) tests the
real generated fixture already checked into this repository, not a handwritten
GDExtension. Its provenance is documented in [vendor/README.md](../vendor/README.md).
The original fixture and Godot test script are left unchanged.

The small C probe is used only by Zig to generate the target resources.
Independent Clang then compiles the five real translation units (entry,
Godot binding, minicoro, coroutine runtime and HRX), and LLD replaces the one
seed object in the link plan with the five independent objects. The artifact
must export `gdextension_entry`; it is **not** invoked with ctypes.

The native Godot job downloads the SHA-256-verified official Godot 4.5.2
release for the actual runner architecture, stages the existing Godot
project with an explicit six-platform GDExtension mapping, and runs
`godot/run.gd`. Success requires a zero exit code and all four markers:

- `GDCC_CASE_PASS::value=42`
- `GDCC_CASE_PASS::value=ARM64`
- `GDCC_CASE_PASS::value=true`
- `GDCC_PROJECT_PASS`

This is a real integration test of one checked-in GDCC-generated project,
using non-LTO C23 code at O2. It does not yet prove complete GDCC coverage,
JNI integration or hot-reload parity.

## Six-host × six-target real GDCC matrix

The [all-host workflow](../.github/workflows/clang-zig-all-hosts.yml) builds
all six target libraries on each of six native runner architectures. It
installs separate Clang/LLD 20.1.8 and Zig 0.15.2 per build host and verifies
that executable architecture and toolchain versions match the host. Each
producer recreates the Zig resource pack locally and uses independent
Clang/LLD, deleting the Zig seed cache before the actual GDCC compilation.
The six target-side jobs each use one SHA-256-verified Godot 4.5.2 download
and run all six producer libraries in separate projects.

The Windows ARM64 **target** uses the previously validated isolated
minicoro COFF-directive compatibility fix and the missing clear-cache
compiler runtime builtin on all producer hosts. Other targets compile
the original fixture. This control does not claim full ARM64 coroutine
or hot-reload correctness.

Artifacts are named matrix-binary-HOST-TARGET, and separate JSON and log
evidence is preserved per pair. SDK/header/stub packs are not uploaded.
Thirty off-diagonal cross builds plus six native builds are required for
full success. All thirty-six final libraries must also pass the original
Godot string-format regression.
