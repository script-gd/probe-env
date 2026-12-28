// Dedicated quiescent Godot scene only. An extension-private CAS and a direct
// read are experimental controls; neither protects the engine from a writer.
#if defined(_WIN32)
# ifndef NOMINMAX
#  define NOMINMAX
# endif
# ifndef WIN32_LEAN_AND_MEAN
#  define WIN32_LEAN_AND_MEAN
# endif
# include <windows.h>
# include <intrin.h>
#elif defined(__APPLE__)
# include <os/lock.h>
#elif defined(__linux__)
# include <sched.h>
# include <dirent.h>
#endif
#include "locate.hpp"
#include <algorithm>
#include <array>
#include <atomic>
#include <chrono>
#include <cinttypes>
#include <ctime>
#include <numeric>
#include <random>
#include <utility>
#include <vector>

#if defined(_MSC_VER)
# define ODB_NOINLINE __declspec(noinline)
# define ODB_INLINE __forceinline
#else
# define ODB_NOINLINE __attribute__((noinline))
# define ODB_INLINE inline __attribute__((always_inline))
#endif
#if defined(_WIN32)
# define ODB_EXPORT __declspec(dllexport)
#else
# define ODB_EXPORT __attribute__((visibility("default")))
#endif
namespace {
constexpr unsigned N = 100000;
constexpr ID mask = (ID{1} << 39) - 1;
using IDs = std::vector<ID>;
using Refs = std::vector<U>;
enum class Sync { None, Engine, Private };
static_assert(std::atomic<bool>::is_always_lock_free && sizeof(std::atomic<bool>) == 1);
alignas(128) std::atomic<bool> private_lock{false};
alignas(128) unsigned retries = 0, contended = 0;

ODB_INLINE void pause_cpu() {
#if defined(_WIN32)
    YieldProcessor();
#elif defined(__aarch64__) || defined(__arm64__)
    __asm__ __volatile__("yield");
#elif defined(__x86_64__)
    __builtin_ia32_pause();
#endif
}
ODB_INLINE void acquire_cas(std::atomic<bool> &spin) {
    for (;;) {
        bool expected = false;
        if (spin.compare_exchange_weak(expected, true, std::memory_order_acquire,
                                        std::memory_order_relaxed)) return;
        ++retries;
        // A failed LL/SC sequence can report a spurious failure on AArch64.
        contended += expected;
        do { pause_cpu(); } while (spin.load(std::memory_order_relaxed));
    }
}
template<Sync L> ODB_INLINE void acquire(DB db) {
    if constexpr (L == Sync::Engine) {
#if defined(__APPLE__)
        os_unfair_lock_lock(reinterpret_cast<os_unfair_lock_t>(db.lock));
#else
        acquire_cas(*reinterpret_cast<std::atomic<bool> *>(db.lock));
#endif
    }
    if constexpr (L == Sync::Private) acquire_cas(private_lock);
}
template<Sync L> ODB_INLINE void release(DB db) {
    if constexpr (L == Sync::Engine) {
#if defined(__APPLE__)
        os_unfair_lock_unlock(reinterpret_cast<os_unfair_lock_t>(db.lock));
#else
        reinterpret_cast<std::atomic<bool> *>(db.lock)->store(false, std::memory_order_release);
#endif
    }
    if constexpr (L == Sync::Private) private_lock.store(false, std::memory_order_release);
}

struct Table { U base; unsigned capacity; };
ODB_INLINE Table snapshot(DB db) {
    return {read_at<U>(db.table), read_at<unsigned>(db.capacity)};
}
ODB_INLINE Table refreshed(DB db) {
    // Force actual loads in the no-lock controls. No hardware barrier is needed
    // for this benchmark. These loads do not form a concurrent reader protocol.
#if defined(_MSC_VER)
    std::atomic_signal_fence(std::memory_order_seq_cst);
    return snapshot(db);
#else
    return {__atomic_load_n(reinterpret_cast<U *>(db.table), __ATOMIC_RELAXED),
            __atomic_load_n(reinterpret_cast<unsigned *>(db.capacity), __ATOMIC_RELAXED)};
#endif
}

template<bool BoolOnly> ODB_INLINE U lookup(Table t, ID id) {
    unsigned i = unsigned(id & 0xffffff);
    if (i >= t.capacity) return 0;
    U addr = t.base + U(i) * 16;
    ID want = (id >> 24) & mask;
    bool same = (read_at<ID>(addr) & mask) == want;
    // For Godot-issued IDs, generation zero is reserved for a vacant slot.
    // The pure boolean variant never fetches the pointer at offset +8.
    if constexpr (BoolOnly) return U((want != 0) & same);
    else return same ? read_at<U>(addr + 8) : U(0);
}

// Compile-time unrolling for each batch width. No engine calls or callback
// under the lock. Width 3 ends with one extra one-ID critical section.
template<Sync L, bool BoolOnly, size_t... I>
ODB_INLINE auto batch(DB db, const ID *ids, std::index_sequence<I...>) {
    acquire<L>(db);
    Table t = L == Sync::None ? refreshed(db) : snapshot(db);
    std::array<U, sizeof...(I)> values{lookup<BoolOnly>(t, ids[I])...};
    release<L>(db);
    return values;
}
template<bool BoolOnly, bool Check, size_t... I>
ODB_INLINE unsigned consume(const std::array<U, sizeof...(I)> &values,
                            const U *expected, std::index_sequence<I...>) {
    if constexpr (Check) {
        if (((values[I] != (BoolOnly ? U(expected[I] != 0) : expected[I])) || ...))
            fail("per-ID result mismatch");
    }
    return (unsigned(values[I] != 0) + ...);
}
template<Sync L, unsigned Width, bool BoolOnly, bool Check>
ODB_NOINLINE unsigned scan(DB db, Lookup, const ID *ids, const U *expected) {
    unsigned hits = 0;
    constexpr auto full = std::make_index_sequence<Width>{};
    for (unsigned i = 0; i < N - N % Width; i += Width) {
        auto values = batch<L, BoolOnly>(db, ids + i, full);
        hits += consume<BoolOnly, Check>(values, Check ? expected + i : nullptr, full);
    }
    if constexpr (N % Width) {
        constexpr auto tail = std::make_index_sequence<N % Width>{};
        constexpr unsigned i = N - N % Width;
        auto values = batch<L, BoolOnly>(db, ids + i, tail);
        hits += consume<BoolOnly, Check>(values, Check ? expected + i : nullptr, tail);
    }
    return hits;
}
template<bool Check> ODB_NOINLINE unsigned official(DB, Lookup fn, const ID *ids,
                                                    const U *expected) {
    unsigned hits = 0;
    for (unsigned i = 0; i < N; ++i) {
        U p = reinterpret_cast<U>(fn(ids[i]));
        if constexpr (Check) if (p != expected[i]) fail("official changed");
        hits += p != 0;
    }
    return hits;
}
template<bool Check> ODB_NOINLINE unsigned hoist(DB db, Lookup, const ID *ids,
                                                 const U *expected) {
    const Table t = snapshot(db);
    unsigned hits = 0;
    for (unsigned i = 0; i < N; ++i) {
        U p = lookup<false>(t, ids[i]);
        if constexpr (Check) if (p != expected[i]) fail("hoist mismatch");
        hits += p != 0;
    }
    return hits;
}
using Kernel = unsigned (*)(DB, Lookup, const ID *, const U *);
struct Mode { const char *name; Kernel timed; Kernel checked; };
template<Sync L, unsigned Width, bool BoolOnly> constexpr Mode mode(const char *name) {
    return {name, scan<L, Width, BoolOnly, false>, scan<L, Width, BoolOnly, true>};
}
constexpr Mode cases[] = {
    {"official", official<false>, official<true>},
    mode<Sync::None,1,false>("direct"),
    mode<Sync::Engine,4,false>("cas4"),
    mode<Sync::Engine,1,false>("cas1"),
    {"hoist", hoist<false>, hoist<true>},
    mode<Sync::None,1,true>("validator"),
    mode<Sync::None,4,false>("direct4"),
    mode<Sync::Engine,4,true>("cas4validator"),
    mode<Sync::Engine,1,true>("cas1validator"),
    mode<Sync::Engine,2,true>("cas2validator"),
    mode<Sync::Engine,3,true>("cas3validator"),
    mode<Sync::Engine,2,false>("cas2"),
    mode<Sync::Engine,3,false>("cas3"),
    mode<Sync::Private,1,true>("private1"),
    mode<Sync::Private,2,true>("private2"),
    mode<Sync::Private,3,true>("private3"),
    mode<Sync::Private,4,true>("private4")
};
constexpr unsigned modes = sizeof(cases) / sizeof(cases[0]);

// The standard fixes mt19937 outputs but not std::shuffle's transformation.
// Rejection sampling keeps each Fisher-Yates swap unbiased across toolchains.
void shuffle_fixed(unsigned *a, unsigned n, std::mt19937 &rng) {
    while (n > 1) {
        std::uint32_t x, threshold = (std::uint32_t(0) - n) % n;
        do { x = static_cast<std::uint32_t>(rng()); } while (x < threshold);
        std::swap(a[n - 1], a[x % n]);
        --n;
    }
}
unsigned param(const char *name, unsigned fallback) {
    const char *s = std::getenv(name);
    if (!s) return fallback;
    char *end = nullptr;
    auto value = std::strtoul(s, &end, 10);
    if (*end || value < 1 || value > 1024) fail("invalid benchmark parameter");
    return unsigned(value);
}
std::uint64_t stamp() {
    using namespace std::chrono;
    return std::uint64_t(duration_cast<nanoseconds>(steady_clock::now().time_since_epoch()).count());
}
std::uint64_t cpu_stamp() {
#if defined(_WIN32)
    FILETIME created, exited, kernel, user;
    if (!GetThreadTimes(GetCurrentThread(), &created, &exited, &kernel, &user))
        fail("GetThreadTimes");
    auto ticks = [](const FILETIME &t) {
        return (std::uint64_t(t.dwHighDateTime) << 32) | t.dwLowDateTime;
    };
    // Coarse-grained. Some Windows runners report zero on short rounds.
    return (ticks(kernel) + ticks(user)) * 100;
#else
    timespec t{};
    if (clock_gettime(CLOCK_THREAD_CPUTIME_ID, &t)) fail("thread CPU clock");
    return std::uint64_t(t.tv_sec) * 1000000000ull + t.tv_nsec;
#endif
}
int cpu() {
#if defined(__linux__)
    return sched_getcpu();
#elif defined(_WIN32)
    return int(GetCurrentProcessorNumber());
#else
    return -1;
#endif
}
int tasks() {
#if defined(__linux__)
    DIR *d = opendir("/proc/self/task");
    if (!d) return -1;
    int n = 0;
    while (auto *f = readdir(d)) n += f->d_name[0] >= '0' && f->d_name[0] <= '9';
    closedir(d);
    return n;
#else
    return -1;
#endif
}
void verify(DB db, Lookup fn, const IDs &ids, bool alive) {
    Refs refs(N);
    // Verify the whole table against the official resolver before touching a lock.
    const Table t = snapshot(db);
    for (unsigned i = 0; i < N; ++i) {
        ID id = ids[i];
        U p = reinterpret_cast<U>(fn(id));
        if (!id || (p != 0) != alive || lookup<false>(t, id) != p ||
            lookup<true>(t, id) != U(alive)) fail("preflight mismatch");
        refs[i] = p;
    }
    for (const auto &m : cases)
        if (m.checked(db, fn, ids.data(), refs.data()) != (alive ? N : 0u))
            fail("verified hit count");
}
struct Sample {
    unsigned workload, mode, round, hits;
    std::uint64_t wall, cpu;
};
Sample measure(unsigned w, unsigned m, unsigned rnd, unsigned passes,
               DB db, Lookup fn, const IDs &ids) {
    Kernel k = cases[m].timed;
    unsigned total = 0;
    const auto ct = cpu_stamp();
    const auto st = stamp();
    for (unsigned pass = 0; pass < passes; ++pass) {
        std::atomic_signal_fence(std::memory_order_seq_cst);
        total += k(db, fn, ids.data(), nullptr);
    }
    const auto ns = stamp() - st;
    const auto used = cpu_stamp() - ct;
    if (total != (w == 2 ? N / 2 : N) * passes) fail("timed hit count");
    return {w, m, rnd, total, ns, used};
}
GDExtensionInterfaceGetProcAddress proc;
// The official 4.8 editor retains this classic constructor, which sends
// POSTINITIALIZE. Generate only two marker Objects outside the timed region.
ID marker() {
    auto create = reinterpret_cast<GDExtensionInterfaceClassdbConstructObject>(proc("classdb_construct_object"));
    auto get_id = reinterpret_cast<GDExtensionInterfaceObjectGetInstanceId>(proc("object_get_instance_id"));
    auto destroy = reinterpret_cast<GDExtensionInterfaceObjectDestroy>(proc("object_destroy"));
    auto new_sn = reinterpret_cast<GDExtensionInterfaceStringNameNewWithLatin1Chars>(proc("string_name_new_with_latin1_chars"));
    auto dtor = reinterpret_cast<GDExtensionInterfaceVariantGetPtrDestructor>(proc("variant_get_ptr_destructor"));
    if (!create || !get_id || !destroy || !new_sn || !dtor) fail("marker API");
    alignas(16) Byte name[16]{};
    new_sn(name, "Object", 0);
    auto obj = create(name);
    if (!obj) fail("marker Object");
    ID id = get_id(obj);
    destroy(obj);
    dtor(GDEXTENSION_VARIANT_TYPE_STRING_NAME)(name);
    return (id >> 24) & mask;
}
void run() {
    const char *path = std::getenv("ODB_CSV");
    const char *run_id = std::getenv("ODB_RUN");
    if (!path || !run_id) fail("set ODB_CSV and ODB_RUN");
    auto *log=std::fopen("results/probe.log","w");
    if(!log) fail("log");
    const unsigned passes = param("ODB_PASSES", 24), rounds = param("ODB_ROUNDS", modes);
    auto fn = reinterpret_cast<Lookup>(proc("object_get_instance_from_id"));
    if (!fn) fail("missing official pointer");
    const auto t0 = stamp();
    Target target = locate(fn);
    const auto locate_ns = stamp() - t0;
    const DB db = target.db;
    const Table at_start = snapshot(db);
    if (at_start.capacity < N || at_start.capacity > (1u << 24) ||
        (at_start.capacity & (at_start.capacity - 1)) || !at_start.base || (at_start.base & 7) ||
        !db.lock) fail("unexpected DB state");
#if defined(__APPLE__)
    constexpr const char *engine_lock = "os_unfair_lock";
    if (U(db.lock) % alignof(os_unfair_lock)) fail("unaligned unfair lock");
#else
    constexpr const char *engine_lock = "atomic_bool_cas";
    if (read_at<Byte>(U(db.lock)) != 0) fail("engine lock is not idle");
#endif
    std::fprintf(log, "BENCH_BIND entry=%#" PRIxPTR " cap=%#" PRIxPTR " table=%#" PRIxPTR
                " lock=%#" PRIxPTR " locate_ns=%" PRIu64 " capacity=%u cpu=%d tasks=%d engine_lock=%s\n",
                target.pc - target.base, db.capacity - target.base, db.table - target.base,
                U(db.lock) - target.base, locate_ns, at_start.capacity, cpu(), tasks(), engine_lock);
    std::fprintf(log, "BENCH_CONFIG passes=%u rounds=%u modes=%u private=isolated_cas_not_engine_lock\n",
                passes, rounds, modes);
    std::fflush(log);
    IDs live(N), dead(N), mixed(N), random(N);
    FILE *in = std::fopen("ext/ids.bin", "rb");
    if (!in || std::fread(live.data(), 8, N, in) != N || std::fread(dead.data(), 8, N, in) != N ||
        std::fgetc(in) != EOF) fail("input");
    std::fclose(in);
    auto slot = [](ID id) { return id & 0xffffff; };
    unsigned reuse = 0;
    for (unsigned i = 0; i < N; ++i) reuse += slot(live[i]) == slot(dead[i]);
    std::sort(live.begin(), live.end(), [&](ID a, ID b) { return slot(a) < slot(b); });
    std::sort(dead.begin(), dead.end(), [&](ID a, ID b) { return slot(a) < slot(b); });
    for (unsigned i = 0; i < N; ++i)
        if (slot(live[i]) != slot(dead[i]) || (i && slot(live[i]) == slot(live[i - 1])))
            fail("expected same-slot stale IDs");
    verify(db, fn, live, true);
    verify(db, fn, dead, false);
    std::fprintf(log, "BENCH_VERIFY live=%u stale=%u reused=%u mismatches=0 slot_low=%" PRIu64
                " slot_high=%" PRIu64 "\n", N, N, reuse, slot(live.front()), slot(live.back()));
    std::fflush(log);
    std::mt19937 rng(0x47444343u);
    std::vector<unsigned> idx(N);
    std::iota(idx.begin(), idx.end(), 0u);
    shuffle_fixed(idx.data(), N, rng);
    for (unsigned i = 0; i < N; ++i) {
        random[i] = live[idx[i]];
        mixed[i] = (idx[i] & 1) ? live[idx[i]] : dead[idx[i]];
    }
    const IDs *work[] = {&live, &random, &mixed};
    constexpr const char *workname[] = {"sequential", "random", "mixed"};
    std::vector<Sample> samples(3u * modes * rounds);
    unsigned count = 0;
    for (unsigned w = 0; w < 3; ++w) for (unsigned m = 0; m < modes; ++m)
        for (int i = 0; i < 3; ++i)
            if (cases[m].timed(db, fn, work[w]->data(), nullptr) != (w == 2 ? N / 2 : N))
                fail("warmup");
    rng.seed(0x12340000u + unsigned(std::atoi(run_id)));
    const int before = tasks();
    const ID prior = marker();
    retries = contended = 0;
    std::array<unsigned, modes> order{};
    // Every full block puts every implementation in each order position once.
    for (unsigned r = 0; r < rounds; ++r) {
        if (r % modes == 0) {
            std::iota(order.begin(), order.end(), 0u);
            shuffle_fixed(order.data(), modes, rng);
        }
        for (unsigned k = 0; k < 3; ++k) {
            unsigned w = (k + r) % 3;
            for (unsigned col = 0; col < modes; ++col) {
                unsigned m = order[(col + r + w) % modes];
                samples[count++] = measure(w, m, r, passes, db, fn, *work[w]);
            }
        }
    }
    const unsigned retry_count = retries, busy_count = contended;
    const ID next = marker();
    std::fprintf(log, "BENCH_ACTIVITY generation_delta=%" PRIu64 " ext_cas_retries=%u busy_failures=%u\n",
                next - prior, retry_count, busy_count);
    if (next != prior + 1 || busy_count) fail("concurrent activity detected");
    const int after = tasks();
    const Table at_end = snapshot(db);
    if (at_end.base != at_start.base || at_end.capacity != at_start.capacity ||
        count != samples.size()) fail("DB changed or incomplete sample set");
    verify(db, fn, live, true);
    verify(db, fn, dead, false);
    FILE *file = std::fopen(path, "wb");
    if (!file) fail("output path");
    std::fprintf(file, "run,workload,mode,round,passes,queries,hits,wall_ns,cpu_ns\n");
    for (const auto &s : samples)
        std::fprintf(file, "%s,%s,%s,%u,%u,%u,%u,%" PRIu64 ",%" PRIu64 "\n", run_id,
                     workname[s.workload], cases[s.mode].name, s.round, passes, N * passes,
                     s.hits, s.wall, s.cpu);
    if (std::fclose(file)) fail("write CSV");
    std::fprintf(log, "BENCH_PASS postcheck=ok samples=%u tasks_before=%d tasks_after=%d cpu=%d\n",
                count, before, after, cpu());
    std::fclose(log);
}
void init(void *, GDExtensionInitializationLevel level) {
    if (level == GDEXTENSION_INITIALIZATION_SCENE) run();
}
void fini(void *, GDExtensionInitializationLevel) {}
} // namespace

extern "C" ODB_EXPORT GDExtensionBool bench_init(
        GDExtensionInterfaceGetProcAddress p, GDExtensionClassLibraryPtr, GDExtensionInitialization *i) {
    proc = p;
    *i = {GDEXTENSION_INITIALIZATION_SCENE, nullptr, init, fini};
    return 1;
}
