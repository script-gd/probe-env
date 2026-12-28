#pragma once
// Official Godot 4.8 64-bit ABI experiment, no allocator or symbol access.
#include <array>
#include <cstdlib>
#include <limits>
#if defined(_WIN32)
#include <windows.h>
#define EXPORT_API __declspec(dllexport)
#define NOINLINE __declspec(noinline)
#else
#define EXPORT_API __attribute__((visibility("default")))
#define NOINLINE __attribute__((noinline))
#if defined(__APPLE__)
#include <mach-o/dyld.h>
#include <mach-o/getsect.h>
#else
#include <link.h>
#endif
#endif

static FILE *report;
static void require(bool condition, const char *reason) {
    if (!condition) {
        std::fprintf(report, "RC_REJECT,%s\n", reason);
        std::fflush(report);
        std::abort(); // refuse to report ptrcall timings as private fast paths
    }
}

namespace locator {
static_assert(sizeof(void*) == 8 && sizeof(Counter) == 4 && Counter::is_always_lock_free);
template<class T> T read(const void *p, size_t offset) {
    T result;
    std::memcpy(&result, static_cast<const unsigned char *>(p) + offset, sizeof(T));
    return result;
}

// Vector<T> has an empty proxy with alignment padding and a COW pointer.
// The extra argument-name vector is absent in the release base class.
struct VectorLayout {uintptr_t proxy, cow;};
struct CommonBind {
    uintptr_t vtable;
    int32_t method_id;
    uint32_t flags;
    uintptr_t name, instance_class;
    VectorLayout defaults;
    int32_t default_count, argument_count;
    uint8_t traits[4];
    uintptr_t argument_types;
};
constexpr size_t member_slot(bool release) {
    return sizeof(CommonBind) + (release ? 0 : sizeof(VectorLayout));
}

struct Image {
    uintptr_t base = 0;
    std::vector<std::pair<uintptr_t,uintptr_t>> ranges;
    void add(uintptr_t begin, size_t size) { ranges.emplace_back(begin, begin + size); }
    bool has(uintptr_t p) const {
        for (const auto &r : ranges) if (p >= r.first && p < r.second) return true;
        return false;
    }
    Image() {
#if defined(_WIN32)
        base = reinterpret_cast<uintptr_t>(GetModuleHandleW(nullptr));
        const auto *dos = reinterpret_cast<const IMAGE_DOS_HEADER*>(base);
        const auto *nt = reinterpret_cast<const IMAGE_NT_HEADERS64*>(base + dos->e_lfanew);
        const auto *section = IMAGE_FIRST_SECTION(nt);
        for (unsigned i = 0; i < nt->FileHeader.NumberOfSections; ++i)
            if (section[i].Characteristics & IMAGE_SCN_MEM_EXECUTE)
                add(base + section[i].VirtualAddress, section[i].Misc.VirtualSize);
#elif defined(__APPLE__)
        const auto *mh = reinterpret_cast<const mach_header_64*>(_dyld_get_image_header(0));
        base = reinterpret_cast<uintptr_t>(mh);
        unsigned long bytes = 0;
        auto *code = getsectiondata(mh, "__TEXT", "__text", &bytes);
        if (code) add(reinterpret_cast<uintptr_t>(code), bytes);
#else
        dl_iterate_phdr([](dl_phdr_info *info, size_t, void *user) -> int {
            auto &image = *static_cast<Image*>(user);
            image.base = info->dlpi_addr;
            for (unsigned i = 0; i < info->dlpi_phnum; ++i) {
                const auto &ph = info->dlpi_phdr[i];
                if (ph.p_type == PT_LOAD && (ph.p_flags & PF_X))
                    image.add(image.base + ph.p_vaddr, ph.p_memsz);
            }
            return 1; // first ELF object is the executable
        }, this);
#endif
        require(!ranges.empty(), "no executable ranges for engine");
    }
};

struct Methods {
    Method ref, unref;
    int (*get)(Obj);
    size_t slot;
    uintptr_t base;
};

// The three bool() MethodBindTRs and int() const MethodBindTRC have the
// same base layout and a nonvirtual member pointer (method_bind_common.h).
static Methods methods(Bind ref, Bind unref, Bind init, Bind get, bool release) {
    const Image image;
    const std::array<Bind,4> binds{ref, unref, init, get};
    for (auto b : {unref, init})
        require(read<uintptr_t>(b,0) == read<uintptr_t>(ref,0), "incompatible bool() binds");
    const size_t slot = member_slot(release);
    std::array<uintptr_t,4> addresses{};
    for (unsigned i=0; i<binds.size(); ++i) {
        auto p = read<uintptr_t>(binds[i], slot);
        require(image.has(p), "method target outside main executable");
        for (unsigned j=0; j<i; ++j) require(addresses[j]!=p,"duplicate method target");
        // Official Godot 4.8 x86_64/arm64 two-word member pointers.
        require(read<uintptr_t>(binds[i],slot+sizeof(uintptr_t))==0, "unexpected this adjustment");
        addresses[i]=p;
    }
    return {reinterpret_cast<Method>(addresses[0]), reinterpret_cast<Method>(addresses[1]),
            reinterpret_cast<int(*)(Obj)>(addresses[3]), slot, image.base};
}

// Theme : Resource : RefCounted. Nine inline HashMaps, each containing
// four pointers and two 32-bit integers, give a lower bound on sizeof(Theme).
// Never scan this window on plain RefCounted objects.
static constexpr size_t window = 9 * (4*sizeof(void*) + 2*sizeof(uint32_t));
struct Layout {size_t rc, pending;};
struct Observations {
    Obj a,b;
    std::vector<size_t> rc,pending;
    unsigned plus=0, minus=0;
    Observations(Obj x,Obj y):a(x),b(y) {
        require(a && b && a!=b,"invalid probe objects");
        for(size_t off=0;off+4<=window;off+=alignof(Counter)) rc.push_back(off);
        pending=rc;
    }
    static void filter(std::vector<size_t>& fields,Obj o,uint32_t expected) {
        fields.erase(std::remove_if(fields.begin(),fields.end(),[&](size_t off){
            return read<uint32_t>(o,off)!=expected;
        }),fields.end());
    }
    void observe(uint32_t ca,uint32_t cb) {
        filter(rc,a,ca); filter(rc,b,cb);
        filter(pending,a,0); filter(pending,b,0);
    }
    // No re-entry or candidate writes while the engine holds its binding lock.
    void callback(Obj self,bool add) {
        require(self==a || self==b,"wrong observer");
        ++(add ? plus : minus);
        filter(pending,self,add?0:1);
        filter(pending,self==a?b:a,0);
    }
    Layout finish() const {
        require(plus==2 && minus==2,"missing binding trace");
        require(rc.size()==1,"reference counter not uniquely identified");
        require(pending.size()==1,"in-flight counter not uniquely identified");
        require(pending[0]==rc[0]+2*sizeof(Counter),"unexpected RefCounted layout");
        return {rc[0],pending[0]};
    }
};
static Observations *observing=nullptr;
template<class Ops>
Layout counter_offsets(const Ops &ops, Obj a,Obj b) {
    Observations state(a,b);
    observing=&state;
    auto observe = [&](uint32_t ca,uint32_t cb) {
        require(ops.value(a)==ca && ops.value(b)==cb,"ptrcall trace mismatch");
        state.observe(ca,cb);
    };
    observe(1,1);
    require(ops.api(ops.ref,a), "retain a"); observe(2,1);
    require(ops.api(ops.ref,b), "retain b"); observe(2,2);
    require(ops.api(ops.ref,b), "retain b twice"); observe(2,3);
    require(!ops.api(ops.unref,a), "release a"); observe(1,3);
    require(!ops.api(ops.unref,b), "release b"); observe(1,2);
    require(!ops.api(ops.unref,b), "release b twice"); observe(1,1);
    observing=nullptr;
    return state.finish();
}
} // namespace locator
