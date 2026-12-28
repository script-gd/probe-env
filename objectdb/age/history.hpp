#pragma once
// A controlled history of actual Godot Node IDs. All callbacks and setup
// happen on the main thread. The timed readers never recycle a handle.
#include "../gdextension_interface.h"
#include <algorithm>
#include <atomic>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <memory>
#include <random>
#include <vector>

namespace aging {
struct Handle {
    std::atomic<void *> object{nullptr};
    GDObjectInstanceID id{};
};
static_assert(sizeof(Handle)==16 && std::atomic<void *>::is_always_lock_free);

struct History {
    std::unique_ptr<Handle[]> cells;
    std::vector<unsigned> ordered, random;

private:
    static constexpr unsigned active=99900, permanent=100, sample=100000;
    static constexpr unsigned slot_mask=0xffffff;
    static inline History *owner=nullptr;
    Handle *pending=nullptr;
    void *token;
    unsigned total=0, invalidations=0;
    std::vector<unsigned char> stale;
    std::vector<unsigned> replaced;
    GDExtensionInterfaceObjectGetInstanceFromId lookup;
    GDExtensionInterfaceObjectFreeInstanceBinding release;
    static void check(bool ok, const char *what) {
        if (!ok) {
            std::fprintf(stderr,"History validation failed at %s\n", what);
            std::fflush(nullptr);
            std::_Exit(12);
        }
    }
    static void *create_cell(void *lib, void *obj) {
        check(owner && owner->token==lib && owner->pending && obj,"binding creation");
        auto *cell=owner->pending;
        owner->pending=nullptr;
        cell->object.store(obj,std::memory_order_release);
        return cell;
    }
    static void free_cell(void *lib, void *obj, void *data) {
        auto *cell=static_cast<Handle*>(data);
        check(owner && owner->token==lib && obj && cell && cell->object.load()==obj,"invalidation");
        cell->object.store(nullptr,std::memory_order_release);
        ++owner->invalidations;
    }
    // A fixed Fisher-Yates implementation reproduces the same permutations
    // under libstdc++, libc++ and MSVC. Reject incomplete modulo buckets.
    static unsigned draw(std::mt19937 &rng, unsigned n) {
        std::uint32_t x, low=(std::uint32_t(0)-n)%n;
        do { x=std::uint32_t(rng()); } while(x<low);
        return x%n;
    }
    template<class T>
    static void shuffle(T *a, unsigned n, std::mt19937 &rng) {
        for (; n>1; --n) std::swap(a[n-1],a[draw(rng,n)]);
    }
    void plan(unsigned pct, unsigned run, FILE *log) {
        check(pct==25 || pct==50 || pct==75 || pct==90,"percentage");
        total=active*100/(100-pct);
        const unsigned width=total/10;
        const unsigned slope=pct<50 ? pct : 100-pct;
        stale.resize(total);
        ordered.reserve(sample);
        std::mt19937 flags(0x4e4f4400u+run), subset(0x6d656d00u+run);
        for (unsigned d=0; d<10; ++d) {
            const unsigned rate=10*pct+9*slope-2*d*slope; // per thousand
            check(width*rate%1000==0,"decile rounding");
            const unsigned count=width*rate/1000, want=10*rate;
            const unsigned start=d*width;
            std::fill_n(stale.data()+start,count,1);
            // Reserve the last ID for a survivor. This ensures the set of
            // still-resident nodes marked for replacement cannot empty early.
            shuffle(stale.data()+start,width-(d==9 ? 1u : 0u),flags);
            std::vector<unsigned> bucket[2];
            for (unsigned i=start; i<start+width; ++i) bucket[stale[i]].push_back(i);
            for (unsigned k=0; k<2; ++k) {
                auto &b=bucket[k];
                const unsigned n=k ? want : 10000-want;
                check(b.size()>=n,"sampling quota");
                shuffle(b.data(),unsigned(b.size()),subset);
                ordered.insert(ordered.end(),b.begin(),b.begin()+n);
            }
            std::fprintf(log,"BIN d=%u issued=%u stale=%u sampled=10000 expired=%u\n",
                         d,width,count,want);
        }
        std::sort(ordered.begin(),ordered.end());
        check(ordered.size()==sample && std::adjacent_find(ordered.begin(),ordered.end())==ordered.end(),"unique sample");
        random=ordered;
        std::mt19937 order(0x47444343u+run);
        shuffle(random.data(),sample,order);
    }

public:
    History(GDExtensionInterfaceGetProcAddress proc, void *lib, unsigned pct,
            unsigned run, FILE *log) : token(lib) {
        check(!owner && proc && lib && log,"setup");
        owner=this;
        plan(pct,run,log);
#define AGING_API(type,name) auto name=reinterpret_cast<GDExtensionInterface##type>(proc(#name)); check(name!=nullptr,#name)
        AGING_API(ClassdbConstructObject,classdb_construct_object);
        AGING_API(ObjectGetInstanceId,object_get_instance_id);
        AGING_API(ObjectGetInstanceFromId,object_get_instance_from_id);
        AGING_API(ObjectGetInstanceBinding,object_get_instance_binding);
        AGING_API(ObjectFreeInstanceBinding,object_free_instance_binding);
        AGING_API(ObjectDestroy,object_destroy);
        AGING_API(StringNameNewWithLatin1Chars,string_name_new_with_latin1_chars);
        AGING_API(VariantGetPtrDestructor,variant_get_ptr_destructor);
        AGING_API(GetVariantFromTypeConstructor,get_variant_from_type_constructor);
        AGING_API(VariantCall,variant_call);
        AGING_API(VariantDestroy,variant_destroy);
#undef AGING_API
        lookup=object_get_instance_from_id;
        release=object_free_instance_binding;
        auto to_variant=get_variant_from_type_constructor(GDEXTENSION_VARIANT_TYPE_OBJECT);
        auto drop=variant_get_ptr_destructor(GDEXTENSION_VARIANT_TYPE_STRING_NAME);
        GDObjectInstanceID root_id{};
        auto *parent_file=std::fopen("ext/parent.bin","rb");
        check(parent_file && std::fread(&root_id,8,1,parent_file)==1,"parent file");
        std::fclose(parent_file);
        void *parent=lookup(root_id);
        check(parent && to_variant && drop,"parent");
        alignas(16) unsigned char node[16]{}, add[16]{}, root[48]{}, child[48]{}, ret[48]{};
        string_name_new_with_latin1_chars(node,"Node",0);
        string_name_new_with_latin1_chars(add,"add_child",0);
        to_variant(root,&parent);
        auto add_child=[&](void *obj) {
            check(obj!=nullptr,"child");
            to_variant(child,&obj);
            const void *args[]={child};
            GDExtensionCallError err{};
            variant_call(root,add,args,1,ret,&err);
            check(err.error==GDEXTENSION_CALL_OK,"add_child");
            variant_destroy(ret);
            variant_destroy(child);
        };
        for (unsigned i=0; i<permanent; ++i) add_child(classdb_construct_object(node));
        static const GDExtensionInstanceBindingCallbacks callbacks{create_cell,free_cell,nullptr};
        cells=std::make_unique<Handle[]>(total);
        std::vector<unsigned> pool;
        pool.reserve(active);
        replaced.reserve(total-active);
        std::mt19937 victims(0x504f4f00u+run);
        for (unsigned i=0; i<total; ++i) {
            if (i>=active) {
                check(!pool.empty(),"victim pool");
                const unsigned j=draw(victims,unsigned(pool.size()));
                const unsigned old=pool[j];
                pool[j]=pool.back();
                pool.pop_back();
                replaced.push_back(old);
                object_destroy(cells[old].object.load());
                check(!cells[old].object.load() && invalidations==replaced.size(),"destruction callback");
            }
            void *obj=classdb_construct_object(node);
            check(obj!=nullptr,"construct Node");
            cells[i].id=object_get_instance_id(obj);
            pending=&cells[i];
            auto *binding=object_get_instance_binding(obj,token,&callbacks);
            check(binding==&cells[i] && !pending && cells[i].object.load()==obj,"attach");
            if (stale[i]) pool.push_back(i);
        }
        check(pool.empty() && invalidations==total-active,"replacement count");
        for (unsigned i=0; i<total; ++i) if (!stale[i]) add_child(cells[i].object.load());
        variant_destroy(root);
        drop(add);
        drop(node);
        std::vector<unsigned> slots;
        slots.reserve(sample);
        unsigned expired=0;
        for (auto i:ordered) {
            slots.push_back(unsigned(cells[i].id&slot_mask));
            expired+=stale[i];
        }
        check(expired==sample*pct/100,"sample composition");
        std::sort(slots.begin(),slots.end());
        unsigned distinct=unsigned(std::unique(slots.begin(),slots.end())-slots.begin());
        std::fprintf(log,"HISTORY issued=%u expired=%u live=%u permanent=%u reused=%u sample_slots=%u\n",
                     total,invalidations,active,permanent,unsigned(replaced.size()),distinct);
        std::fflush(log);
    }
    void verify() const {
        check(owner==this && invalidations==total-active,"history state");
        for (unsigned i=0; i<total; ++i) {
            const auto id=cells[i].id;
            check(id && (!i || cells[i-1].id<id),"increasing ObjectID");
            void *p=lookup(id);
            check(p==cells[i].object.load() && (p==nullptr)==bool(stale[i]),"official agreement");
            if (i>=active) {
                const auto old=replaced[i-active];
                check(old<i && stale[old] && !((id^cells[old].id)&slot_mask),"slot reuse");
            }
        }
    }
    void detach() {
        for (unsigned i=0; i<total; ++i) if (!stale[i]) {
            auto *p=cells[i].object.load();
            check(p!=nullptr,"live before detach");
            release(p,token);
            check(!cells[i].object.load() && lookup(cells[i].id)==p,"explicit detach");
        }
        check(invalidations==total,"all bindings retired");
        owner=nullptr;
    }
};
} // namespace aging
