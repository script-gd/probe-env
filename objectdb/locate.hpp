#pragma once
// Reviewed native editor profiles. No symbol service or engine modification.
// The archive SHA-256 is verified by driver.py. Check entry, code shape and
// resolved addresses independently before *any* access to the engine lock.
#include <cstdint>
#include <cstring>
#include <cstdio>
#include <cstdlib>
#if defined(_WIN32)
#include <windows.h>
#else
#include <dlfcn.h>
#endif
#include "gdextension_interface.h"
using U = std::uintptr_t;
using ID = GDObjectInstanceID;
using Lookup = GDExtensionInterfaceObjectGetInstanceFromId;
using Byte = unsigned char;
static_assert(sizeof(U)==8 && sizeof(ID)==8);
[[noreturn]] inline void fail(const char *why) {
    std::fprintf(stderr,"BENCH_FAIL %s\n",why);
    if(auto *f=std::fopen("results/error.txt","w")) {
        std::fprintf(f,"%s\n",why);
        std::fclose(f);
    }
    std::fflush(nullptr);
    std::_Exit(11);
}
template<typename T> inline T read_at(U addr) {
    T value;
    std::memcpy(&value,reinterpret_cast<const void *>(addr),sizeof value);
    return value;
}
struct DB { U capacity, table; Byte *lock; };
struct Target { U pc, base; DB db; };
struct Profile { U pc, cap, tab, spin, bytes; std::uint64_t hash; };
enum class Image { LinuxX, WinX, MacX, LinuxA, WinA, MacA };
constexpr Profile profiles[] = {
    {0x527fca0,0x847c640,0x847c5f0,0x847c600,0xb3,0x2209f9e4c2aef6e0ull},
    {0x3bc4700,0x9939ff0,0x9939fe8,0x993a000,0x80,0xe9532ed2cfafaa29ull},
    {0x64cf290,0x90df10c,0x90df110,0x90df0c8,0x81,0xd33dfd08b5550ca0ull},
    {0x49b7210,0x7a44448,0x7a44550,0x7a44450,0x90,0xa8b046c9099d4800ull},
    {0x4d26ed0,0xa1322d8,0xa1322c8,0xa1322dc,0x90,0xb1f64ff2574c236full},
    {0x50bc980,0x7bce74c,0x7bce750,0x7bce648,0x90,0x3b45135c67323061ull}
};
#if defined(__aarch64__) || defined(__arm64__) || defined(_M_ARM64)
# if defined(__APPLE__)
constexpr Image current=Image::MacA;
# elif defined(_WIN32)
constexpr Image current=Image::WinA;
# else
constexpr Image current=Image::LinuxA;
# endif
#elif defined(__x86_64__) || defined(_M_X64)
# if defined(__APPLE__)
constexpr Image current=Image::MacX;
# elif defined(_WIN32)
constexpr Image current=Image::WinX;
# else
constexpr Image current=Image::LinuxX;
# endif
#else
#error Unsupported platform
#endif

// Decode AArch64 page producers and their consumers. An instruction between
// them need not be a NOP. Linux materializes the lock before the capacity
// comparison and calls a separate atomic helper. Do not assume lexical order.
struct Locations { U cap=0,tab=0,spin=0; };
inline Locations pages(U pc) {
    Locations loc{};
    for(unsigned i=0;i<=0x60;i+=4) {
        const auto adrp=read_at<std::uint32_t>(pc+i);
        if ((adrp&0x9f000000)!=0x90000000) continue;
        const unsigned reg=adrp&31;
        const unsigned imm=(((adrp>>5)&0x7ffff)<<2)|((adrp>>29)&3);
        const auto pages_delta=std::int64_t(imm^0x100000)-0x100000;
        U page=((pc+i)&~U(4095))+U(pages_delta*4096);
        for(unsigned j=i+4;j<=i+8;j+=4) {
            const auto op=read_at<std::uint32_t>(pc+j);
            if(((op>>5)&31)!=reg) continue;
            const unsigned u12=(op>>10)&4095;
            U *dst=nullptr;
            U value=0;
            switch(op&0xffc00000) {
                case 0xb9400000: dst=&loc.cap; value=page+u12*4; break; // LDR W
                case 0xf9400000: dst=&loc.tab; value=page+u12*8; break; // LDR X
                case 0x91000000: dst=&loc.spin;value=page+u12; break;   // ADD X
                default: continue;
            }
            if(*dst && *dst!=value) fail("ambiguous ARM64 reference");
            *dst=value;
            break;
        }
        if(loc.cap && loc.tab && loc.spin) break;
    }
    return loc;
}
inline Locations resolve(Image image,U pc,U base) {
    const Profile &p=profiles[static_cast<unsigned>(image)];
    if(pc-base!=p.pc) fail("unrecognized entry RVA");
    std::uint64_t h=14695981039346656037ull;
    for(U i=0;i<p.bytes;++i) h=(h^read_at<Byte>(pc+i))*1099511628211ull;
    if(h!=p.hash) fail("unrecognized entry code");
    auto rip=[pc](unsigned start,unsigned displacement=3,unsigned size=7) {
        return pc+start+size+U(std::intptr_t(read_at<std::int32_t>(pc+start+displacement)));
    };
    Locations l{};
    if(image==Image::LinuxX) {
        l={rip(0x11,2,6),rip(0x3e),rip(0x20,4,8)};
        if(l.spin!=rip(0x54,2) || l.spin!=rip(0x66) || l.spin!=rip(0xaa,2))
            fail("ELF acquire and releases differ");
    } else if(image==Image::MacX) {
        l={rip(0x10),rip(0x2e),rip(0x1b)};
        if(l.spin!=rip(0x52)||l.spin!=rip(0x71)) fail("Mach-O lock references differ");
    } else if(image==Image::WinX) {
        // Relocated .rdata references point to the globals, not directly to slots.
        const U a=rip(4),b=rip(0x32),c=rip(0x17);
        if(a-base!=0x8a8b060 || b-base!=0x8a8b050 || c-base!=0x8a8b070)
            fail("PE indirection changed");
        l={read_at<U>(a),read_at<U>(b),read_at<U>(c)};
    } else {
        l=pages(pc);
    }
    if(l.cap-base!=p.cap || l.tab-base!=p.tab || l.spin-base!=p.spin)
        fail("data RVAs do not match the reviewed object database");
    return l;
}
inline Target locate(Lookup fn) {
    U pc=reinterpret_cast<U>(fn);
#if defined(_WIN32)
    U base=reinterpret_cast<U>(GetModuleHandleW(nullptr));
#else
    Dl_info info{};
    if(!dladdr(reinterpret_cast<void*>(pc),&info)) fail("dladdr");
    U base=reinterpret_cast<U>(info.dli_fbase);
#endif
    Locations l=resolve(current,pc,base);
    return {pc,base,{l.cap,l.tab,reinterpret_cast<Byte*>(l.spin)}};
}
