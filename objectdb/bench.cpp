#include "kernels.hpp"
namespace {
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
