// Public GDExtension API only. A handle answers whether its own binding is
// attached, with no lifetime guarantee for any subsequent Node call.
#include "../gdextension_interface.h"
#include <algorithm>
#include <array>
#include <atomic>
#include <chrono>
#include <cinttypes>
#include <cstdio>
#include <cstdlib>
#include <memory>
#include <numeric>
#include <random>
#include <vector>
#ifdef _MSC_VER
#define EXPORT __declspec(dllexport)
#define NOINLINE __declspec(noinline)
#else
#define EXPORT __attribute__((visibility("default")))
#define NOINLINE __attribute__((noinline))
#endif

namespace {
using ID = GDObjectInstanceID;
using Ptr = GDExtensionObjectPtr;
using Lookup = GDExtensionInterfaceObjectGetInstanceFromId;
constexpr unsigned N=100000, ROUNDS=16, PASSES=24, W=5, MODES=4;
struct Handle {
    std::atomic<Ptr> object{nullptr};
    ID id{};
};
static_assert(sizeof(Handle)==16 && std::atomic<Ptr>::is_always_lock_free);
static_assert(sizeof(Ptr)==8 && sizeof(ID)==8);
GDExtensionInterfaceGetProcAddress proc;
void *token;
// One synchronous setup thread. Never recycle a handle while a reader can
// still refer to it. All cells outlive both the callbacks and timed reads.
Handle *pending=nullptr;
unsigned invalidations=0;
void require(bool ok) {
    if (!ok) {
        std::fprintf(stderr, "Binding benchmark validation failed\n");
        std::fflush(nullptr);
        std::_Exit(12);
    }
}
void *create_cell(void *lib, void *obj) {
    require(lib==token && pending && obj && pending->object.load()==nullptr);
    auto *cell=pending;
    pending=nullptr;
    cell->object.store(obj,std::memory_order_release);
    return cell;
}
void free_cell(void *lib, void *obj, void *data) {
    auto *cell=static_cast<Handle*>(data);
    require(lib==token && cell && cell->object.load()==obj && obj);
    cell->object.store(nullptr,std::memory_order_release);
    ++invalidations;
}
const GDExtensionInstanceBindingCallbacks callbacks{create_cell,free_cell,nullptr};
using Clock=std::chrono::steady_clock;
std::uint64_t elapsed(Clock::time_point t) {
    return std::chrono::duration_cast<std::chrono::nanoseconds>(Clock::now()-t).count();
}
struct Input {
    std::vector<ID> ids;
    std::vector<Handle*> handles;
    void append(Handle *h) { ids.push_back(h->id); handles.push_back(h); }
};
template<bool Bound, bool Null>
NOINLINE unsigned scan(const Input &in, Lookup lookup) {
    unsigned hits=0;
    for (unsigned i=0; i<N; ++i) {
        Ptr p;
        if constexpr (Bound) p=in.handles[i]->object.load(std::memory_order_acquire);
        else p=lookup(in.ids[i]);
        hits += (p==nullptr)==Null;
    }
    return hits;
}
template<class Container>
void shuffle_fixed(Container &a, std::mt19937 &rng) {
    for (unsigned n=unsigned(a.size()); n>1; --n) {
        std::uint32_t x, low=(std::uint32_t(0)-n)%n;
        do { x=std::uint32_t(rng()); } while(x<low);
        std::swap(a[n-1],a[x%n]);
    }
}
void run() {
#define API(type, name) auto name=reinterpret_cast<GDExtensionInterface##type>(proc(#name)); require(name!=nullptr)
    API(ClassdbConstructObject,classdb_construct_object);
    API(ObjectGetInstanceId,object_get_instance_id);
    API(ObjectGetInstanceFromId,object_get_instance_from_id);
    API(ObjectGetInstanceBinding,object_get_instance_binding);
    API(ObjectFreeInstanceBinding,object_free_instance_binding);
    API(ObjectDestroy,object_destroy);
    API(StringNameNewWithLatin1Chars,string_name_new_with_latin1_chars);
    API(VariantGetPtrDestructor,variant_get_ptr_destructor);
    API(GetVariantFromTypeConstructor,get_variant_from_type_constructor);
    API(VariantCall,variant_call);
    API(VariantDestroy,variant_destroy);
#undef API
    auto to_variant=get_variant_from_type_constructor(GDEXTENSION_VARIANT_TYPE_OBJECT);
    auto drop=variant_get_ptr_destructor(GDEXTENSION_VARIANT_TYPE_STRING_NAME);
    auto attach=[&](Ptr obj, Handle *cell) {
        pending=cell;
        auto *h=object_get_instance_binding(obj,token,&callbacks);
        require(h==cell && !pending);
    };
    ID root_id{};
    auto *parent_file=std::fopen("ext/parent.bin","rb");
    require(parent_file && std::fread(&root_id,8,1,parent_file)==1);
    std::fclose(parent_file);
    Ptr parent=object_get_instance_from_id(root_id);
    require(parent && to_variant && drop);
    alignas(16) unsigned char node[16]{}, add[16]{}, root[48]{}, child[48]{}, ret[48]{};
    string_name_new_with_latin1_chars(node,"Node",0);
    string_name_new_with_latin1_chars(add,"add_child",0);
    to_variant(root,&parent);
    auto live=std::make_unique<Handle[]>(N);
    auto stale=std::make_unique<Handle[]>(N);
    std::vector<Ptr> objects(N);
    for (unsigned i=0; i<N; ++i) {
        auto old=classdb_construct_object(node);
        require(old!=nullptr);
        stale[i].id=object_get_instance_id(old);
        attach(old, &stale[i]);
        object_destroy(old);
        require(stale[i].object.load()==nullptr && invalidations==i+1);
        auto &obj=objects[i];
        obj=classdb_construct_object(node);
        require(obj!=nullptr);
        live[i].id=object_get_instance_id(obj);
        require(((live[i].id ^ stale[i].id)&0xffffff)==0 && live[i].id!=stale[i].id);
        to_variant(child,&obj);
        const void *args[]={child};
        GDExtensionCallError err{};
        variant_call(root,add,args,1,ret,&err);
        require(err.error==GDEXTENSION_CALL_OK);
        variant_destroy(ret);
        variant_destroy(child);
    }
    variant_destroy(root);
    drop(add);
    drop(node);
    const auto begin=Clock::now();
    for (unsigned i=0; i<N; ++i) attach(objects[i], &live[i]);
    auto bind_ns=elapsed(begin);
    auto verify=[&] {
        for (unsigned i=0; i<N; ++i) {
            require(live[i].object.load()==objects[i] &&
                    object_get_instance_from_id(live[i].id)==objects[i]);
            require(!stale[i].object.load() && !object_get_instance_from_id(stale[i].id));
        }
    };
    verify();
    const char *names[W]={"sequential","random","rare","mixed","hot"};
    const unsigned alive[W]={N,N,N-N/100,N/2,N};
    const char *modes[MODES]={"official","official_null","handle","handle_null"};
    using Kernel=unsigned(*)(const Input&,Lookup);
    Kernel fn[MODES]={scan<false,false>,scan<false,true>,scan<true,false>,scan<true,true>};
    Input inputs[W];
    std::vector<unsigned> order(N);
    std::iota(order.begin(),order.end(),0u);
    std::mt19937 rng(0x47444343u);
    shuffle_fixed(order,rng);
    for (unsigned i=0; i<N; ++i) {
        auto j=order[i];
        inputs[0].append(&live[i]);
        inputs[1].append(&live[j]);
        inputs[2].append(j%100 ? &live[j] : &stale[j]);
        inputs[3].append(j%2 ? &live[j] : &stale[j]);
        inputs[4].append(&live[0]);
    }
    for (unsigned w=0; w<W; ++w) for (unsigned m=0; m<MODES; ++m)
        for (unsigned k=0; k<3; ++k)
            require(fn[m](inputs[w],object_get_instance_from_id)==(m%2 ? N-alive[w] : alive[w]));
    const char *run_id=std::getenv("ODB_RUN");
    require(run_id && std::getenv("ODB_CSV"));
    rng.seed(0x19190000u+std::atoi(run_id));
    struct Row { unsigned w,m,r,hits; std::uint64_t ns; };
    std::vector<Row> rows;
    rows.reserve(ROUNDS*MODES*W);
    std::array<unsigned,MODES> perm{0,1,2,3};
    for (unsigned r=0; r<ROUNDS; ++r) {
        if (r%MODES==0) shuffle_fixed(perm,rng);
        for (unsigned k=0; k<W; ++k) for (unsigned col=0; col<MODES; ++col) {
            unsigned w=(k+r)%W, m=perm[(col+r+w)%MODES], hits=0;
            auto method=fn[m];
            auto start=Clock::now();
            for (unsigned p=0; p<PASSES; ++p) {
                std::atomic_signal_fence(std::memory_order_seq_cst);
                hits+=method(inputs[w],object_get_instance_from_id);
            }
            auto ns=elapsed(start);
            require(hits==PASSES*(m%2 ? N-alive[w] : alive[w]));
            rows.push_back({w,m,r,hits,ns});
        }
    }
    verify();
    // Explicit unbinding invalidates the cell even if the Node is still alive.
    for (auto obj:objects) object_free_instance_binding(obj,token);
    require(invalidations==2*N);
    for (unsigned i=0; i<N; ++i)
        require(!live[i].object.load() && object_get_instance_from_id(live[i].id)==objects[i]);
    auto *out=std::fopen(std::getenv("ODB_CSV"),"wb");
    require(out!=nullptr);
    std::fprintf(out,"run,workload,mode,round,queries,hits,wall_ns,bind_100k_ns\n");
    for (auto s:rows)
        std::fprintf(out,"%s,%s,%s,%u,%u,%u,%" PRIu64 ",%" PRIu64 "\n",run_id,
                     names[s.w],modes[s.m],s.r,N*PASSES,s.hits,s.ns,bind_ns);
    require(std::fclose(out)==0);
    std::printf("BIND_PASS retired=%u reused=%u detached_alive=%u rows=%zu\n",N,N,N,rows.size());
}
void start(void*,GDExtensionInitializationLevel level) {
    if (level==GDEXTENSION_INITIALIZATION_SCENE) run();
}
void stop(void*,GDExtensionInitializationLevel) {}
}
extern "C" EXPORT GDExtensionBool bench_init(GDExtensionInterfaceGetProcAddress get,
        GDExtensionClassLibraryPtr lib, GDExtensionInitialization *init) {
    proc=get;
    token=lib;
    *init={GDEXTENSION_INITIALIZATION_SCENE,nullptr,start,stop};
    return 1;
}
