"""Remove unreachable Clang target allocation/ABI/builtin paths (LLVM 20.1.8).

Only x86/x86_64 and AArch64-family targets remain allocatable. Preserve their
full OS and environment dispatch, and shared ARM/NEON semantic/builtin code.
This is a source/dispatch specialization, not merely a driver's argument
filter. Remaining generated global target tables and generic target-specific
attribute/type functions are intentionally not removed by this patch.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re

KEEP_ARCHES = frozenset(("x86", "x86_64", "aarch64", "aarch64_be", "aarch64_32"))
KEEP_BASIC = frozenset(("AArch64", "ARM", "OSTargets", "X86"))
KEEP_CODEGEN = frozenset(("AArch64", "ARM", "X86"))
BASIC_SOURCES = """AArch64 AMDGPU ARC ARM AVR BPF CSKY DirectX Hexagon Lanai
LoongArch M68k MSP430 Mips NVPTX OSTargets PNaCl PPC RISCV SPIR Sparc SystemZ
TCE VE WebAssembly X86 XCore Xtensa""".split()
CODEGEN_SOURCES = [s for s in BASIC_SOURCES if s not in ("OSTargets", "Xtensa")]

# Exact case inventories prevent accidental editing of the wrong switch or
# silently applying this pinned-source patch to an updated upstream version.
BASIC_CASES = """default arc xcore hexagon lanai aarch64_32 aarch64 aarch64_be
arm thumb armeb thumbeb avr bpfeb bpfel msp430 mips mipsel mips64 mips64el m68k
ppc ppcle ppc64 ppc64le nvptx nvptx64 amdgcn r600 riscv32 riscv64 sparc
sparcel sparcv9 systemz tce tcele x86 x86_64 spir spir64 spirv spirv32 spirv64
wasm32 wasm64 dxil ve csky loongarch32 loongarch64 xtensa""".split()
ABI_CASES = """default m68k mips mipsel mips64 mips64el avr aarch64 aarch64_32
aarch64_be wasm32 wasm64 arm armeb thumb thumbeb ppc ppcle ppc64 ppc64le nvptx
nvptx64 msp430 riscv32 riscv64 systemz tce tcele x86 x86_64 hexagon lanai r600
amdgcn sparc sparcv9 xcore arc spir spir64 spirv32 spirv64 spirv dxil ve csky
bpfeb bpfel loongarch32 loongarch64""".split()
EMIT_CASES = """arm armeb thumb thumbeb aarch64 aarch64_32 aarch64_be bpfeb
bpfel x86 x86_64 ppc ppcle ppc64 ppc64le r600 amdgcn systemz nvptx nvptx64
wasm32 wasm64 hexagon riscv32 riscv64 spirv spirv64 default""".split()
CHECK_CASES = """default arm armeb thumb thumbeb aarch64 aarch64_32 aarch64_be
bpfeb bpfel hexagon mips mipsel mips64 mips64el spirv systemz x86 x86_64 ppc
ppcle ppc64 ppc64le amdgcn riscv32 riscv64 loongarch32 loongarch64 wasm32 wasm64
nvptx nvptx64""".split()


def require(condition: bool, info: str) -> None:
    if not condition:
        raise ValueError(info)


def one(text: str, needle: str, where: str) -> int:
    require(text.count(needle) == 1, f"{where}: expected one {needle!r}, found {text.count(needle)}")
    return text.index(needle)


def prune_switch(text: str, *, where: str, function: str, switch: str,
                 inventory: list[str], default: str | None = None) -> str:
    """Keep complete blocks (including nested OS/ABI switches) with their labels."""
    start = one(text, function, where)
    stop = text.index("\n  }\n}", start) + 1
    region = text[start:stop]
    switch_start = one(region, switch, where) + len(switch)
    labels = list(re.finditer(r"^  (?:case llvm::Triple::(?P<arch>\w+):|(?P<default>default):)", region[switch_start:], re.M))
    names = [m["arch"] or m["default"] for m in labels]
    require(names == inventory, f"{where}: unexpected architecture case inventory {names!r}")
    switch_cases = region[switch_start:]
    new_parts = [switch_cases[:labels[0].start()]]
    for index, (name, match) in enumerate(zip(names, labels)):
        end = labels[index+1].start() if index+1 < len(labels) else len(switch_cases)
        block = switch_cases[match.start():end]
        if name in KEEP_ARCHES:
            new_parts.append(block)
        elif name == "default":
            new_parts.append(default if default is not None else block)

    return text[:start] + region[:switch_start] + "".join(new_parts) + text[stop:]


def prune_list(text: str, *, where: str, pattern: str,
               inventory: list[str], keep: frozenset[str]) -> str:
    rx = re.compile(pattern, re.M)
    names = [m[1] for m in rx.finditer(text)]
    require(names == inventory, f"{where}: unexpected source/include inventory {names!r}")
    return rx.sub(lambda m: m[0] if m[1] in keep else "", text)


def apply(root: Path) -> dict:
    root = Path(root)
    changes: dict[str, str] = {}
    dropped: dict[str, list[str]] = {}

    def load(name: str) -> str:
        return (root/name).read_text(encoding="utf-8")

    def do_switch(name: str, function: str, switch: str,
                  inventory: list[str], default: str | None = None) -> str:
        t = prune_switch(load(name), where=name, function=function, switch=switch,
                         inventory=inventory, default=default)
        dropped[name] = [v for v in inventory if v not in KEEP_ARCHES and v != "default"]
        return t

    name = "clang/lib/Basic/Targets.cpp"
    basic = do_switch(name, "std::unique_ptr<TargetInfo> AllocateTarget(",
                      "  switch (Triple.getArch()) {\n", BASIC_CASES)
    changes[name] = prune_list(basic, where=name,
                               pattern=r'^#include "Targets/(\w+)\.h"\n',
                               inventory=BASIC_SOURCES, keep=KEEP_BASIC)
    # Basic::CreateTargetInfo already diagnoses a null returned AllocateTarget.
    # CodeGen's internal factory should never see an unsupported target, but do
    # not fall back to an unrelated ABI if a nonstandard caller bypasses Basic.
    name = "clang/lib/CodeGen/CodeGenModule.cpp"
    changes[name] = do_switch(
        name, "createTargetCodeGenInfo(CodeGenModule &CGM) {",
        "  switch (Triple.getArch()) {\n", ABI_CASES,
        '  default:\n    llvm::report_fatal_error("unsupported CPU in GDCC target-limited build");\n\n')
    require('#include "llvm/Support/ErrorHandling.h"' in changes[name],
            f"{name}: report_fatal_error declaration include missing")
    name = "clang/lib/CodeGen/CGBuiltin.cpp"
    changes[name] = do_switch(name, "static Value *EmitTargetArchBuiltinExpr(",
                              "  switch (Arch) {\n", EMIT_CASES)
    name = "clang/lib/Sema/SemaChecking.cpp"
    changes[name] = do_switch(
        name, "bool Sema::CheckTSBuiltinFunctionCall(",
        "  switch (TI.getTriple().getArch()) {\n", CHECK_CASES,
        "  default:\n    Diag(TheCall->getBeginLoc(), diag::err_builtin_target_unsupported)\n"
        "        << TheCall->getSourceRange();\n    return true;\n")
    require("err_builtin_target_unsupported" in load(name),
            f"{name}: existing unsupported builtin diagnostic missing")

    # CGCall has a SPIR ABI dispatch independent of the target factory.
    # Its implementation is in the excluded Targets/SPIR.cpp translation unit.
    name = "clang/lib/CodeGen/CGCall.cpp"
    cgcall = load(name)
    declaration = """namespace clang {
namespace CodeGen {
void computeSPIRKernelABIInfo(CodeGenModule &CGM, CGFunctionInfo &FI);
}
}

"""
    branch = """  if (CC == llvm::CallingConv::SPIR_KERNEL) {
    // Force target independent argument handling for the host visible
    // kernel functions.
    computeSPIRKernelABIInfo(CGM, *FI);
"""
    include = '#include "llvm/Transforms/Utils/Local.h"\n'
    for needle in (declaration, branch, include):
        one(cgcall, needle, name)
    cgcall = cgcall.replace(declaration, "", 1)
    cgcall = cgcall.replace(
        branch,
        '  if (CC == llvm::CallingConv::SPIR_KERNEL) {\n'
        '    llvm::report_fatal_error("SPIR kernels are unsupported in GDCC target-limited build");\n',
        1)
    changes[name] = cgcall.replace(
        include, '#include "llvm/Support/ErrorHandling.h"\n' + include, 1)

    # Drop the two GPU-only OpenMP attribute loops before emitting ThinLTO
    # bitcode. On COFF their references must be resolved even before unused
    # sections are discarded, and the defining NVPTX and AMDGPU TUs are gone.
    name = "clang/lib/CodeGen/CGOpenMPRuntime.cpp"
    runtime = load(name)
    gpu_attrs = (
        """  for (auto *C : D.getClausesOfKind<OMPXAttributeClause>()) {
    for (auto *A : C->getAttrs()) {
      int32_t AttrMinThreadsVal = 1, AttrMaxThreadsVal = -1;
      int32_t AttrMinBlocksVal = 1, AttrMaxBlocksVal = -1;
      if (auto *Attr = dyn_cast<CUDALaunchBoundsAttr>(A))
        CGM.handleCUDALaunchBoundsAttr(nullptr, Attr, &AttrMaxThreadsVal,
                                       &AttrMinBlocksVal, &AttrMaxBlocksVal);
      else if (auto *Attr = dyn_cast<AMDGPUFlatWorkGroupSizeAttr>(A))
        CGM.handleAMDGPUFlatWorkGroupSizeAttr(
            nullptr, Attr, /*ReqdWGS=*/nullptr, &AttrMinThreadsVal,
            &AttrMaxThreadsVal);
      else
        continue;

      Attrs.MinThreads = std::max(Attrs.MinThreads, AttrMinThreadsVal);
      if (AttrMaxThreadsVal > 0)
        MaxThreadsVal = MaxThreadsVal > 0
                            ? std::min(MaxThreadsVal, AttrMaxThreadsVal)
                            : AttrMaxThreadsVal;
      Attrs.MinTeams = std::max(Attrs.MinTeams, AttrMinBlocksVal);
      if (AttrMaxBlocksVal > 0)
        MaxTeamsVal = MaxTeamsVal > 0 ? std::min(MaxTeamsVal, AttrMaxBlocksVal)
                                      : AttrMaxBlocksVal;
    }
  }
""",
        """  for (auto *C : D.getClausesOfKind<OMPXAttributeClause>()) {
    for (auto *A : C->getAttrs()) {
      if (auto *Attr = dyn_cast<AMDGPUWavesPerEUAttr>(A))
        CGM.handleAMDGPUWavesPerEUAttr(OutlinedFn, Attr);
    }
  }
""",
    )
    for block in gpu_attrs:
        one(runtime, "\n" + block, name)
        runtime = runtime.replace("\n" + block, "", 1)
    changes[name] = runtime

    # LookupBuiltin drives lazy construction of a large RISCV intrinsic
    # definition database. Remove that independent pointer/vtable root, too:
    # no supported target can enable #pragma clang riscv intrinsic.
    name = "clang/lib/Sema/SemaLookup.cpp"
    lookup = load(name)
    rvv = """      if (RISCV().DeclareRVVBuiltins || RISCV().DeclareSiFiveVectorBuiltins) {
        if (!RISCV().IntrinsicManager)
          RISCV().IntrinsicManager = CreateRISCVIntrinsicManager(*this);

        RISCV().IntrinsicManager->InitIntrinsicList();

        if (RISCV().IntrinsicManager->CreateIntrinsicIfFound(R, II, PP))
          return true;
      }

"""
    one(lookup, rvv, name)
    changes[name] = lookup.replace(rvv, "", 1)

    # Exclude unused TargetInfo classes and CodeGen ABI factories from the
    # compiled archives as well as from the allocation switches.
    dropped_sources: dict[str, list[str]] = {}
    for name, inventory, keep in (
        ("clang/lib/Basic/CMakeLists.txt", BASIC_SOURCES, KEEP_BASIC),
        ("clang/lib/CodeGen/CMakeLists.txt", CODEGEN_SOURCES, KEEP_CODEGEN),
    ):
        changes[name] = prune_list(load(name), where=name,
                                   pattern=r'^  Targets/(\w+)\.cpp\n',
                                   inventory=inventory, keep=keep)
        dropped_sources[name] = [f"Targets/{v}.cpp" for v in inventory if v not in keep]

    # Commit only after every pinned source anchor and inventory is validated.
    for name, source in changes.items():
        with (root/name).open("w", encoding="utf-8", newline="\n") as file:
            file.write(source)
    return {
        "kept_arches": sorted(KEEP_ARCHES),
        "removed_dispatches": dropped,
        "removed_sources": dropped_sources,
        "changed_files": sorted(changes),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="Root of LLVM 20.1.8 monorepo")
    args = parser.parse_args()
    print(json.dumps(apply(args.source), indent=2))
