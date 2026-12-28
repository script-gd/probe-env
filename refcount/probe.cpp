// Single-threaded private ABI experiment. Use the verified engine builds in build.py only.
#ifdef NDEBUG
#error "Assertions are required by this benchmark."
#endif
#include "gdextension_interface.h"
#include <cstdint>
#include <cassert>
#include <cstdio>
#include <cstring>
#include <atomic>
#include <random>
#include <algorithm>
#include <chrono>
#include <vector>
#include <cstddef>
using Obj=GDExtensionObjectPtr;
using Bind=GDExtensionMethodBindPtr;
using Bool=GDExtensionBool;
using Method=bool(*)(Obj); // private per-platform ABI, zero this adjustment
using Counter=std::atomic<uint32_t>;
using Clock=std::chrono::steady_clock;
#include "locator.hpp"
static GDExtensionClassLibraryPtr token;
static GDExtensionInterfaceGetProcAddress proc;
struct Ops {
    GDExtensionInterfaceObjectMethodBindPtrcall call;
    Bind ref, unref, get;
    Method direct_ref=nullptr, direct_unref=nullptr;
    size_t offset=0, pending_offset=0;
    inline bool api(Bind fn, Obj o) const {
        Bool b=0;
        call(fn,o,nullptr,&b);
        return b;
    }
    inline Counter &counter(Obj o) const {
        return *reinterpret_cast<Counter*>(static_cast<unsigned char*>(o)+offset);
    }
    inline Counter &in_flight(Obj o) const {
        return *reinterpret_cast<Counter*>(static_cast<unsigned char*>(o)+pending_offset);
    }
    int64_t value(Obj o) const {
        int64_t count=-1;
        call(get,o,nullptr,&count);
        return count;
    }
    void check(Obj o, int expected) const {
        require(value(o)==expected && counter(o).load()==uint32_t(expected),"counter mismatch");
        require(in_flight(o).load(std::memory_order_acquire)==0,"in-flight imbalance");
    }
    // A caller-owned reference protects access before registration. On
    // success, the final decrement of in_flight must be the last access.
    inline bool try_counted(Obj o,uint32_t n) const {
        auto &d=in_flight(o);
        d.fetch_add(1,std::memory_order_acq_rel);
        const bool success=counter(o).compare_exchange_strong(n,n-1,std::memory_order_acq_rel);
        d.fetch_sub(1,std::memory_order_acq_rel);
        return success;
    }
    inline bool counted_release(Obj o) const {
        const uint32_t n=counter(o).load(std::memory_order_acquire);
        if(n>=3 && try_counted(o,n)) return false;
        // Including failed CAS: the extra registration must already be
        // dropped before delegating a possible final release to Godot.
        return direct_unref(o);
    }
    template<bool add,bool engine=false> inline bool guarded(Obj o) const {
        auto &v=counter(o);
        uint32_t c=v.load(std::memory_order_acquire);
        if(c >= (add?2u:3u) && (!add || c<UINT32_MAX)
           && v.compare_exchange_strong(c,add?c+1:c-1,std::memory_order_acq_rel)) {
            return add;
        }
        if constexpr(engine) return add?direct_ref(o):direct_unref(o);
        return api(add?ref:unref,o);
    }
    template<int m> inline bool pair(Obj o) const {
        bool ok,die;
        if constexpr(m==0) {ok=api(ref,o);die=api(unref,o);}
        if constexpr(m==1) {ok=direct_ref(o);die=direct_unref(o);}
        if constexpr(m==2) {ok=guarded<true>(o);die=guarded<false>(o);}
        if constexpr(m==3) {ok=guarded<true,true>(o);die=guarded<false,true>(o);}
        if constexpr(m==4) {ok=guarded<true,true>(o);die=counted_release(o);}
        if constexpr(m==5) {  // only when two independent strong references stay held
            counter(o).fetch_add(1,std::memory_order_acq_rel);
            counter(o).fetch_sub(1,std::memory_order_acq_rel);
            return true;
        }
        return ok & !die;
    }
};
static constexpr int N=100000;
static constexpr int PASSES=4;
template<int m,bool hot> NOINLINE
double run(const Ops &ops, Obj *objects) {
    unsigned ok=0;
    Obj first=objects[0];
    auto t=Clock::now();
    for(int pass=0;pass<PASSES;++pass)
        for(int i=0;i<N;++i)
            ok+=ops.pair<m>(hot?first:objects[i]);
    auto dt=Clock::now()-t;
    assert(ok==PASSES*N);
    return std::chrono::duration<double,std::nano>(dt).count()/(N*PASSES);
}
static unsigned inc,dec;
static size_t verify_pending=0;
static GDExtensionInstanceBindingCallbacks callbacks={
   [](void*,void* obj){return obj;}, [](void*,void*,void*){},
   [](void*,void* self,Bool add)->Bool{
       if(locator::observing) locator::observing->callback(self,add);
       if(verify_pending)
           require(locator::read<uint32_t>(self,verify_pending)==(add?0u:1u),"binding trace mismatch");
       ++(add?inc:dec);
       return 1;
   }
};
static void init(void*,GDExtensionInitializationLevel level) {
    if(level!=GDEXTENSION_INITIALIZATION_SCENE) return;
    const char *path=std::getenv("GD_RC_LOG");
    if(!path || !(report=std::fopen(path,"w"))) std::abort();
    #define API(type,name) auto name=reinterpret_cast<GDExtensionInterface##type>(proc(#name));assert(name)
    API(StringNameNewWithLatin1Chars,string_name_new_with_latin1_chars);
    API(VariantGetPtrDestructor,variant_get_ptr_destructor);
    API(ClassdbGetMethodBind,classdb_get_method_bind);
    API(ObjectMethodBindPtrcall,object_method_bind_ptrcall);
    API(ClassdbConstructObject3,classdb_construct_object3);
    API(ObjectDestroy,object_destroy);
    API(ObjectGetInstanceBinding,object_get_instance_binding);
    auto sn_free=variant_get_ptr_destructor(GDEXTENSION_VARIANT_TYPE_STRING_NAME);
    alignas(16) unsigned char rc[16]{};
    string_name_new_with_latin1_chars(rc,"RefCounted",0);
    auto method=[&](const char *cls, const char *name, int64_t hash){
       alignas(16) unsigned char c[16]{},n[16]{};
       string_name_new_with_latin1_chars(c,cls,0);
       string_name_new_with_latin1_chars(n,name,0);
       Bind b=classdb_get_method_bind(c,n,hash);
       sn_free(n);sn_free(c);assert(b);return b;
    };
    Ops ops{object_method_bind_ptrcall,method("RefCounted","reference",2240911060LL),
        method("RefCounted","unreference",2240911060LL),method("RefCounted","get_reference_count",3905245786LL)};
    const char *variant=std::getenv("GD_RC_VARIANT");
    require(variant && (!std::strcmp(variant,"editor") || !std::strcmp(variant,"debug") ||
                         !std::strcmp(variant,"release")), "invalid engine variant");
    const auto targets=locator::methods(ops.ref, ops.unref, method("RefCounted","init_ref",2240911060LL), ops.get, !std::strcmp(variant,"release"));
    ops.direct_ref=targets.ref;
    ops.direct_unref=targets.unref;
    auto notify=method("Object","notification",4023243586LL);
    const int64_t what=0;
    const Bool reverse=0;
    const void* args[]={&what,&reverse};
    auto create=[&](const void *name){
        auto o=classdb_construct_object3(name);
        require(o!=nullptr,"construction failed");
        object_method_bind_ptrcall(notify,o,args,nullptr);
        return o;
    };
    alignas(16) unsigned char theme[16]{};
    string_name_new_with_latin1_chars(theme,"Theme",0);
    Obj x=create(theme),y=create(theme);
    sn_free(theme);
    for(auto o:{x,y})
        require(object_get_instance_binding(o,token,&callbacks)==o,"observer binding");
    const auto layout=locator::counter_offsets(ops,x,y);
    ops.offset=layout.rc;
    ops.pending_offset=layout.pending;
    verify_pending=layout.pending;
    for(auto o:{x,y}) {
        require(ops.api(ops.unref,o),"release observer");
        object_destroy(o);
    }
    Obj a=create(rc),b=create(rc);
    auto relative=[&](auto fn){return (unsigned long long)(reinterpret_cast<uintptr_t>(fn)-targets.base);};
    std::fprintf(report,"RC_LOC,bind=%zu,rc=%zu,ref=0x%llx,unref=0x%llx,get=0x%llx,pending=%zu,variant=%s\n",
        targets.slot,ops.offset,relative(targets.ref),relative(targets.unref),relative(targets.get),
        ops.pending_offset,variant);
    std::fflush(report);
    // Check pointer identity and direction independently, before timing.
    for(auto o:{a,b}) {
        ops.check(o,1);
        require(targets.get(o)==1 && targets.ref(o),"direct retain");
        ops.check(o,2);
        require(targets.get(o)==2 && targets.ref(o),"direct second retain");
        ops.check(o,3);
        require(targets.get(o)==3 && !targets.unref(o),"direct release");
        ops.check(o,2);
        require(!targets.unref(o),"direct second release");
        ops.check(o,1);
    }
    require(ops.api(ops.ref,b),"setup failed-CAS test");
    require(!ops.try_counted(b,3),"stale count unexpectedly matched");
    ops.check(b,2);
    require(ops.api(ops.ref,b) && ops.try_counted(b,3),"successful counted decrement");
    ops.check(b,2);
    require(!ops.counted_release(b),"restore test baseline");
    ops.check(b,1);
    std::fprintf(report,"RC_COUNTED_OK\n");
    Obj test=a;
    assert(object_get_instance_binding(test,token,&callbacks)==test);
    for(unsigned refs:{1u,2u}) {
        if(refs==2) assert(ops.api(ops.ref,test));
        auto verify=[&](auto fn){
            inc=dec=0;
            assert(fn());ops.check(test,refs);
            assert(inc==2-refs && dec==2-refs);
        };
        verify([&]{return ops.pair<0>(test);});
        verify([&]{return ops.pair<1>(test);});
        verify([&]{return ops.pair<2>(test);});
        verify([&]{return ops.pair<3>(test);});
        verify([&]{return ops.pair<4>(test);});
        if(refs==2) verify([&]{return ops.pair<5>(test);});
        std::fprintf(report,"Callbacks for baseline %d all methods verified +%u/-%u\n",refs,inc,dec);
    }
    assert(!ops.api(ops.unref,test));
    require(ops.guarded<false,true>(b),"hybrid final release");
    object_destroy(b);
    require(ops.counted_release(a),"counted final release");
    object_destroy(a);
    std::fflush(report);
    if(std::getenv("GD_RC_SMOKE")) {
        sn_free(rc);
        std::fprintf(report,"RC_CHECKS_OK\n");
        std::fclose(report);
        return;
    }
    std::vector<Obj> objects(N);
    for(auto &o:objects) {
        o=create(rc);
        ops.check(o,1);
    }
    sn_free(rc);
    std::mt19937 rng(42);
    std::shuffle(objects.begin(),objects.end(),rng);
    using Fn=double(*)(const Ops&,Obj*);
    Fn fns[2][6]={{run<0,false>,run<1,false>,run<2,false>,run<3,false>,run<4,false>,run<5,false>},
                  {run<0,true>, run<1,true>, run<2,true>, run<3,true>,run<4,true>,run<5,true>}};
    const char *modes[]={"ptrcall","engine","guarded","hybrid","counted","pinned"};
    // Each workload uses the same permutation. Only the number of existing owners changes.
    std::vector<unsigned> extra(N,0);
    std::fill_n(extra.begin(),N/2,1);
    std::shuffle(extra.begin(),extra.end(),rng);
    for(int refs:{1,2,0}) {
        if(refs==2) for(auto o:objects) assert(ops.api(ops.ref,o));
        if(refs==0) for(int i=0;i<N;++i) if(!extra[i]) assert(!ops.api(ops.unref,objects[i]));
        auto check_all=[&]{
            for(int i=0;i<N;++i) ops.check(objects[i],refs?refs:1+extra[i]);
        };
        check_all();
        int methods=refs==2?6:5;
        for(int hot:{1,0}) {
            if(hot && !refs) continue;
            for(int round=-1;round<20;++round) {
                for(int i=0;i<methods;++i) {
                    int mode=(round+1+i)%methods;
                    double ns=fns[hot][mode](ops,objects.data());
                    if(round>=0) std::fprintf(report,"RC,%d,%s,%s,%d,%.5f\n",refs,hot?"hot":"random",modes[mode],round,ns);
                }
            }
            check_all();
        }
    }
    for(int i=0;i<N;++i) {
        if(extra[i]) assert(!ops.api(ops.unref,objects[i]));
        ops.check(objects[i],1);
    }
    for(auto o:objects) {assert(ops.api(ops.unref,o));object_destroy(o);}
    std::fprintf(report,"RC_CHECKS_OK\n");
    std::fclose(report);
}
static void fini(void*,GDExtensionInitializationLevel){}
extern "C" EXPORT_API Bool bench_init(GDExtensionInterfaceGetProcAddress p,GDExtensionClassLibraryPtr lib,GDExtensionInitialization *i){
    token=lib;proc=p;*i={GDEXTENSION_INITIALIZATION_SCENE,nullptr,init,fini};return 1;
}
