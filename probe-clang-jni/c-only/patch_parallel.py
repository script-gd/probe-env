#!/usr/bin/env python3
"""Source specialization for Clang/LLVM 20.1.8: remove OpenMP/OpenACC roots.

Only intended for the pure-C GDCC distribution (no OpenMP, OpenACC, compatible
OpenMP/ACC PCH, or externally supplied LLVM IR). Clang's ordinary C parser,
diagnostics and OpenMP/ACC-disabled pragma handlers are preserved. TableGen
LangOptions fields and AST layouts remain intact; explicit *reads* of the
disabled feature options become compile-time zero constants.

There are three named substeps:
  1. Constant LangOptions gates.
  2. Cut parallel front-end parsing/lowering dispatch and always-called hooks.
  3. Remove OpenMP-only LLVM optimization passes from built-in and textual
     pipelines (not the rest of the ordinary LLVM optimizer).
"""
from __future__ import annotations

from collections import Counter
from pathlib import Path
import re
import sys

from patch_util import inject_helper, once, read_specialize

HELPER = "gdccParallelDisabled"
# Only zero-default LangOptions fields. In particular do not change
# OpenMPExtensions (default 1) or OpenMPCUDAReductionBufNum (default 1024).
FIELDS = (
    "OpenMP", "OpenACC", "OpenMPSimd", "OpenMPUseTLS",
    "OpenMPIsTargetDevice", "OpenMPCUDAMode", "OpenMPIRBuilder",
    "OpenMPCUDANumSMs", "OpenMPCUDABlocksPerSM", "OpenMPTargetDebug",
    "OpenMPOptimisticCollapse", "OpenMPThreadSubscription",
    "OpenMPTeamSubscription", "OpenMPNoThreadState",
    "OpenMPNoNestedParallelism", "OpenMPOffloadMandatory", "OpenMPForceUSM",
)
RECEIVERS = ("getLangOpts()", "LangOpts", "Opts", "LO")


def apply(root: Path, dry_run: bool = False) -> dict:
    root = Path(root).resolve()
    edits: dict[str, str] = {}
    counts = Counter()
    front = Counter()
    llvm = Counter()

    def get(name: str) -> str:
        return edits.get(name) if name in edits else (root / name).read_text(encoding="utf-8")

    def set_(name: str, s: str):
        if s != (root / name).read_text(encoding="utf-8"):
            edits[name] = s

    def replace(name: str, old: str, new: str):
        set_(name, once(get(name), old, new, name))
        front[name] += 1

    # Step 1. Language-feature gates. Transform only named member accesses on
    # known LangOptions receivers, never generated metadata, field writes, or
    # Sema::OpenMP()/OpenACC() accessors (different entities).
    h = "clang/include/clang/Basic/LangOptions.h"
    set_(h, inject_helper(get(h), HELPER, "  enum GCMode { NonGC, GCOnly, HybridGC };"))
    replace(h, "  bool hasAtExit() const { return !(OpenMP && OpenMPIsTargetDevice); }",
            "  bool hasAtExit() const { return true; }")

    # The only unconditional ordinary-C OpenACC loop hooks describe restrictions
    # *inside an OpenACC construct*. Drop exactly those hooks, not C loop logic.
    p = "clang/lib/Parse/ParseStmt.cpp"
    replace(p, """  // OpenACC Restricts a while-loop inside of certain construct/clause
  // combinations, so diagnose that here in OpenACC mode.
  SemaOpenACC::LoopInConstructRAII LCR{getActions().OpenACC()};
  getActions().OpenACC().ActOnWhileStmt(WhileLoc);
""", "")
    replace(p, """  // OpenACC Restricts a do-while-loop inside of certain construct/clause
  // combinations, so diagnose that here in OpenACC mode.
  SemaOpenACC::LoopInConstructRAII LCR{getActions().OpenACC()};
  getActions().OpenACC().ActOnDoStmt(DoLoc);
""", "")
    replace(p, """  // OpenACC Restricts a for-loop inside of certain construct/clause
  // combinations, so diagnose that here in OpenACC mode.
  SemaOpenACC::LoopInConstructRAII LCR{getActions().OpenACC()};
  if (ForRangeInfo.ParsedForRangeDecl())
    getActions().OpenACC().ActOnRangeForStmtBegin(ForLoc, ForRangeStmt.get());
  else
    getActions().OpenACC().ActOnForStmtBegin(
        ForLoc, FirstPart.get(), SecondPart.get().second, ThirdPart.get());
""", "")
    replace(p, "  getActions().OpenACC().ActOnForStmtEnd(ForLoc, Body);\n", "")

    # Dispatch on annotation tokens is independent of getLangOpts().OpenMP.
    # Disabled-mode pragma handlers never generate these tokens. Consume an
    # unexpected annotation defensively rather than invoking removed parsers.
    p = "clang/lib/Parse/Parser.cpp"
    replace(p, """  case tok::annot_attr_openmp:
  case tok::annot_pragma_openmp: {
    AccessSpecifier AS = AS_none;
    return ParseOpenMPDeclarativeDirectiveWithExtDecl(AS, Attrs);
  }
  case tok::annot_pragma_openacc:
    return ParseOpenACCDirectiveDecl();""",
            """  case tok::annot_attr_openmp:
  case tok::annot_pragma_openmp:
  case tok::annot_pragma_openacc:
    // GDCC: OpenMP/OpenACC annotations are unsupported.
    ConsumeAnnotationToken();
    return nullptr;""")
    p = "clang/lib/Parse/ParseStmt.cpp"
    replace(p, """  case tok::annot_pragma_openmp:
    // Prohibit attributes that are not OpenMP attributes, but only before
    // processing a #pragma omp clause.
    ProhibitAttributes(CXX11Attrs);
    ProhibitAttributes(GNUAttrs);
    [[fallthrough]];
  case tok::annot_attr_openmp:
    // Do not prohibit attributes if they were OpenMP attributes.
    return ParseOpenMPDeclarativeOrExecutableDirective(StmtCtx);

  case tok::annot_pragma_openacc:
    return ParseOpenACCDirectiveStmt();""",
            """  case tok::annot_pragma_openmp:
  case tok::annot_attr_openmp:
  case tok::annot_pragma_openacc:
    ConsumeAnnotationToken();
    return StmtEmpty();""")
    p = "clang/lib/Parse/ParseDecl.cpp"
    replace(p, """    if (Tok.isOneOf(tok::annot_pragma_openmp, tok::annot_attr_openmp)) {
      // Result can be ignored, because it must be always empty.
      AccessSpecifier AS = AS_none;
      ParsedAttributes Attrs(AttrFactory);
      (void)ParseOpenMPDeclarativeDirectiveWithExtDecl(AS, Attrs);
      continue;
    }

    if (Tok.is(tok::annot_pragma_openacc)) {
      ParseOpenACCDirectiveDecl();
      continue;
    }
""",
            """    if (Tok.isOneOf(tok::annot_pragma_openmp, tok::annot_attr_openmp,
                    tok::annot_pragma_openacc)) {
      ConsumeAnnotationToken();
      continue;
    }
""")

    p = "clang/lib/Parse/ParseDeclCXX.cpp"
    replace(p, """  if (Tok.is(tok::annot_attr_openmp))
    return ParseOpenMPDeclarativeDirectiveWithExtDecl(AS, DeclAttrs);""",
            """  if (Tok.is(tok::annot_attr_openmp)) {
    ConsumeAnnotationToken();
    return nullptr;
  }""")
    replace(p, """  case tok::annot_attr_openmp:
  case tok::annot_pragma_openmp:
    return ParseOpenMPDeclarativeDirectiveWithExtDecl(
        AS, AccessAttrs, /*Delayed=*/true, TagType, TagDecl);
  case tok::annot_pragma_openacc:
    return ParseOpenACCDirectiveDecl();""",
            """  case tok::annot_attr_openmp:
  case tok::annot_pragma_openmp:
  case tok::annot_pragma_openacc:
    ConsumeAnnotationToken();
    return nullptr;""")
    # This file also parses C23 attributes. Do not remove generic attribute
    # grammar; only make the OpenMP directive/sequence special case impossible.
    replace(p, """  if (ScopeName && ScopeName->isStr("omp") &&
      (AttrName->isStr("directive") || AttrName->isStr("sequence"))) {""",
            """  if (getLangOpts().gdccParallelDisabled() &&
      ScopeName && ScopeName->isStr("omp") &&
      (AttrName->isStr("directive") || AttrName->isStr("sequence"))) {""")

    p = "clang/lib/Parse/ParseCXXInlineMethods.cpp"
    replace(p, """  case tok::annot_attr_openmp:
  case tok::annot_pragma_openmp: {
    AccessSpecifier AS = LP.getAccessSpecifier();
    ParsedAttributes Attrs(AttrFactory);
    (void)ParseOpenMPDeclarativeDirectiveWithExtDecl(AS, Attrs);
    break;
  }""",
            """  case tok::annot_attr_openmp:
  case tok::annot_pragma_openmp:
    ConsumeAnnotationToken();
    break;""")

    # OpenACC array-section parser has a separate parser flag (only set by
    # OpenACC constructs); specialize it too. Keep normal array subscripts,
    # their expression-list parsing, typo correction and bracket diagnostics.
    p = "clang/lib/Parse/ParseExpr.cpp"
    replace(p, """      if ((!getLangOpts().OpenMP && !AllowOpenACCArraySections) ||
          Tok.isNot(tok::colon)) {""",
            """      if ((!getLangOpts().OpenMP && !getLangOpts().gdccParallelDisabled()) ||
          Tok.isNot(tok::colon)) {""")
    replace(p, "      if (ArgExprs.size() <= 1 && AllowOpenACCArraySections) {",
            "      if (ArgExprs.size() <= 1 && getLangOpts().gdccParallelDisabled()) {")
    replace(p, "        if (ColonLocFirst.isValid() || ColonLocSecond.isValid()) {",
            "        if (getLangOpts().gdccParallelDisabled() &&\n"
            "            (ColonLocFirst.isValid() || ColonLocSecond.isValid())) {")

    # Keep Sema's OpenMP/ACC object lifetimes and initialized data structures;
    # some generated AST/template/serialization paths still reference these
    # types. Cut unconditional target/construct checks from normal C code.
    p = "clang/lib/Sema/Sema.cpp"
    replace(p, "  OpenMP().DiagnoseUnterminatedOpenMPDeclareTarget();",
            "  if (getLangOpts().gdccParallelDisabled())\n"
            "    OpenMP().DiagnoseUnterminatedOpenMPDeclareTarget();")
    for p in ("clang/lib/Sema/SemaDecl.cpp", "clang/lib/Sema/SemaDeclCXX.cpp"):
        replace(p, "  if (OpenMP().isInOpenMPDeclareTargetContext())\n"
                   "    OpenMP().checkDeclIsAllowedInOpenMPTarget(nullptr, New);",
                "  if (getLangOpts().gdccParallelDisabled() &&\n"
                "      OpenMP().isInOpenMPDeclareTargetContext())\n"
                "    OpenMP().checkDeclIsAllowedInOpenMPTarget(nullptr, New);")
    p = "clang/lib/Sema/SemaExpr.cpp"
    replace(p, """  if (base && !base->getType().isNull() &&
      base->hasPlaceholderType(BuiltinType::ArraySection)) {""",
            """  if (getLangOpts().gdccParallelDisabled() &&
      base && !base->getType().isNull() &&
      base->hasPlaceholderType(BuiltinType::ArraySection)) {""")
    replace(p, "  if (SemaRef.OpenMP().isInOpenMPDeclareTargetContext())",
            "  if (SemaRef.getLangOpts().gdccParallelDisabled() &&\n"
            "      SemaRef.OpenMP().isInOpenMPDeclareTargetContext())")
    p = "clang/lib/Sema/SemaDeclAttr.cpp"
    replace(p, """  case ParsedAttr::AT_OMPAssume:
    S.OpenMP().handleOMPAssumeAttr(D, AL);
    break;""",
            """  case ParsedAttr::AT_OMPAssume:
    S.Diag(AL.getLoc(), diag::warn_attribute_ignored) << AL;
    break;""")

    # Step 2. IR lowering dispatch: retain all ordinary C cases. Group only
    # OpenMP/OpenACC StmtClass labels, so they have no references to specialized
    # emitters. A diagnostic is safer than UB for unexpected ASTs.
    p = "clang/lib/CodeGen/CGStmt.cpp"
    s = get(p)
    start = "  case Stmt::OMPMetaDirectiveClass:\n"
    end = """  case Stmt::OpenACCUpdateConstructClass:
    EmitOpenACCUpdateConstruct(cast<OpenACCUpdateConstruct>(*S));
    break;
"""
    if s.count(start) != 1 or s.count(end) != 1:
        raise ValueError(f"{p}: OpenMP/OpenACC switch range anchors changed")
    a, b = s.index(start), s.index(end) + len(end)
    block = s[a:b]
    labels = re.findall(r"^  case Stmt::(?:OMP|OpenACC)\w+Class:$", block, re.M)
    all_labels = re.findall(r"^  case .*:$", block, re.M)
    if len(labels) != 88 or labels != all_labels:
        raise ValueError(f"{p}: expected 88 exclusively OpenMP/ACC labels, got {len(labels)}")
    set_(p, s[:a] + "\n".join(labels) +
         '\n    CGM.ErrorUnsupported(S, "OpenMP/OpenACC disabled in GDCC");\n    break;\n' + s[b:])
    front[p] += len(labels)

    p = "clang/lib/CodeGen/CGDecl.cpp"
    replace(p, """  case Decl::OMPDeclareReduction:
    return CGM.EmitOMPDeclareReduction(cast<OMPDeclareReductionDecl>(&D), this);

  case Decl::OMPDeclareMapper:
    return CGM.EmitOMPDeclareMapper(cast<OMPDeclareMapperDecl>(&D), this);""",
            """  case Decl::OMPDeclareReduction:
  case Decl::OMPDeclareMapper:
    return CGM.ErrorUnsupported(&D, "OpenMP disabled in GDCC");""")
    replace(p, """    // Disable emission of the parent function for the OpenMP device codegen.
    CGOpenMPRuntime::DisableAutoDeclareTargetRAII NoDeclTarget(*this);
    (void)GetAddrOfGlobal(GD);""",
            """    (void)GetAddrOfGlobal(GD);""")

    p = "clang/lib/CodeGen/CodeGenModule.cpp"
    replace(p, """  case Decl::OMPThreadPrivate:
    EmitOMPThreadPrivateDecl(cast<OMPThreadPrivateDecl>(D));
    break;

  case Decl::OMPAllocate:
    EmitOMPAllocateDecl(cast<OMPAllocateDecl>(D));
    break;

  case Decl::OMPDeclareReduction:
    EmitOMPDeclareReduction(cast<OMPDeclareReductionDecl>(D));
    break;

  case Decl::OMPDeclareMapper:
    EmitOMPDeclareMapper(cast<OMPDeclareMapperDecl>(D));
    break;

  case Decl::OMPRequires:
    EmitOMPRequiresDecl(cast<OMPRequiresDecl>(D));
    break;""",
            """  case Decl::OMPThreadPrivate:
  case Decl::OMPAllocate:
  case Decl::OMPDeclareReduction:
  case Decl::OMPDeclareMapper:
  case Decl::OMPRequires:
    ErrorUnsupported(D, "OpenMP disabled in GDCC");
    break;""")
    replace(p, """  if (OpenMPRuntime)
    OpenMPRuntime->clear();""",
            """  if (getLangOpts().gdccParallelDisabled() && OpenMPRuntime)
    OpenMPRuntime->clear();""")
    replace(p, """  if (OpenMPRuntime) {
    OpenMPRuntime->createOffloadEntriesAndInfoMetadata();
    OpenMPRuntime->clear();
  }""",
            """  if (getLangOpts().gdccParallelDisabled() && OpenMPRuntime) {
    OpenMPRuntime->createOffloadEntriesAndInfoMetadata();
    OpenMPRuntime->clear();
  }""")

    # Raw cc1 argument handling can populate feature values and target lists
    # even though the bridge rejects parallel flags. Keep assignments and
    # generated LangOptions marshalling layouts untouched but omit this whole
    # *parallel-only* parsing block. The unrelated OpenCL C++ exception
    # handling is preserved.
    p = "clang/lib/Frontend/CompilerInvocation.cpp"
    s = get(p)
    start = "  // Check if -fopenmp is specified and set default version to 5.0.\n"
    end = "  // FIXME: Eliminate this dependency.\n  unsigned Opt = "
    if s.count(start) != 1 or s.count(end) != 1:
        raise ValueError(f"{p}: parallel option parse anchors changed")
    a, b = s.index(start), s.index(end)
    block = s[a:b]
    if "Opts.OpenACC = true;" not in block or "Opts.OpenCLCPlusPlus" not in block or b <= a:
        raise ValueError(f"{p}: unexpected parallel option parse block")
    # Preserve exact treatment of OpenCL C++ in the original block.
    set_(p, s[:a] + """  // GDCC: no OpenMP or OpenACC option handling.
  if (Opts.OpenCLCPlusPlus) {
    Opts.Exceptions = 0;
    Opts.CXXExceptions = 0;
  }

""" + s[b:])
    front[p] += 1

    # Complete Step 1 after the targeted edits so strict anchors above are
    # independent of helper call spelling. C++/ObjC agent edits use distinct
    # field names and anchors.
    field_prefilter = re.compile(r"\b(?:" + "|".join(FIELDS) + r")\b")
    skipped = []
    for dirname in ("clang/lib", "clang/include"):
        for path in sorted((root / dirname).rglob("*")):
            if path.suffix not in (".cpp", ".h", ".inc") or not path.is_file():
                continue
            name = path.relative_to(root).as_posix()
            s = get(name)
            if not field_prefilter.search(s):
                continue
            out, cc, skip = read_specialize(s, FIELDS, HELPER, RECEIVERS, path=name)
            if cc:
                set_(name, out)
                counts.update(cc)
            skipped.extend(skip)
    if counts["OpenMP"] < 250 or counts["OpenACC"] < 10 or counts["OpenMPIsTargetDevice"] < 70:
        raise ValueError(f"Unexpected LangOptions specialization counts: {counts}")

    # Step 3. OpenMP-specific LLVM pass roots. Remove the two pass types from
    # standard and textual pipelines, not the ordinary LLVM optimizer. This
    # intentionally excludes OpenMP IR supplied by callers; ordinary C IR has
    # no OpenMP module flags and these passes were no-ops there.
    p = "llvm/lib/Passes/PassBuilderPipelines.cpp"
    s = get(p)
    roots = ("""  // Try to perform OpenMP specific optimizations. This is a (quick!) no-op if
  // there are no OpenMP runtime calls present in the module.
  if (Level == OptimizationLevel::O2 || Level == OptimizationLevel::O3)
    MainCGPipeline.addPass(OpenMPOptCGSCCPass());
""",
             """  // Try to perform OpenMP specific optimizations on the module. This is a
  // (quick!) no-op if there are no OpenMP runtime calls present in the module.
  MPM.addPass(OpenMPOptPass());
""",
             """  // Try to run OpenMP optimizations, quick no-op if no OpenMP metadata present.
  MPM.addPass(OpenMPOptPass(ThinOrFullLTOPhase::FullLTOPostLink));
""",
             """  // Run the OpenMPOpt pass again after global optimizations.
  MPM.addPass(OpenMPOptPass(ThinOrFullLTOPhase::FullLTOPostLink));
""",
             """  // Run the OpenMPOpt CGSCC pass again late.
  MPM.addPass(createModuleToPostOrderCGSCCPassAdaptor(
      OpenMPOptCGSCCPass(ThinOrFullLTOPhase::FullLTOPostLink)));
""")
    for entry in roots:
        s = once(s, entry, "", p)
        llvm[p] += 1
    set_(p, s)
    p = "llvm/lib/Passes/PassRegistry.def"
    s = get(p)
    for entry in (
        'MODULE_PASS("openmp-opt", OpenMPOptPass())\n',
        'MODULE_PASS("openmp-opt-postlink",\n'
        '            OpenMPOptPass(ThinOrFullLTOPhase::FullLTOPostLink))\n',
        'CGSCC_PASS("openmp-opt-cgscc", OpenMPOptCGSCCPass())\n',
    ):
        s = once(s, entry, "", p)
        llvm[p] += 1
    set_(p, s)

    if not dry_run:
        for name, s in sorted(edits.items()):
            (root / name).write_text(s, encoding="utf-8", newline="\n")
    result = {
        "feature": "OpenMP/OpenACC",
        "langoption_reads": dict(sorted(counts.items())),
        "frontend_edits": dict(sorted(front.items())),
        "llvm_pass_root_removals": dict(llvm),
        "skipped_write_or_address_contexts": skipped,
        "changed_file_count": len(edits),
        "changed_files": sorted(edits),
    }
    return result


if __name__ == "__main__":
    import argparse
    import json
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    print(json.dumps(apply(args.root, args.dry_run), indent=2))
