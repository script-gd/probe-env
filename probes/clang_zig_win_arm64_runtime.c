/*
 * Compatibility control for an omitted Zig 0.15.2 compiler_rt builtin.
 *
 * Clang lowers GDCC HRX's __builtin___clear_cache to __clear_cache on
 * Windows ARM64. Zig 0.15.2 has no corresponding export for Windows ARM.
 * Supply the Windows implementation as an independent target object, rather
 * than changing gdcc_hrx.c or allowing an unresolved linker symbol.
 *
 * The operating-system contract also used by upstream compiler-rt is
 * FlushInstructionCache for the current process.
 * Reference: llvmorg-20.1.8/compiler-rt/lib/builtins/clear_cache.c.
 */
#if !defined(_WIN32) || !defined(__aarch64__)
#  error "this compatibility object is only for Windows AArch64"
#endif

#include <stdint.h>
#include <stdlib.h>
#include <windows.h>

void __clear_cache(void *start, void *end) {
    uintptr_t first = (uintptr_t)start;
    uintptr_t last = (uintptr_t)end;
    if (last < first)
        abort();
    if (!FlushInstructionCache(GetCurrentProcess(), start, (SIZE_T)(last - first)))
        abort();
}
