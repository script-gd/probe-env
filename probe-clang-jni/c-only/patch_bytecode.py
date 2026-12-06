#!/usr/bin/env python3
"""Cut Clang 20.1.8's optional constexpr bytecode VM at build time.

The classic ExprConstant.cpp evaluator remains intact. Its diagnostics still
inherit interp::State and interp::Frame, whose historical source files live
under ByteCode/. Neither State nor Frame is specific to the optional VM.
This patch intentionally removes ASTContext's VM ownership, all five dispatch
sites, the VM-only SourceInfo diagnostic overloads, and 26 VM translation
units. It does not change evaluation semantics or suppress diagnostics.

Only apply to the pinned upstream llvm-project-20.1.8 source tree. Exact
anchor checks keep this from silently producing a partial patch.
"""
from __future__ import annotations

import argparse
from pathlib import Path


def replace(s: str, path: str, old: str, new: str) -> str:
    found = s.count(old)
    if found != 1:
        raise RuntimeError(f"{path}: expected one patch anchor, got {found}: {old[:140]!r}")
    return s.replace(old, new, 1)


def apply(root: Path) -> dict:
    root = Path(root).resolve()
    pending: dict[str, str] = {}

    def edit(path: str, old: str, new: str = "") -> None:
        current = pending.get(path)
        if current is None:
            current = (root / path).read_text(encoding="utf-8")
        pending[path] = replace(current, path, old, new)

    context_h = "clang/include/clang/AST/ASTContext.h"
    edit(context_h, "namespace interp {\n\nclass Context;\n\n} // namespace interp\n\n")
    edit(context_h, "  std::unique_ptr<interp::Context> InterpContext;\n")
    edit(context_h, "  /// Returns the clang bytecode interpreter context.\n"
                    "  interp::Context &getInterpContext();\n\n")

    context_cpp = "clang/lib/AST/ASTContext.cpp"
    edit(context_cpp, '#include "ByteCode/Context.h"\n')
    edit(context_cpp, """interp::Context &ASTContext::getInterpContext() {
  if (!InterpContext) {
    InterpContext.reset(new interp::Context(*this));
  }
  return *InterpContext.get();
}

""")

    expr = "clang/lib/AST/ExprConstant.cpp"
    edit(expr, '#include "ByteCode/Context.h"\n')
    # Explicit standard headers previously supplied transitively by VM headers.
    edit(expr, "#include <functional>\n#include <optional>\n",
         "#include <functional>\n#include <map>\n#include <optional>\n")
    edit(expr, """    /// Enable the experimental new constant interpreter. If an expression is
    /// not supported by the interpreter, an error is triggered.
    bool EnableNewConstInterp;

""")
    edit(expr, "          EnableNewConstInterp(C.getLangOpts().EnableNewConstInterp),\n")

    # Rvalue and general constexpr evaluation dispatch to classic evaluator only.
    edit(expr, """  if (Info.EnableNewConstInterp) {
    if (!Info.Ctx.getInterpContext().evaluateAsRValue(Info, E, Result))
      return false;
    return CheckConstantExpression(Info, E->getExprLoc(), E->getType(), Result,
                                   ConstantExprKind::Normal);
  }

""")
    edit(expr, """  if (Info.EnableNewConstInterp) {
    if (!Info.Ctx.getInterpContext().evaluate(Info, this, Result.Val, Kind))
      return false;
    return CheckConstantExpression(Info, getExprLoc(),
                                   getStorageType(Ctx, this), Result.Val, Kind);
  }

""")
    # Retain the classic full-expression scope and cleanup semantics exactly.
    edit(expr, """  if (Info.EnableNewConstInterp) {
    if (!Info.Ctx.getInterpContext().evaluateAsRValue(Info, this, Result.Val))
      return false;
  } else {
""", "  {\n")
    edit(expr, """  if (Info.EnableNewConstInterp) {
    auto &InterpCtx = const_cast<ASTContext &>(Ctx).getInterpContext();
    if (!InterpCtx.evaluateAsInitializer(Info, VD, Value))
      return false;

    return CheckConstantExpression(Info, DeclLoc, DeclTy, Value,
                                   ConstantExprKind::Normal);
  } else {
""", "  {\n")
    edit(expr, """  // The constexpr VM attempts to compile all methods to bytecode here.
  if (Info.EnableNewConstInterp) {
    Info.Ctx.getInterpContext().isPotentialConstantExpr(Info, FD);
    return Diags.empty();
  }

""")

    # State and Frame are genuinely shared by both evaluators. Keep their
    # diagnostic behavior, but remove SourceInfo overloads only used by VM.
    state_h = "clang/lib/AST/ByteCode/State.h"
    edit(state_h, "class SourceInfo;\n")
    edit(state_h, """  OptionalDiagnostic
  FFDiag(const SourceInfo &SI,
         diag::kind DiagId = diag::note_invalid_subexpr_in_const_expr,
         unsigned ExtraNotes = 0);

""")
    edit(state_h, """  OptionalDiagnostic
  CCEDiag(const SourceInfo &SI,
          diag::kind DiagId = diag::note_invalid_subexpr_in_const_expr,
          unsigned ExtraNotes = 0);

""")
    state_cpp = "clang/lib/AST/ByteCode/State.cpp"
    edit(state_cpp, '#include "Program.h"\n')
    edit(state_cpp, """OptionalDiagnostic State::FFDiag(const SourceInfo &SI, diag::kind DiagId,
                                 unsigned ExtraNotes) {
  if (getEvalStatus().Diag)
    return diag(SI.getLoc(), DiagId, ExtraNotes, false);
  setActiveDiagnostic(false);
  return OptionalDiagnostic();
}

""")
    edit(state_cpp, """OptionalDiagnostic State::CCEDiag(const SourceInfo &SI, diag::kind DiagId,
                                  unsigned ExtraNotes) {
  return CCEDiag(SI.getLoc(), DiagId, ExtraNotes);
}

""")

    # Keep the option recognized solely to give users a clear unsupported
    # diagnostic both in driver and direct cc1 invocation; remove the actual
    # language option so even programmatic callers cannot enable the VM.
    edit("clang/include/clang/Basic/LangOptions.def",
         """BENIGN_LANGOPT(EnableNewConstInterp, 1, 0,
               "enable the experimental new constant interpreter")
""")
    edit("clang/include/clang/Driver/Options.td",
         """def fexperimental_new_constant_interpreter : Flag<["-"], "fexperimental-new-constant-interpreter">, Group<f_Group>,
  HelpText<"Enable the experimental new constant interpreter">,
  Visibility<[ClangOption, CC1Option]>,
  MarshallingInfoFlag<LangOpts<"EnableNewConstInterp">>;
""",
         """def fexperimental_new_constant_interpreter : Flag<["-"], "fexperimental-new-constant-interpreter">, Group<f_Group>,
  HelpText<"Unavailable in this build: experimental bytecode constant interpreter">,
  Visibility<[ClangOption, CC1Option]>;
""")
    edit("clang/lib/Driver/ToolChains/Clang.cpp",
         """  if (Args.hasArg(options::OPT_fexperimental_new_constant_interpreter))
    CmdArgs.push_back("-fexperimental-new-constant-interpreter");
""",
         """  if (Arg *A = Args.getLastArg(options::OPT_fexperimental_new_constant_interpreter))
    D.Diag(diag::err_drv_unsupported_opt) << A->getAsString(Args);
""")
    edit("clang/lib/Frontend/CompilerInvocation.cpp",
         """bool CompilerInvocation::ParseLangArgs(LangOptions &Opts, ArgList &Args,
                                       InputKind IK, const llvm::Triple &T,
                                       std::vector<std::string> &Includes,
                                       DiagnosticsEngine &Diags) {
  unsigned NumErrorsBefore = Diags.getNumErrors();
""",
         """bool CompilerInvocation::ParseLangArgs(LangOptions &Opts, ArgList &Args,
                                       InputKind IK, const llvm::Triple &T,
                                       std::vector<std::string> &Includes,
                                       DiagnosticsEngine &Diags) {
  unsigned NumErrorsBefore = Diags.getNumErrors();
  if (const Arg *A = Args.getLastArg(OPT_fexperimental_new_constant_interpreter))
    Diags.Report(diag::err_drv_unsupported_opt) << A->getAsString(Args);
""")

    cmake = "clang/lib/AST/CMakeLists.txt"
    # clang/test (experimental VM tests) and VM-only unit tests deliberately
    # cannot run in this restricted distribution. The generic clang-tblgen
    # opcode generator remains available, but this build needs no opcode
    # tables for any product translation unit.
    edit(cmake, """# FIXME: the entry points to the interpreter should be moved out of clangAST
# into the parser or Sema in order to allow the interpreter to be moved to
# another library which depends on clangAST.
clang_tablegen(Opcodes.inc
  -gen-clang-opcodes
  SOURCE ByteCode/Opcodes.td
  TARGET Opcodes)

""")
    edit(cmake, "  Opcodes\n")
    vm_only = [
        "BitcastBuffer", "ByteCodeEmitter", "Compiler", "Context", "Descriptor",
        "Disasm", "EvalEmitter", "Function", "FunctionPointer", "InterpBuiltin",
        "InterpBuiltinBitCast", "Floating", "EvaluationResult", "DynamicAllocator",
        "Interp", "InterpBlock", "InterpFrame", "InterpStack", "InterpState", "Pointer",
        "PrimType", "Program", "Record", "Source", "MemberPointer", "InterpShared",
    ]
    for member in vm_only:
        edit(cmake, f"  ByteCode/{member}.cpp\n")

    # No legacy VM dispatch/field anywhere in this set of production files.
    for path, content in pending.items():
        if "EnableNewConstInterp" in content or "getInterpContext" in content:
            raise RuntimeError(f"bytecode VM dispatch still present in {path}")

    for path, content in pending.items():
        (root / path).write_text(content, encoding="utf-8", newline="\n")
    return {
        "patched_paths": sorted(pending),
        "removed_translation_units": [f"clang/lib/AST/ByteCode/{n}.cpp" for n in vm_only],
        "retained_shared_evaluator_units": ["clang/lib/AST/ByteCode/Frame.cpp",
                                             "clang/lib/AST/ByteCode/State.cpp",
                                             "clang/lib/AST/ExprConstant.cpp"],
        "experimental_option": "rejected by Driver and cc1",
    }


if __name__ == "__main__":
    import json

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, help="LLVM 20.1.8 source root (parent of clang/)")
    args = parser.parse_args()
    print(json.dumps(apply(args.root), indent=2))
