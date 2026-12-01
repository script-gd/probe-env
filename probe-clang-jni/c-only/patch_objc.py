"""Source-level specialization of Clang 20.1.8 for C-only use: ObjC paths.

Keep the LangOptions fields and AST, C diagnostics, CF/NS ownership
annotations, Blocks and Darwin __builtin_available support. Only freeze
certain language-mode *reads* and disconnect ObjC-only parser/codegen
dispatch. Apply to an LLVM 20.1.8 source copy, before broad C++/accelerator
pruning where possible. Requires the JNI driver's non-C/PCH rejection.
"""
from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path

from patch_util import inject_helper, once, read_specialize

HELPER = "gdccObjCDisabled"
# ObjC is a language mode; these options depend on that mode in normal C
# compilation. Do not touch ObjC runtime/ABI metadata, AppExt, getGC(),
# EncodeExtendedBlockSig, etc., which are shared with Darwin C.
FLAGS = ("ObjC", "ObjCAutoRefCount", "ObjCExceptions", "ObjCWeak", "ObjCWeakRuntime")
DIRS = ("AST", "Basic", "CodeGen", "Frontend", "Lex", "Parse", "Sema")
# Preserve option parsing, defaults, dependency-scanning marshalling and AST
# serialization. Their bitfields remain mutable and have the original ABI.
EXCLUDE = {
    "lib/Basic/LangOptions.cpp",
    "lib/Frontend/CompilerInvocation.cpp",
    "lib/Lex/DependencyDirectivesScanner.cpp",
}
EXTRA_RECEIVERS = {
    "lib/Basic/Targets/OSTargets.cpp": ("Opts",),
    "lib/CodeGen/CGObjCGNU.cpp": ("Opts",),
    "lib/CodeGen/CGDebugInfo.cpp": ("LO",),
    "lib/CodeGen/CGException.cpp": ("L",),
    "lib/AST/FormatString.cpp": ("LangOpt",),
    "lib/Lex/InitHeaderSearch.cpp": ("Lang",),
}
ROOTS = (
    ("include/clang/Basic/LangOptions.h",
     """  bool allowsNonTrivialObjCLifetimeQualifiers() const {
    return ObjCAutoRefCount || ObjCWeak;
  }
""",
     """  bool allowsNonTrivialObjCLifetimeQualifiers() const {
    return false; // No ObjC ARC/MRC lifetime qualifiers in C-only Clang.
  }
"""),
    ("lib/Sema/Sema.cpp",
     """    ObjC().DiagnoseUseOfUnimplementedSelectors();
""",
     """    // Objective-C selector expressions cannot be created in C-only Clang.
"""),
    # Objective-C syntax in a C request must be rejected with a parser
    # diagnostic, not a successful empty output or a deliberately fatal crash.
    ("lib/Parse/Parser.cpp",
     """  case tok::at:
    return ParseObjCAtDirectives(Attrs, DeclSpecAttrs);
""",
     """  case tok::at:
    Diag(Tok, diag::err_expected_external_declaration);
    ConsumeToken();
    return nullptr;
"""),
    ("lib/Parse/ParseStmt.cpp",
     """  SourceLocation AtLoc;
  switch (Kind) {
  case tok::at: // May be a @try or @throw statement
    {
      AtLoc = ConsumeToken();  // consume @
      return ParseObjCAtStatement(AtLoc, StmtCtx);
    }
""",
     """  switch (Kind) {
  case tok::at:
    Diag(Tok, diag::err_expected_expression);
    ConsumeToken();
    return StmtError();
"""),
    ("lib/Parse/ParseExpr.cpp",
     """  case tok::at: {
    if (NotPrimaryExpression)
      *NotPrimaryExpression = true;
    SourceLocation AtLoc = ConsumeToken();
    return ParseObjCAtExpression(AtLoc);
  }
""",
     """  case tok::at:
    goto ExpectedExpression;
"""),
    # Exclusive synthesized ObjC declaration/statement classes. Report an error
    # if one ever does arrive. General C AST visitor cases, including
    # ObjCAvailabilityCheckExpr (__builtin_available), are not rewritten here.
    ("lib/CodeGen/CGStmt.cpp",
     """  case Stmt::ObjCAtTryStmtClass:
    EmitObjCAtTryStmt(cast<ObjCAtTryStmt>(*S));
    break;
  case Stmt::ObjCAtCatchStmtClass:
    llvm_unreachable(
                    "@catch statements should be handled by EmitObjCAtTryStmt");
  case Stmt::ObjCAtFinallyStmtClass:
    llvm_unreachable(
                  "@finally statements should be handled by EmitObjCAtTryStmt");
  case Stmt::ObjCAtThrowStmtClass:
    EmitObjCAtThrowStmt(cast<ObjCAtThrowStmt>(*S));
    break;
  case Stmt::ObjCAtSynchronizedStmtClass:
    EmitObjCAtSynchronizedStmt(cast<ObjCAtSynchronizedStmt>(*S));
    break;
  case Stmt::ObjCForCollectionStmtClass:
    EmitObjCForCollectionStmt(cast<ObjCForCollectionStmt>(*S));
    break;
  case Stmt::ObjCAutoreleasePoolStmtClass:
    EmitObjCAutoreleasePoolStmt(cast<ObjCAutoreleasePoolStmt>(*S));
    break;
""",
     """  case Stmt::ObjCAtTryStmtClass:
  case Stmt::ObjCAtCatchStmtClass:
  case Stmt::ObjCAtFinallyStmtClass:
  case Stmt::ObjCAtThrowStmtClass:
  case Stmt::ObjCAtSynchronizedStmtClass:
  case Stmt::ObjCForCollectionStmtClass:
  case Stmt::ObjCAutoreleasePoolStmtClass:
    ErrorUnsupported(S, "Objective-C statement in C-only Clang");
    break;
"""),
    ("lib/CodeGen/CodeGenModule.cpp",
     """  // Forward declarations, no (immediate) code generation.
  case Decl::ObjCInterface:
  case Decl::ObjCCategory:
    break;

  case Decl::ObjCProtocol: {
    auto *Proto = cast<ObjCProtocolDecl>(D);
    if (Proto->isThisDeclarationADefinition())
      ObjCRuntime->GenerateProtocol(Proto);
    break;
  }

  case Decl::ObjCCategoryImpl:
    // Categories have properties but don't support synthesize so we
    // can ignore them here.
    ObjCRuntime->GenerateCategory(cast<ObjCCategoryImplDecl>(D));
    break;

  case Decl::ObjCImplementation: {
    auto *OMD = cast<ObjCImplementationDecl>(D);
    EmitObjCPropertyImplementations(OMD);
    EmitObjCIvarInitializations(OMD);
    ObjCRuntime->GenerateClass(OMD);
    // Emit global variable debug information.
    if (CGDebugInfo *DI = getModuleDebugInfo())
      if (getCodeGenOpts().hasReducedDebugInfo())
        DI->getOrCreateInterfaceType(getContext().getObjCInterfaceType(
            OMD->getClassInterface()), OMD->getLocation());
    break;
  }
  case Decl::ObjCMethod: {
    auto *OMD = cast<ObjCMethodDecl>(D);
    // If this is not a prototype, emit the body.
    if (OMD->getBody())
      CodeGenFunction(*this).GenerateObjCMethod(OMD);
    break;
  }
  case Decl::ObjCCompatibleAlias:
    ObjCRuntime->RegisterAlias(cast<ObjCCompatibleAliasDecl>(D));
    break;
""",
     """  case Decl::ObjCInterface:
  case Decl::ObjCCategory:
  case Decl::ObjCProtocol:
  case Decl::ObjCCategoryImpl:
  case Decl::ObjCImplementation:
  case Decl::ObjCMethod:
  case Decl::ObjCCompatibleAlias:
    ErrorUnsupported(D, "Objective-C declaration in C-only Clang");
    break;
"""),
    ("lib/CodeGen/CGExprScalar.cpp",
     """  Value *VisitObjCSelectorExpr(ObjCSelectorExpr *E) {
    return CGF.EmitObjCSelectorExpr(E);
  }
  Value *VisitObjCProtocolExpr(ObjCProtocolExpr *E) {
    return CGF.EmitObjCProtocolExpr(E);
  }
  Value *VisitObjCIvarRefExpr(ObjCIvarRefExpr *E) {
    return EmitLoadOfLValue(E);
  }
  Value *VisitObjCMessageExpr(ObjCMessageExpr *E) {
    if (E->getMethodDecl() &&
        E->getMethodDecl()->getReturnType()->isReferenceType())
      return EmitLoadOfLValue(E);
    return CGF.EmitObjCMessageExpr(E).getScalarVal();
  }

  Value *VisitObjCIsaExpr(ObjCIsaExpr *E) {
    LValue LV = CGF.EmitObjCIsaExpr(E);
    Value *V = CGF.EmitLoadOfLValue(LV, E->getExprLoc()).getScalarVal();
    return V;
  }
""",
     """  Value *VisitObjCSelectorExpr(ObjCSelectorExpr *E) { return VisitExpr(E); }
  Value *VisitObjCProtocolExpr(ObjCProtocolExpr *E) { return VisitExpr(E); }
  Value *VisitObjCIvarRefExpr(ObjCIvarRefExpr *E) { return VisitExpr(E); }
  Value *VisitObjCMessageExpr(ObjCMessageExpr *E) { return VisitExpr(E); }
  Value *VisitObjCIsaExpr(ObjCIsaExpr *E) { return VisitExpr(E); }
"""),
    ("lib/CodeGen/CGExprScalar.cpp",
     """  Value *VisitObjCStringLiteral(const ObjCStringLiteral *E) {
    return CGF.EmitObjCStringLiteral(E);
  }
  Value *VisitObjCBoxedExpr(ObjCBoxedExpr *E) {
    return CGF.EmitObjCBoxedExpr(E);
  }
  Value *VisitObjCArrayLiteral(ObjCArrayLiteral *E) {
    return CGF.EmitObjCArrayLiteral(E);
  }
  Value *VisitObjCDictionaryLiteral(ObjCDictionaryLiteral *E) {
    return CGF.EmitObjCDictionaryLiteral(E);
  }
""",
     """  Value *VisitObjCStringLiteral(ObjCStringLiteral *E) { return VisitExpr(E); }
  Value *VisitObjCBoxedExpr(ObjCBoxedExpr *E) { return VisitExpr(E); }
  Value *VisitObjCArrayLiteral(ObjCArrayLiteral *E) { return VisitExpr(E); }
  Value *VisitObjCDictionaryLiteral(ObjCDictionaryLiteral *E) { return VisitExpr(E); }
"""),
    ("lib/CodeGen/CGExprAgg.cpp",
     """void AggExprEmitter::VisitObjCMessageExpr(ObjCMessageExpr *E) {
  withReturnValueSlot(E, [&](ReturnValueSlot Slot) {
    return CGF.EmitObjCMessageExpr(E, Slot);
  });
}
""",
     """void AggExprEmitter::VisitObjCMessageExpr(ObjCMessageExpr *E) {
  VisitStmt(E);
}
"""),
    ("lib/CodeGen/CGExprComplex.cpp",
     """  ComplexPairTy VisitObjCMessageExpr(ObjCMessageExpr *E) {
    return CGF.EmitObjCMessageExpr(E).getComplexVal();
  }
""",
     """  ComplexPairTy VisitObjCMessageExpr(ObjCMessageExpr *E) {
    return VisitExpr(E);
  }
"""),
    ("lib/CodeGen/CGExpr.cpp",
     """  case Expr::ObjCSelectorExprClass:
    return EmitObjCSelectorLValue(cast<ObjCSelectorExpr>(E));
  case Expr::ObjCIsaExprClass:
    return EmitObjCIsaExpr(cast<ObjCIsaExpr>(E));
""",
     """  case Expr::ObjCSelectorExprClass:
  case Expr::ObjCIsaExprClass:
    return EmitUnsupportedLValue(E, "Objective-C expression in C-only Clang");
"""),
    ("lib/CodeGen/CGExpr.cpp",
     """  case Expr::ObjCEncodeExprClass:
    return EmitObjCEncodeExprLValue(cast<ObjCEncodeExpr>(E));
""",
     """  case Expr::ObjCEncodeExprClass:
    return EmitUnsupportedLValue(E, "Objective-C encode in C-only Clang");
"""),
    ("lib/CodeGen/CGExpr.cpp",
     """  case Expr::ObjCMessageExprClass:
    return EmitObjCMessageExprLValue(cast<ObjCMessageExpr>(E));
  case Expr::ObjCIvarRefExprClass:
    return EmitObjCIvarRefLValue(cast<ObjCIvarRefExpr>(E));
""",
     """  case Expr::ObjCMessageExprClass:
  case Expr::ObjCIvarRefExprClass:
    return EmitUnsupportedLValue(E, "Objective-C expression in C-only Clang");
"""),
)


def apply(root: Path):
    clang = root / "clang"
    header = clang / "include/clang/Basic/LangOptions.h"
    updated = {}
    counts = Counter()
    per_file = {}
    for part in ("lib", "include/clang"):
        for subdir in DIRS:
            directory = clang / part / subdir
            if not directory.is_dir():
                raise ValueError(f"missing pinned Clang source directory {directory}")
            for path in sorted(directory.rglob("*")):
                if path.suffix not in (".cpp", ".h", ".inc"):
                    continue
                rel = path.relative_to(clang).as_posix()
                if rel in EXCLUDE:
                    continue
                text = path.read_text(encoding="utf-8")
                if not any("." + field in text or "->" + field in text for field in FLAGS):
                    continue
                receivers = (
                    "getLangOpts()", "LangOpts", *EXTRA_RECEIVERS.get(rel, ()),
                )
                new, used, skipped = read_specialize(
                    text, FLAGS, HELPER, receivers, path=path)
                if skipped:
                    raise ValueError(f"unexpected mutable ObjC field contexts: {skipped}")
                if used:
                    updated[path] = new
                    counts.update(used)
                    per_file[rel] = dict(used)

    # Do not write anything until every pinned source anchor is verified.
    updated[header] = inject_helper(
        updated.get(header, header.read_text(encoding="utf-8")), HELPER,
        "protected:\n  // Define language options of enumeration type.")
    for rel, old, new in ROOTS:
        path = clang / rel
        updated[path] = once(updated.get(path, path.read_text(encoding="utf-8")),
                             old, new, path)
    # A source mismatch or prior application must not silently become a no-op.
    if counts["ObjC"] < 50 or counts["ObjCAutoRefCount"] < 50:
        raise ValueError(f"unexpectedly few Objective-C field reads: {counts}")
    for path, content in updated.items():
        path.write_text(content, encoding="utf-8", newline="\n")
    print(f"ObjC specialization: {len(updated)} files, {sum(counts.values())} "
          f"read sites {dict(counts)}, {len(ROOTS)} exact dispatch anchors")
    return {"files": len(updated), "read_sites": dict(counts),
            "dispatch_anchors": len(ROOTS), "per_file": per_file}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source_dir", type=Path)
    apply(parser.parse_args().source_dir.resolve())
