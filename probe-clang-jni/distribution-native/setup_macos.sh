#!/usr/bin/env bash
# Configure a genuine native macOS -Os + ThinLTO source build. Conda supplies
# only the pinned 20.1.8 compiler, linker and other bootstrap executables.
# The common build driver uses the selected Apple SDK/system libc++, NOT the
# Conda development archives or dylibs. Verify the toolchain before spending
# an hour compiling the new compiler.
set -euo pipefail
host="${1:?usage: setup_macos.sh macos-x64|macos-arm64 [build options]}"
shift
case "$host" in
  macos-x64) expected=x86_64 ;;
  macos-arm64) expected=arm64 ;;
  *) printf 'Unexpected host: %s\n' "$host" >&2; exit 2 ;;
esac
test "$(uname -s)" = Darwin
test "$(uname -m)" = "$expected"
: "${CONDA_PREFIX:?Run from the pinned Conda environment (micromamba-shell)}"
export PATH="$CONDA_PREFIX/bin:$PATH"
llvm_bin="$CONDA_PREFIX/bin"
export SDKROOT="$(xcrun --sdk macosx --show-sdk-path)"
export MACOSX_DEPLOYMENT_TARGET=11.0
test -d "$SDKROOT"
xcode_cxx="$(xcrun --sdk macosx --find clang++)"
xcode_toolchain="$(dirname "$(dirname "$xcode_cxx")")"
apple_headers="$xcode_toolchain/include/c++/v1"
if [[ ! -f "$apple_headers/__config" ]]; then
    apple_headers="$SDKROOT/usr/include/c++/v1"
fi
system_libcxx="$SDKROOT/usr/lib/libc++.tbd"
test -f "$apple_headers/__config"
test -f "$system_libcxx"
for tool in clang clang++ ld64.lld llvm-ar llvm-ranlib llvm-nm llvm-strip; do
    test -x "$llvm_bin/$tool"
done
# Use no-default-config to avoid inadvertently pulling any Conda toolchain
# default include, library, deployment or rpath configuration into the result.
"$llvm_bin/clang" --no-default-config --version | tee bootstrap-clang.log
grep -qE 'clang version 20\.1\.8([[:space:]]|$)' bootstrap-clang.log
"$llvm_bin/ld64.lld" --version | tee bootstrap-ld64.log
grep -q '20\.1\.8' bootstrap-ld64.log
{
    uname -a
    sw_vers
    xcode-select -p
    echo "SDKROOT=$SDKROOT"
    echo "Apple libc++ headers=$apple_headers"
    echo "Apple SDK libc++ stub=$system_libcxx"
    echo "MACOSX_DEPLOYMENT_TARGET=$MACOSX_DEPLOYMENT_TARGET"
    file "$llvm_bin/clang" "$llvm_bin/ld64.lld" "$JAVA_HOME/bin/java"
    java -version
    javac -version
    python -c 'import sys,platform; print(sys.executable, sys.version, platform.machine())'
    cmake --version
    ninja --version
    df -h .
} 2>&1 | tee bootstrap-macos-environment.log

# Check an actual C++ ThinLTO link under the required deployment target with
# Apple system headers and a *specific* SDK libc++ stub. Merely "-lc++" could
# silently bind the Conda libc++ dylib due to driver search-path defaults.
mkdir -p macos-bootstrap
cat >macos-bootstrap/check.cpp <<'CPP'
#include <vector>
extern "C" int gdcc_bootstrap_check(int n) {
    std::vector<int> values(n, 1);
    return values[0];
}
CPP
"$llvm_bin/clang++" --no-default-config -arch "$expected" -isysroot "$SDKROOT" \
    -mmacosx-version-min="$MACOSX_DEPLOYMENT_TARGET" \
    -nostdinc++ -isystem "$apple_headers" -fPIC -Os -DNDEBUG -flto=thin \
    -c macos-bootstrap/check.cpp -o macos-bootstrap/check.o
"$llvm_bin/clang++" --no-default-config -arch "$expected" -isysroot "$SDKROOT" \
    -mmacosx-version-min="$MACOSX_DEPLOYMENT_TARGET" \
    "-fuse-ld=$llvm_bin/ld64.lld" -dynamiclib -flto=thin -Os -nostdlib++ \
    macos-bootstrap/check.o "$system_libcxx" \
    -Wl,-dead_strip -o macos-bootstrap/libcheck.dylib
{
    file macos-bootstrap/check.o macos-bootstrap/libcheck.dylib
    otool -L macos-bootstrap/libcheck.dylib
    otool -l macos-bootstrap/libcheck.dylib
    lipo -archs macos-bootstrap/libcheck.dylib
} 2>&1 | tee bootstrap-thinlto.log
# The preflight has one dylib ID, then imported libraries. Verify all imports
# come from OS paths, and no SDK bootstrapping binary or dylib leaks into the JNI.
python - macos-bootstrap/libcheck.dylib "$expected" <<'PY'
import subprocess
import sys
from pathlib import Path
path = Path(sys.argv[1])
arch = subprocess.check_output(["lipo", "-archs", str(path)], text=True).strip()
if arch != sys.argv[2]:
    raise RuntimeError(f"Wrong architecture: {arch}")
imports = subprocess.check_output(["otool", "-L", str(path)], text=True).splitlines()[2:]
deps = [line.strip().split(" (compatibility version", 1)[0] for line in imports]
if not any(dep.startswith("/usr/lib/libc++") for dep in deps):
    raise RuntimeError(f"System libc++ dependency not found: {deps}")
if any(not dep.startswith(("/usr/lib/", "/System/Library/Frameworks/")) for dep in deps):
    raise RuntimeError(f"Unexpected non-system preflight dependency: {deps}")
print("Preflight: system-only imports", deps)
PY

jobs="${GDCC_BUILD_JOBS:-$(python - <<'PY'
import os
import subprocess
mem = int(subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True))
print(max(1, min(4, os.cpu_count() or 1, mem // (3 * 1024**3))))
PY
)}"
echo "Build $host with $jobs compile jobs"
python -u probe-clang-jni/build_distribution_native.py \
    --host "$host" --llvm-bin "$llvm_bin" --work dist-build \
    --jobs "$jobs" --stage "dist-native/$host" "$@"
library="dist-native/$host/libgdcc_jni_probe.dylib"
test -s "$library"
test "$(lipo -archs "$library")" = "$expected"
codesign --verify --strict --verbose=2 "$library"
{
    file "$library"
    otool -L "$library"
    otool -hv "$library"
    shasum -a 256 "$library"
    ls -l "$library"
    "$llvm_bin/llvm-nm" --defined-only --extern-only "$library"
} 2>&1 | tee distribution-macos-native.log
python - "$library" <<'PY'
import subprocess
import sys
output = subprocess.check_output(["otool", "-L", sys.argv[1]], text=True).splitlines()
deps = [line.strip().split(" (compatibility version", 1)[0] for line in output[2:]]
if any(not dep.startswith(("/usr/lib/", "/System/Library/Frameworks/")) for dep in deps):
    raise RuntimeError(f"JNI imports non-system libraries: {deps}")
print("Validated portable native imports:", deps)
PY
