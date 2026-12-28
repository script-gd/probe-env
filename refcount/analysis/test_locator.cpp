// Standalone fixtures for the discovery checks, without Godot.
// Run this test executable in a subprocess: intentional rejections call abort().
#include <algorithm>
#include <atomic>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <vector>
using Obj = void*;
using Bind = const void*;
using Method = bool(*)(Obj);
using Counter = std::atomic<uint32_t>;
#include "../locator.hpp"

struct Fields { uint32_t words[locator::window/sizeof(uint32_t)]{}; };
static_assert(sizeof(Fields)==locator::window && offsetof(Fields,words)==0);
static_assert(locator::member_slot(false)==88 && locator::member_slot(true)==72);
struct PublicOps {
    bool ref=true, unref=false;
    bool duplicate=false, mirror_pending=false, omit=false;
    size_t rc=14, pending=16;
    uint32_t value(Obj p) const { return static_cast<uint32_t*>(p)[rc]; }
    bool api(bool add,Obj p) const {
        auto *w=static_cast<uint32_t*>(p);
        auto n=add ? ++w[rc] : --w[rc];
        if(duplicate) w[18]=n;
        if(!add) w[pending]=1;
        if(mirror_pending) w[20]=w[pending];
        if(!omit && n<=(add?2u:1u)) locator::observing->callback(p,add);
        w[pending]=w[20]=0;
        return add;
    }
};
int main(int argc,char **argv) {
    if(argc!=2) return 2;
    report=stderr;
    Fields a,b;
    PublicOps ops;
    auto mode=[&](const char *s){return std::strcmp(s,argv[1])==0;};
    if(mode("invalid-target")) {
        Fields c,d;
        locator::methods(a.words,b.words,c.words,d.words,true);
        return 1;
    }
    if(mode("boundary")) {ops.rc=87;ops.pending=89;}
    if(mode("shifted")) ops.pending=17;
    ops.duplicate=mode("duplicate");
    ops.mirror_pending=mode("duplicate-pending");
    ops.omit=mode("no-callback");
    for(auto *f:{&a,&b}) f->words[ops.rc]=f->words[18]=1;
    auto result=locator::counter_offsets(ops,a.words,mode("same-object")?a.words:b.words);
    return !(result.rc==ops.rc*4 && result.pending==ops.pending*4 &&
             ops.value(a.words)==1 && ops.value(b.words)==1);
}
