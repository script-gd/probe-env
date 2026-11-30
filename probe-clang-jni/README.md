# GDCC: Clang + LLD through JNI (LLVM 20.1.8)

This is a feasibility experiment, not a production compiler library. It
uses exactly the real fixture and Zig target resources of
[the previous cross-toolchain experiment](../probe-zig-clang/README.md).
The JNI bridge itself contains no invocation of an external compiler or linker.

## Native code path

- Java `Probe.invoke(int, byte[][])` transfers UTF-8 argv bytes and gets
  `Result(int code, boolean canRunAgain, byte[] diagnostics)`. This avoids
  JNI modified UTF-8 for paths/diagnostics.
- The JNI thread copies the arrays, serializes all calls with a single mutex,
  waits for a native worker thread, then constructs the Java result.
  The worker does not touch JNI handles.
- Clang: `clang::driver::Driver::BuildCompilation` constructs a job plan.
  Require one `-cc1` job and use `CompilerInvocation::CreateFromArgs`,
  a fresh `CompilerInstance`, and `EmitObjAction`.
  Set both `DisableFree` options to false. Do not call
  `Driver::ExecuteCompilation`, `cc1_main`, or `InitLLVM`.
- LLD: `lld::lldMain` dispatches ELF, COFF, MinGW, and Mach-O.
  A nonzero return with `canRunAgain=true` is an ordinary failure;
  `canRunAgain=false` poisons the native engine.
- X86 and AArch64 target backends are initialized once. All compilation and
  linking are serialized, with no LTO or dynamically loaded plugins.

The probe links shared `clang-cpp`, shared LLVM and the LLD driver
archives supplied by the Ubuntu LLVM 20.1.8 packages. It deliberately does
not optimize distribution size or build a production statically linked JNI
library; the C++ ABI is version-pinned.

## Validation

`.github/workflows/clang-lld-jni.yml` installs native JDK 25 and LLVM
20.1.8 on Linux x64 and ARM64. It installs Zig 0.15.2 only to construct
the target packs and CLI reference builds, records their hashes, then
deletes **all reference objects and libraries**. The Java harness creates
all of the real fixture's objects and linked libraries anew using JNI.

- Six cross targets (same triples as the prior 6×6 experiment).
- One JVM for normal tests: bad C syntax and missing ELF object, followed
  by successful compilations/links, followed by normal errors again.
- Signal disposition snapshots before and after the normal plan.
- Separate disposable JVMs for explicit LLVM fatal, Process::Exit and
  a real Mach-O LLD fatal control; both require a returned error, a still-live Java process, and
  rejection of further compiler/linker calls.
- Verify format, architecture and GDExtension export for six produced
  libraries; execute the host-target one with native Godot 4.5.2.
  The target-side matrix additionally runs both producer libraries in each
  of six native target environments (12 executions).
- As before, Windows ARM64 uses an isolated fixture copy for the
  minicoro COFF directive and missing runtime builtin control;
  no claim of full coroutine support.

The raw JNI adapter is intended only for the generated, trusted test
plans, not arbitrary Clang/LLD options. It is not a sandbox. The test
uses `--enable-native-access=ALL-UNNAMED -Xint -Xcheck:jni` in disposable JVMs and deliberately uses stock
CRC only to study error boundaries. Stock CRC's signal handling is
**not** approved for production JVM embedding. See
[ERROR-HANDLING.md](ERROR-HANDLING.md) for the design and proposed
LLVM fork modifications.

## Reproduce on a supported Linux host

Use the same packages and paths as the workflow.

```sh
cmake -S probe-clang-jni -B build-jni -G Ninja \
  -DCMAKE_BUILD_TYPE=Release \
  -DLLVM_DIR=/usr/lib/llvm-20/lib/cmake/llvm \
  -DClang_DIR=/usr/lib/llvm-20/lib/cmake/clang \
  -DLLD_DIR=/usr/lib/llvm-20/lib/cmake/lld
cmake --build build-jni
python probe-zig-clang/setup_matrix_tools.py \
  --host linux-x64 --llvm-bin /usr/lib/llvm-20/bin \
  --work matrix-tools --out matrix-tools.json
python probe-clang-jni/run_jni_probe.py \
  --native-lib build-jni/lib/libgdcc_jni_probe.so \
  --tools matrix-tools.json --out jni-results
```

For an AArch64 Linux host change `--host linux-arm64`. The run requires
a fresh output directory; results are recorded in
`jni-results/jni-probe-summary.json` and the per-case log directories.

## Results

See [RESULTS.md](RESULTS.md) for the observed CI results and limitations.

## Patched LLVM and native Windows experiments

See [llvm-patches/README.md](llvm-patches/README.md) for the source patch,
Linux JIT/signal validation, Windows native JNI results, and the actual
Windows ARM64 HotSpot synthetic-SEH collision that motivated the final
explicit-only patch revision.
