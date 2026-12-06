#!/usr/bin/env python3
"""Specialize Clang 20.1.8 for CPU-only C/C23 (CUDA/HIP/SYCL/HLSL).

Use constant reads of language flags in parser, Sema, AST, frontend and
CodeGen, preserving LangOptions layout and option marshalling; eliminate
specific unconditional roots from shared paths and reject unsupported
attributes/builtins rather than replacing shared code with stubs.

The Java/JNI boundary must independently reject non-C and offload requests.
This patch intentionally leaves Sema helper constructors, generic AST
representations and tables in place until link-map/CI evidence justifies
further pruning. No assumption is made that every name containing a GPU
language disappears from the final binary.
"""
from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path

from patch_util import inject_helper, once, read_specialize


HELPER = "gdccOffloadDisabled"
FIELDS = (
    "CUDA", "HIP", "CUDAIsDevice", "CUDAAllowVariadicFunctions",
    "CUDAHostDeviceConstexpr", "GPUDeviceApproxTranscendentals",
    "GPURelocatableDeviceCode", "OffloadImplicitHostDeviceTemplates",
    "GPUAllowDeviceInit", "GPUDeferDiag", "GPUExcludeWrongSideOverloads",
    "OffloadingNewDriver", "OffloadViaLLVM", "SYCLIsDevice", "SYCLIsHost",
    "HIPUseNewLaunchAPI", "OffloadUniformBlock", "HIPStdPar",
    "HIPStdParInterposeAlloc", "HLSL",
)

SCOPES = (
    "lib/Parse", "lib/Sema", "lib/AST", "lib/Lex", "lib/CodeGen",
    "lib/Frontend", "include/clang/Sema", "include/clang/AST",
    "include/clang/Lex", "include/clang/Parse",
)

# Audited receiver names for these fields in these directories in 20.1.8.
# In particular, L (SemaInit.cpp) and LO (CGException.cpp) are LangOptions
# references, not other objects with fields named CUDA or HLSL.
RECEIVERS = ("getLangOpts()", "LangOpts", "Opts", "L", "Lang",
             "LangOpt", "LO")

DISABLED = "LangOptionsBase::gdccOffloadDisabled()"


def apply(root: Path) -> dict:
    clang = root / "clang"
    changes: dict[Path, str] = {}

    def read(relative: str) -> str:
        p = clang / relative
        if not p.is_file():
            raise ValueError(f"missing LLVM 20.1.8 source: {p}")
        return changes.get(p, p.read_text(encoding="utf-8"))

    def write(relative: str, text: str) -> None:
        changes[clang / relative] = text

    def replace(relative: str, old: str, new: str) -> None:
        write(relative, once(read(relative), old, new, relative))

    h = "include/clang/Basic/LangOptions.h"
    write(h, inject_helper(read(h), HELPER,
                          "  enum GCMode { NonGC, GCOnly, HybridGC };\n"))

    # Do not specialize CompilerInvocation's parser/serialization paths;
    # they must retain the ability to recognize unsupported modes so the
    # JNI API can reject them before invoking the frontend.
    counts: Counter[str] = Counter()
    count_files = 0
    for directory in SCOPES:
        base = clang / directory
        for p in sorted(base.rglob("*")):
            if p.suffix not in (".cpp", ".h", ".inc") or not p.is_file():
                continue
            if p.name == "CompilerInvocation.cpp":
                continue
            old = changes.get(p, p.read_text(encoding="utf-8"))
            new, hit, skipped = read_specialize(old, FIELDS, HELPER, RECEIVERS,
                                                 path=p.relative_to(clang))
            if skipped:
                raise ValueError(f"unexpected offload flag write/address context: {skipped}")
            if hit:
                changes[p] = new
                counts.update(hit)
                count_files += 1
    # Counts verified against pristine tag. Other C-only patches can remove
    # entire dispatch blocks subsequently, so apply this before them.
    if sum(counts.values()) != 469 or count_files != 77:
        raise ValueError(
            f"offload language-flag anchor mismatch: {sum(counts.values())} reads in "
            f"{count_files} files (expected 469/77): {dict(counts)}"
        )

    # Remove CUDA target-context work performed even when parsing ordinary C
    # variable definitions. The rest of initializer parsing is unchanged.
    replace("lib/Parse/ParseDecl.cpp",
            "  SemaCUDA::CUDATargetContextRAII X(Actions.CUDA(),\n"
            "                                    SemaCUDA::CTCK_InitGlobalVar, ThisDecl);\n",
            "  // GDCC C-only: no CUDA device/host initializer context.\n")
    # C declarator and calling-convention processing needs the host target,
    # not CUDA's dynamic attribute classification. Keep all regular C ABI
    # attributes and CheckCallingConvAttr unchanged.
    for prefix in ("SemaRef", "S"):
        p = "lib/Sema/SemaType.cpp"
        old = f"{prefix}.CUDA().IdentifyTarget(D.getAttributes())"
        t = read(p)
        expected = 1 if prefix == "SemaRef" else 2
        if t.count(old) != expected:
            raise ValueError(f"{p}: expected {expected} {old}")
        write(p, t.replace(old, "CUDAFunctionTarget::Host"))
    replace("lib/Sema/SemaDeclAttr.cpp",
            "S.CUDA().IdentifyTarget(dyn_cast<FunctionDecl>(D))",
            "CUDAFunctionTarget::Host")

    # Unconditional invocation on every complete C variable declaration.
    # Upstream MaybeAddConstantAttr itself requires CUDAIsDevice.
    replace("lib/Sema/SemaDecl.cpp",
            "  CUDA().MaybeAddConstantAttr(var);\n",
            "  // GDCC C-only: a host variable cannot have CUDA constant storage.\n")

    # Disable CUDA's explicit kernel-call parser alternative without touching
    # the ordinary C function-call argument/parser implementation.
    p = "lib/Parse/ParseExpr.cpp"
    replace(p, "    case tok::l_paren:         // p-e: p-e '(' argument-expression-list[opt] ')'\n"
               "    case tok::lesslessless: {  // p-e: p-e '<<<' argument-expression-list '>>>'\n"
               "                               //   '(' argument-expression-list[opt] ')'\n",
            "    case tok::l_paren: {       // p-e: p-e '(' argument-expression-list[opt] ')'\n"
            "      // GDCC C-only: CUDA kernel-launch syntax is not accepted.\n")
    replace(p, "      if (OpKind == tok::lesslessless) {\n",
            f"      if ({DISABLED}) {{\n")
    replace(p,
            "  case tok::kw___builtin_sycl_unique_stable_name:\n"
            "    Res = ParseSYCLUniqueStableNameExpression();\n"
            "    break;\n",
            "  case tok::kw___builtin_sycl_unique_stable_name:\n"
            "    Diag(Tok, diag::err_expected_expression);\n"
            "    ConsumeToken();\n"
            "    return ExprError();\n")
    replace("lib/Parse/ParseDecl.cpp",
            "  case tok::kw_cbuffer:\n"
            "  case tok::kw_tbuffer:\n"
            "    SingleDecl = ParseHLSLBuffer(DeclEnd);\n"
            "    break;\n",
            "  // GDCC C-only: HLSL buffer declarations are not supported.\n")

    # Attribute dispatch is not always guarded by language mode. Reject
    # offload-specific cases using the existing C-mode diagnostic and remove
    # calls into these handlers. Do *not* change general attribute parsing
    # (C23 attributes, vector/atomic/access attributes, calling conventions).
    p = "lib/Sema/SemaDeclAttr.cpp"
    decl_handlers = {
        "CUDAConstant": "handleConstantAttr(S, D, AL);",
        "CUDAGlobal": "handleGlobalAttr(S, D, AL);",
        "CUDADevice": "handleDeviceAttr(S, D, AL);",
        "CUDAGridConstant": "handleGridConstantAttr(S, D, AL);",
        "HIPManaged": "handleManagedAttr(S, D, AL);",
        "CUDALaunchBounds": "handleLaunchBoundsAttr(S, D, AL);",
        "CUDAShared": "handleSharedAttr(S, D, AL);",
        "SYCLKernel": "S.SYCL().handleKernelAttr(D, AL);",
        "SYCLKernelEntryPoint": "S.SYCL().handleKernelEntryPointAttr(D, AL);",
        "SYCLSpecialClass": "handleSimpleAttribute<SYCLSpecialClassAttr>(S, D, AL);",
        "HLSLNumThreads": "S.HLSL().handleNumThreadsAttr(D, AL);",
        "HLSLWaveSize": "S.HLSL().handleWaveSizeAttr(D, AL);",
        "HLSLSV_GroupThreadID": "S.HLSL().handleSV_GroupThreadIDAttr(D, AL);",
        "HLSLSV_GroupID": "S.HLSL().handleSV_GroupIDAttr(D, AL);",
        "HLSLSV_GroupIndex": "handleSimpleAttribute<HLSLSV_GroupIndexAttr>(S, D, AL);",
        "HLSLGroupSharedAddressSpace": "handleSimpleAttribute<HLSLGroupSharedAddressSpaceAttr>(S, D, AL);",
        "HLSLSV_DispatchThreadID": "S.HLSL().handleSV_DispatchThreadIDAttr(D, AL);",
        "HLSLPackOffset": "S.HLSL().handlePackOffsetAttr(D, AL);",
        "HLSLShader": "S.HLSL().handleShaderAttr(D, AL);",
        "HLSLResourceBinding": "S.HLSL().handleResourceBindingAttr(D, AL);",
        "HLSLParamModifier": "S.HLSL().handleParamModifierAttr(D, AL);",
    }
    # Check before generated feature validation, which may otherwise ignore
    # a recognized offload attribute rather than fail in C mode.
    # CUDAHost and CUDAInvalidTarget are declared by upstream SemaCUDA's
    # ParsedAttr switch but normally processed by generated handlers.
    precheck = ("  switch (AL.getKind()) {\n" +
                "".join(f"  case ParsedAttr::AT_{a}:\n" for a in
                        (*decl_handlers, "CUDAHost", "CUDAInvalidTarget", "NVPTXKernel")) +
                "    S.Diag(AL.getLoc(), diag::err_attribute_not_supported_in_lang) << AL << 0;\n"
                "    return;\n"
                "  default:\n"
                "    break;\n"
                "  }\n\n")
    replace(p,
            "                     const Sema::ProcessDeclAttributeOptions &Options) {\n"
            "  if (AL.isInvalid() || AL.getKind() == ParsedAttr::IgnoredAttribute)\n"
            "    return;\n\n",
            "                     const Sema::ProcessDeclAttributeOptions &Options) {\n"
            "  if (AL.isInvalid() || AL.getKind() == ParsedAttr::IgnoredAttribute)\n"
            "    return;\n\n" + precheck)
    for attr, body in decl_handlers.items():
        label = f"  case ParsedAttr::AT_{attr}:\n"
        reject = "    S.Diag(AL.getLoc(), diag::err_attribute_not_supported_in_lang) << AL << 0;\n"
        replace(p, label + f"    {body}\n    break;\n",
                label + reject + "    break;\n")

    # HLSL resource attributes can also be processed as type attributes.
    # Remove only HLSL labels from mixed groups: normal address_space remains.
    p = "lib/Sema/SemaType.cpp"
    replace(p, "    case ParsedAttr::AT_HLSLGroupSharedAddressSpace:\n"
               "    case ParsedAttr::AT_AddressSpace:\n",
            "    case ParsedAttr::AT_AddressSpace:\n")
    type_reject = (
        "      state.getSema().Diag(attr.getLoc(), diag::err_attribute_not_supported_in_lang)\n"
        "          << attr << 0;\n"
        "      attr.setInvalid();\n"
        "      attr.setUsedAsTypeAttr();\n"
        "      break;\n"
    )
    replace(p,
            "    case ParsedAttr::AT_HLSLParamModifier: {\n"
            "      HandleHLSLParamModifierAttr(state, type, attr, state.getSema());\n"
            "      attr.setUsedAsTypeAttr();\n"
            "      break;\n"
            "    }\n",
            "    case ParsedAttr::AT_HLSLGroupSharedAddressSpace:\n"
            "    case ParsedAttr::AT_HLSLParamModifier:\n" + type_reject)
    replace(p,
            "    case ParsedAttr::AT_HLSLContainedType: {\n"
            "      // Only collect HLSL resource type attributes that are in\n"
            "      // decl-specifier-seq; do not collect attributes on declarations or those\n"
            "      // that get to slide after declaration name.\n"
            "      if (TAL == TAL_DeclSpec &&\n"
            "          state.getSema().HLSL().handleResourceTypeAttr(type, attr))\n"
            "        attr.setUsedAsTypeAttr();\n"
            "      break;\n"
            "    }\n",
            "    case ParsedAttr::AT_HLSLContainedType:\n" + type_reject)
    replace("lib/Sema/SemaStmtAttr.cpp",
            "  case ParsedAttr::AT_HLSLLoopHint:\n"
            "    return handleHLSLLoopHintAttr(S, St, A, Range);\n"
            "  case ParsedAttr::AT_HLSLControlFlowHint:\n"
            "    return handleHLSLControlFlowHint(S, St, A, Range);\n",
            "  case ParsedAttr::AT_HLSLLoopHint:\n"
            "  case ParsedAttr::AT_HLSLControlFlowHint:\n"
            "    S.Diag(A.getLoc(), diag::err_attribute_not_supported_in_lang) << A << 0;\n"
            "    return nullptr;\n")
    # Gate the remaining device-language Sema callbacks in shared paths.
    p = "lib/Sema/SemaDecl.cpp"
    replace(p,
            "  if (NewFD->hasAttr<SYCLKernelEntryPointAttr>())\n",
            f"  if ({DISABLED} && NewFD->hasAttr<SYCLKernelEntryPointAttr>())\n")
    replace(p,
            "  if (FD && !FD->isInvalidDecl() && FD->hasAttr<SYCLKernelEntryPointAttr>()) {\n",
            f"  if ({DISABLED} && FD && !FD->isInvalidDecl() &&\n"
            "      FD->hasAttr<SYCLKernelEntryPointAttr>()) {\n")
    # HLSL specific attrs cannot be present on a valid C declaration.
    for ty in ("HLSLNumThreadsAttr", "HLSLWaveSizeAttr", "HLSLShaderAttr"):
        # C++17 init statement + constant false guard keeps types in scope
        # but cuts their handler edges from MergeDeclAttributes.
        var = {"HLSLNumThreadsAttr": "NT", "HLSLWaveSizeAttr": "WS",
               "HLSLShaderAttr": "SA"}[ty]
        replace(p, f"else if (const auto *{var} = dyn_cast<{ty}>(Attr))",
                f"else if (const auto *{var} = dyn_cast<{ty}>(Attr);\n"
                f"           {DISABLED} && {var})")
    replace("lib/Sema/SemaExpr.cpp",
            "      if ((Proto->getExtParameterInfo(i).getABI() == ParameterABI::HLSLOut ||\n"
            "           Proto->getExtParameterInfo(i).getABI() == ParameterABI::HLSLInOut)) {\n",
            f"      if ({DISABLED} &&\n"
            "          (Proto->getExtParameterInfo(i).getABI() == ParameterABI::HLSLOut ||\n"
            "           Proto->getExtParameterInfo(i).getABI() == ParameterABI::HLSLInOut)) {\n")
    replace("lib/Sema/SemaType.cpp",
            "  if (state.didParseHLSLParamMod() && !T->isConstantArrayType())\n",
            f"  if ({DISABLED} && state.didParseHLSLParamMod() && !T->isConstantArrayType())\n")

    # The runtime factories are now unreachable because the flags in the
    # CodeGenModule constructor fold to zero. Further remove unconditional
    # AST/builtin dispatch into GPU runtime code. Existing shared codegen
    # error handling is used if unexpected GPU AST nodes ever arrive.
    replace("lib/CodeGen/CGExpr.cpp",
            "  if (const auto *CE = dyn_cast<CUDAKernelCallExpr>(E))\n"
            "    return EmitCUDAKernelCallExpr(CE, ReturnValue, CallOrInvoke);\n",
            "  if (isa<CUDAKernelCallExpr>(E)) {\n"
            "    ErrorUnsupported(E, \"CUDA kernel call\");\n"
            "    return GetUndefRValue(E->getType());\n"
            "  }\n")
    replace("lib/CodeGen/CGBuiltin.cpp",
            "  case Builtin::BI__builtin_get_device_side_mangled_name: {\n"
            "    auto Name = CGM.getCUDARuntime().getDeviceSideName(\n"
            "        cast<DeclRefExpr>(E->getArg(0)->IgnoreImpCasts())->getDecl());\n"
            "    auto Str = CGM.GetAddrOfConstantCString(Name, \"\");\n"
            "    return RValue::get(Str.getPointer());\n"
            "  }\n",
            "  case Builtin::BI__builtin_get_device_side_mangled_name:\n"
            "    ErrorUnsupported(E, \"CUDA/HIP builtin\");\n"
            "    return GetUndefRValue(E->getType());\n")
    replace("lib/CodeGen/CGBuiltin.cpp",
            "  // EmitHLSLBuiltinExpr will check getLangOpts().HLSL\n"
            "  if (Value *V = EmitHLSLBuiltinExpr(BuiltinID, E, ReturnValue)) {\n"
            "    switch (EvalKind) {\n"
            "    case TEK_Scalar:\n"
            "      if (V->getType()->isVoidTy())\n"
            "        return RValue::get(nullptr);\n"
            "      return RValue::get(V);\n"
            "    case TEK_Aggregate:\n"
            "      return RValue::getAggregate(ReturnValue.getAddress(),\n"
            "                                  ReturnValue.isVolatile());\n"
            "    case TEK_Complex:\n"
            "      llvm_unreachable(\"No current hlsl builtin returns complex\");\n"
            "    }\n"
            "    llvm_unreachable(\"Bad evaluation kind in EmitBuiltinExpr\");\n"
            "  }\n",
            "  // GDCC C-only: no HLSL builtin emission; use the existing unsupported-builtin path.\n")
    replace("lib/CodeGen/CodeGenModule.cpp",
            "  case Decl::HLSLBuffer:\n"
            "    getHLSLRuntime().addBuffer(cast<HLSLBufferDecl>(D));\n"
            "    break;\n",
            "  case Decl::HLSLBuffer:\n"
            "    ErrorUnsupported(D, \"HLSL buffer\");\n"
            "    break;\n")
    replace("lib/CodeGen/CodeGenTypes.cpp", '#include "llvm/IR/Module.h"\n',
            '#include "llvm/IR/Module.h"\n#include "llvm/Support/ErrorHandling.h"\n')
    replace("lib/CodeGen/CodeGenTypes.cpp",
            '#include "clang/Basic/HLSLIntangibleTypes.def"\n'
            "      ResultType = CGM.getHLSLRuntime().convertHLSLSpecificType(Ty);\n"
            "      break;\n",
            '#include "clang/Basic/HLSLIntangibleTypes.def"\n'
            '      llvm::report_fatal_error("HLSL types disabled in GDCC C-only build", false);\n')
    replace("lib/CodeGen/CodeGenTypes.cpp",
            "  case Type::HLSLAttributedResource:\n"
            "    ResultType = CGM.getHLSLRuntime().convertHLSLSpecificType(Ty);\n"
            "    break;\n",
            "  case Type::HLSLAttributedResource:\n"
            '    llvm::report_fatal_error("HLSL resource types disabled in GDCC C-only build", false);\n')
    replace("lib/CodeGen/CGCall.cpp",
            "  if (const HLSLOutArgExpr *OE = dyn_cast<HLSLOutArgExpr>(E)) {\n",
            "  if (const HLSLOutArgExpr *OE = dyn_cast<HLSLOutArgExpr>(E);\n"
            f"      {DISABLED} && OE) {{\n")
    # The CUDA runtime constructors are retained as source definitions, but
    # their dedicated runtime factory callers now disappear in optimized IR.
    # Unknown shared AST/serialization/destructor references are intentionally
    # not deleted; report their retained symbols in the actual link-map audit.

    for p, content in changes.items():
        p.write_text(content, encoding="utf-8", newline="\n")
    result = {
        "language_flag_reads": dict(sorted(counts.items())),
        "language_flag_files": count_files,
        "changed_files": len(changes),
        "disabled_decl_attribute_dispatches": len(decl_handlers),
        "disabled_runtime_factories": ["createCUDARuntime", "createHLSLRuntime"],
        "kept_sema_helper_constructors": ["SemaCUDA", "SemaHLSL", "SemaSYCL"],
    }
    print(f"CPU-only offload specialization: {result}")
    return result


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("source", type=Path, help="LLVM 20.1.8 monorepo source directory")
    apply(ap.parse_args().source.resolve())
