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

struct Allocation {
    uint64_t size = 96;
    uint64_t ignored = 0;
    uint32_t fields[24] = {1};
};
static_assert(offsetof(Allocation,fields) == 16);

struct PublicOps {
    bool ref = true, unref = false, duplicate = false;
    int index = 14;
    uint32_t value(Obj p) const { return static_cast<uint32_t*>(p)[index]; }
    bool api(bool add, Obj p) const {
        auto *w = static_cast<uint32_t*>(p);
        w[index] += add ? 1 : -1;
        if (duplicate) w[18] = w[index];
        return add;
    }
};
int main(int argc, char **argv) {
    if (argc != 2) return 2;
    report = stderr;
    Allocation a, b;
    PublicOps ops;
    a.fields[ops.index] = b.fields[ops.index] = 1;
    a.fields[18] = b.fields[18] = 1;
    if (!std::strcmp(argv[1],"duplicate")) ops.duplicate = true;
    if (!std::strcmp(argv[1],"invalid-size")) b.size = 32;
    if (!std::strcmp(argv[1],"unequal-size")) b.size = 88;
    if (!std::strcmp(argv[1],"no-method")) {
        Allocation c,d;
        locator::methods(a.fields,b.fields,c.fields,d.fields);
        return 1;
    }
    size_t offset = locator::counter_offset(ops, a.fields, b.fields);
    if (offset != sizeof(uint32_t)*ops.index) return 1;
    if (ops.value(a.fields)!=1 || ops.value(b.fields)!=1) return 1;
    return 0;
}
