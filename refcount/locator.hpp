#pragma once
// Experimental Godot 4.8 editor ABI only. No symbols, addresses, disassembly,
// or patching. All allocations inspected here belong to the native engine.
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
template<class T> T read(const void *p, ptrdiff_t offset) {
    T result;
    std::memcpy(&result, static_cast<const unsigned char *>(p) + offset, sizeof(T));
    return result;
}

// core/os/memory.h and memory.cpp: DEBUG_ENABLED stores the requested size
// in the first of two uint64_t words preceding a native memnew() allocation.
// Only inspect verified official editor builds. This does NOT hold for exports.
static size_t editor_bytes(const void *p, size_t low, size_t high) {
    const auto size = read<uint64_t>(p, -16);
    if (size < low || size > high || size % sizeof(void*)) {
        std::fprintf(report, "RC_SIZE,%llu\n", (unsigned long long)size);
        require(false, "unsupported editor allocation layout");
    }
    return size_t(size);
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
static Methods methods(Bind ref, Bind unref, Bind init, Bind get) {
    const Image image;
    const std::array<Bind,4> binds{ref, unref, init, get};
    const auto bytes = editor_bytes(ref, 48, 192);
    for (auto b : binds) require(editor_bytes(b, 48, 192) == bytes, "bind size mismatch");
    for (auto b : {unref, init})
        require(read<uintptr_t>(b,0) == read<uintptr_t>(ref,0), "incompatible bool() binds");

    Methods hit{};
    unsigned count = 0;
    for (size_t slot = 8; slot + 8 <= bytes; slot += 8) {
        std::array<uintptr_t,4> addresses{};
        bool match = true;
        for (unsigned i=0; i<binds.size(); ++i) {
            auto p = read<uintptr_t>(binds[i], slot);
            if (!image.has(p)) { match=false; break; }
            for (unsigned j=0; j<i; ++j) if (addresses[j]==p) match=false;
            addresses[i]=p;
        }
        if (!match) continue;
        // Check direct, zero-adjustment member pointers. MSVC single
        // inheritance may have one word; Itanium-style ABIs have two.
#if defined(_WIN32)
        if (bytes-slot != 8 && bytes-slot != 16) continue;
#else
        if (bytes-slot != 16) continue;
#endif
        if (bytes-slot==16) for (auto b : binds)
            if (read<uintptr_t>(b,slot+8) != 0) match=false;
        if (!match) continue;
        hit = {reinterpret_cast<Method>(addresses[0]), reinterpret_cast<Method>(addresses[1]),
               reinterpret_cast<int(*)(Obj)>(addresses[3]), slot, image.base};
        ++count;
    }
    require(count==1, "expected exactly one shared member pointer position");
    return hit;
}

// Observe two independently owned, fresh, plain RefCounteds through public
// ptrcall only. Compare both objects at every step to rule out unrelated
// counters. Do not probe by writing to candidate fields.
template<class Ops>
size_t counter_offset(const Ops &ops, Obj a, Obj b) {
    const size_t bytes = editor_bytes(a, 64, 2048);
    require(editor_bytes(b, 64, 2048)==bytes && a!=b, "invalid probe objects");
    std::vector<size_t> possible;
    for (size_t off=0; off+4<=bytes; off+=alignof(Counter)) possible.push_back(off);
    auto observe = [&](uint32_t ca, uint32_t cb) {
        require(ops.value(a)==ca && ops.value(b)==cb, "ptrcall trace mismatch");
        possible.erase(std::remove_if(possible.begin(), possible.end(), [&](size_t off) {
            return read<uint32_t>(a,off)!=ca || read<uint32_t>(b,off)!=cb;
        }), possible.end());
    };
    observe(1,1);
    require(ops.api(ops.ref,a), "retain a"); observe(2,1);
    require(ops.api(ops.ref,b), "retain b"); observe(2,2);
    require(ops.api(ops.ref,b), "retain b twice"); observe(2,3);
    require(!ops.api(ops.unref,a), "release a"); observe(1,3);
    require(!ops.api(ops.unref,b), "release b"); observe(1,2);
    require(!ops.api(ops.unref,b), "release b twice"); observe(1,1);
    require(possible.size()==1, "reference counter not uniquely identified");
    return possible.front();
}
} // namespace locator
