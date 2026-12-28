// Compare the original 17 kernels and both handle predicates in one process.
// Handles and IDs are prepared for the same sampled objects before timing.
#include "../kernels.hpp"
#include "history.hpp"

namespace {
void *library_token = nullptr;
constexpr unsigned TOTAL = modes + 3;
static_assert(TOTAL == 20);
struct Work {
    IDs ids;
    Refs handles;
    explicit Work(const aging::History &history, const std::vector<unsigned> &selection) {
        if (selection.size()!=N) fail("sample size");
        ids.reserve(N);
        handles.reserve(N);
        for (auto j : selection) {
            const auto &cell=history.cells[j];
            ids.push_back(cell.id);
            handles.push_back(reinterpret_cast<U>(&cell));
        }
    }
};

template<bool Null>
ODB_NOINLINE unsigned bound(DB, Lookup, const ID*, const U *handles) {
    unsigned count=0;
    for (unsigned i=0; i<N; ++i) {
        auto *h=reinterpret_cast<const aging::Handle*>(handles[i]);
        auto p=h->object.load(std::memory_order_acquire);
        count += (p==nullptr)==Null;
    }
    return count;
}
ODB_NOINLINE unsigned official_null(DB, Lookup fn, const ID *ids, const U*) {
    unsigned count=0;
    for (unsigned i=0; i<N; ++i) count+=fn(ids[i])==nullptr;
    return count;
}
struct Method { const char *name; Kernel fn; bool is_null; };
Method method(unsigned m) {
    if (m<modes) return {cases[m].name, cases[m].timed, false};
    if (m==modes) return {"official_null", official_null, true};
    if (m==modes+1) return {"handle", bound<false>, false};
    return {"handle_null", bound<true>, true};
}
void audit(DB db, Lookup fn, const Work &input, unsigned live) {
    Refs expected(N);
    const auto t=snapshot(db);
    for (unsigned i=0; i<N; ++i) {
        auto id=input.ids[i];
        auto p=fn(id);
        auto *h=reinterpret_cast<const aging::Handle*>(input.handles[i]);
        expected[i]=reinterpret_cast<U>(p);
        if (!id || h->id!=id || h->object.load()!=p || lookup<false>(t,id)!=expected[i]
            || lookup<true>(t,id)!=U(p!=nullptr)) fail("age ID check");
    }
    for (const auto &m:cases)
        if (m.checked(db,fn,input.ids.data(),expected.data())!=live) fail("checked hit count");
    for (unsigned i=modes; i<TOTAL; ++i) {
        const auto m=method(i);
        if (m.fn(db,fn,input.ids.data(),input.handles.data())!=(m.is_null?N-live:live))
            fail("binding hit count");
    }
}
struct Row { unsigned w,m,r,hits; std::uint64_t wall,thread; };
void benchmark() {
    const unsigned pct=param("ODB_PCT",0), run=param("ODB_RUN",0);
    if ((pct!=25 && pct!=50 && pct!=75 && pct!=90) || !run ||
        !std::getenv("ODB_CSV") || !std::getenv("ODB_LOG")) fail("age parameters");
    const unsigned passes=param("ODB_PASSES",12), live=N*(100-pct)/100;
    auto *log=std::fopen(std::getenv("ODB_LOG"),"w");
    if (!log) fail("open log");
    aging::History history(proc,library_token,pct,run,log);
    auto fn=reinterpret_cast<Lookup>(proc("object_get_instance_from_id"));
    if (!fn) fail("official pointer");
    const Target matched=locate(fn);
    const DB db=matched.db;
    const auto t=snapshot(db);
    if (t.capacity<N || t.capacity>(1u<<24) || (t.capacity&(t.capacity-1)) ||
        !t.base || (t.base&7) || !db.lock) fail("unexpected DB");
#if defined(__APPLE__)
    const char *lock_type="os_unfair_lock";
    if (U(db.lock)%alignof(os_unfair_lock)) fail("lock alignment");
#else
    const char *lock_type="atomic_bool_cas";
    if (read_at<Byte>(U(db.lock))!=0) fail("lock busy");
#endif
    std::fprintf(log,"BENCH_BIND engine_lock=%s capacity=%u cpu=%d entry=%#" PRIxPTR
        " cap=%#" PRIxPTR " table=%#" PRIxPTR " lock=%#" PRIxPTR "\n",lock_type,t.capacity,
        cpu(),matched.pc-matched.base,db.capacity-matched.base,db.table-matched.base,U(db.lock)-matched.base);
    const Work work[]={Work(history,history.ordered),Work(history,history.random)};
    const char *names[]={"ordered","random"};
    history.verify();
    for (const auto &input:work) audit(db,fn,input,live);
    for (const auto &input:work) for (unsigned i=0; i<TOTAL; ++i) {
        const auto m=method(i);
        for (unsigned k=0; k<3; ++k)
            if (m.fn(db,fn,input.ids.data(),input.handles.data())!=(m.is_null?N-live:live))
                fail("warmup count");
    }
    std::array<unsigned,TOTAL> perm{};
    std::iota(perm.begin(),perm.end(),0u);
    std::mt19937 rng(0xa9e50000u + run*101u + pct);
    shuffle_fixed(perm.data(),TOTAL,rng);
    std::array<Row,2*TOTAL*TOTAL> rows{};
    unsigned count=0;
    const ID prior=marker();
    retries=contended=0;
    for (unsigned r=0; r<TOTAL; ++r) for (unsigned k=0; k<2; ++k) {
        const unsigned w=(k+r)%2;
        const auto &input=work[w];
        for (unsigned col=0; col<TOTAL; ++col) {
            // Even-size Williams design. Both position and within-block
            // immediate predecessor are balanced for each workload. A simple
            // rotation would leave the same neighbour in 19 of 20 rounds.
            static_assert(TOTAL%2==0);
            const unsigned offset=(col%2) ? (col+1)/2 : TOTAL-col/2;
            const unsigned i=perm[(offset+r+w*(TOTAL/2))%TOTAL];
            const auto m=method(i);
            unsigned hits=0;
            auto ct=cpu_stamp(), start=stamp();
            for (unsigned j=0; j<passes; ++j) {
                std::atomic_signal_fence(std::memory_order_seq_cst);
                hits+=m.fn(db,fn,input.ids.data(),input.handles.data());
            }
            auto wall=stamp()-start, thread=cpu_stamp()-ct;
            if (hits!=passes*(m.is_null?N-live:live)) fail("timed hits");
            rows[count++]={w,i,r,hits,wall,thread};
        }
    }
    const ID delta=marker()-prior;
    std::fprintf(log,"BENCH_ACTIVITY generation_delta=%" PRIu64 " ext_cas_retries=%u busy_failures=%u\n",
                 delta,retries,contended);
    const auto after=snapshot(db);
    if (delta!=1 || contended || after.base!=t.base || after.capacity!=t.capacity || count!=rows.size())
        fail("unexpected activity");
    for (const auto &input:work) audit(db,fn,input,live);
    history.verify();
    history.detach();
    auto *file=std::fopen(std::getenv("ODB_CSV"),"wb");
    if (!file) fail("open results");
    std::fprintf(file,"run,pct,workload,mode,round,passes,queries,hits,wall_ns,cpu_ns\n");
    for (auto &s:rows)
        std::fprintf(file,"%u,%u,%s,%s,%u,%u,%u,%u,%" PRIu64 ",%" PRIu64 "\n",
                     run,pct,names[s.w],method(s.m).name,s.r,passes,passes*N,s.hits,s.wall,s.thread);
    if (std::fclose(file)) fail("save results");
    std::fprintf(log,"BENCH_PASS postcheck=ok samples=%u passes=%u\n",count,passes);
    if (std::fclose(log)) fail("save log");
}
void init(void*,GDExtensionInitializationLevel level) {
    if (level==GDEXTENSION_INITIALIZATION_SCENE) benchmark();
}
void fini(void*,GDExtensionInitializationLevel) {}
} // namespace
extern "C" ODB_EXPORT GDExtensionBool bench_init(GDExtensionInterfaceGetProcAddress p,
        GDExtensionClassLibraryPtr token, GDExtensionInitialization *i) {
    proc=p;
    library_token=token;
    *i={GDEXTENSION_INITIALIZATION_SCENE,nullptr,init,fini};
    return 1;
}
