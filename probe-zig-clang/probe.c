/*
 * Minimal dynamic-library fixture for the Zig target-pack / stock LLVM probe.
 * Both the Zig reference build and the independent Clang build compile THIS file.
 * Calls deliberately require libc, libm, platform APIs, and TLS/atomic support.
 */
#if defined(__linux__)
#  define _DEFAULT_SOURCE 1
#elif defined(__APPLE__)
#  define _DARWIN_C_SOURCE 1
#endif
#include <errno.h>
#include <math.h>
#include <stdatomic.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifdef _WIN32
#  include <windows.h>
#  define PROBE_EXPORT __declspec(dllexport)
#else
#  include <sys/mman.h>
#  include <unistd.h>
#  define PROBE_EXPORT __attribute__((visibility("default")))
#endif

/* Volatile function pointer prevents clang from folding away the libm call. */
static double (*volatile call_sin)(double) = sin;
static _Thread_local volatile int thread_value;
static atomic_uint call_count;

static int platform_memory_roundtrip(int input) {
#ifdef _WIN32
    SYSTEM_INFO info;
    GetSystemInfo(&info);
    size_t page_size = info.dwPageSize;
    int *p = (int *)VirtualAlloc(NULL, page_size, MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE);
    if (!p) return 0;
    *p = input;
    int ok = *p == input;
    return VirtualFree(p, 0, MEM_RELEASE) && ok;
#else
    long page_size = sysconf(_SC_PAGESIZE);
    if (page_size <= 0) return 0;
    int *p = (int *)mmap(NULL, (size_t)page_size, PROT_READ | PROT_WRITE,
                         MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (p == MAP_FAILED) return 0;
    *p = input;
    int ok = *p == input;
    return munmap(p, (size_t)page_size) == 0 && ok;
#endif
}

PROBE_EXPORT int zig_clang_probe(int input) {
    /* Keep arithmetic in range for the smoke test. */
    if (input < -1000 || input > 1000) return -1;
    char *text = malloc(64);
    if (text == NULL) return -2;

    int n = snprintf(text, 64, "%d", input);
    if (n <= 0 || n >= 64) {
        free(text);
        return -3;
    }
    errno = 0;
    char *end;
    long parsed = strtol(text, &end, 10);
    int parsed_ok = errno == 0 && parsed == input && *end == '\0';
    free(text);
    if (!parsed_ok) return -4;

    thread_value = input;
    atomic_fetch_add_explicit(&call_count, 1, memory_order_relaxed);
    if (thread_value != input || !platform_memory_roundtrip(input)) return -5;
    if (call_sin(0.0) != 0.0) return -6;
    return input * input;
}
