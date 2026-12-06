#!/usr/bin/env python3
"""Conservative C++ dispatch specialization of LLVM/Clang 20.1.8.

This is an experimental, version-pinned source patch. It does not delete
shared C/C++ AST node classes or C++-named translation units: C11/C23 and
platform C ABI use many of those. The patch retains all LangOptions storage,
serialization and option marshalling, but specializes selected semantic read
sites to an unsigned constexpr zero and cuts C++-exclusive parser dispatch.
"""
from __future__ import annotations
from pathlib import Path
from collections import Counter
import argparse
import json
import re
import sys
from patch_util import once, read_specialize, inject_helper

HELPER='gdccCxxDisabled'
FIELDS=('CPlusPlus','CPlusPlus11','CPlusPlus14','CPlusPlus17','CPlusPlus20',
        'CPlusPlus23','CPlusPlus26','CPlusPlusModules','CXXExceptions','Coroutines')
DIRS=('Parse','Sema','AST','CodeGen','Lex','Analysis','Serialization')
BASE_RECEIVERS=('getLangOpts()', 'LangOpts', 'LOpts')
# The additional aliases below were audited against the declarations of
# their corresponding variables in this exact LLVM release. Do not use a
# broad '.CPlusPlus' regex: clang also has PrintingPolicy::CPlusPlus.
EXTRA={
    'Parse/ParseDecl.cpp':('Lang',),
    'Parse/ParseDeclCXX.cpp':('LO',),
    'Sema/IdentifierResolver.cpp':('LangOpt',),
    'Sema/SemaChecking.cpp':('LO',),
    'Sema/SemaDeclAttr.cpp':('LO',),
    'Sema/SemaExpr.cpp':('LO',),
    'Sema/SemaInit.cpp':('L',),
    'AST/CommentSema.cpp':('LO',),
    'AST/Decl.cpp':('Lang','Opts'),
    'AST/ExprClassification.cpp':('Lang',),
    'AST/FormatString.cpp':('LO',),
    'AST/PrintfFormatString.cpp':('LangOpt',),
    'AST/ScanfFormatString.cpp':('LangOpt',),
    'CodeGen/CGDebugInfo.cpp':('LO',),
    'CodeGen/CGException.cpp':('L',),
    'CodeGen/CodeGenTBAA.cpp':('Features',),
    'Lex/InitHeaderSearch.cpp':('Lang',),
    'Lex/LiteralSupport.cpp':('Features',),
    'Lex/PPDirectives.cpp':('Lang',),
}
# These two files deliberately fabricate temporary C++ LangOptions for
# printing diagnostics/types. Leave those semantics intact.
EXCLUDE={'AST/TemplateBase.cpp','AST/TemplateName.cpp'}

# The actual original snippets are pinned to LLVM 20.1.8 and checked once.
# Only parser entry points for tokens exclusively enabled in C++ (or
# C++ for OpenCL) are specialized; __uuidof, C11 _Static_assert, C23
# true/false/nullptr/attributes/constexpr and overloadable C are untouched.
EXPR_REPLACEMENTS=[
    ('''  if (Tok.is(tok::kw_throw))
    return ParseThrowExpression();
  if (Tok.is(tok::kw_co_yield))
    return ParseCoyieldExpression();
''', '''  if (Tok.isOneOf(tok::kw_throw, tok::kw_co_yield))
    return ExprError(Diag(Tok, diag::err_expected_expression));
'''),
    ('''  case tok::kw_co_await: {  // unary-expression: 'co_await' cast-expression
    if (NotPrimaryExpression)
      *NotPrimaryExpression = true;
    SourceLocation CoawaitLoc = ConsumeToken();
    Res = ParseCastExpression(AnyCastExpr);
    if (!Res.isInvalid())
      Res = Actions.ActOnCoawaitExpr(getCurScope(), CoawaitLoc, Res.get());
    return Res;
  }
''', '''  case tok::kw_co_await:
    return ExprError(Diag(Tok, diag::err_expected_expression));
'''),
    ('''  case tok::kw_const_cast:
  case tok::kw_dynamic_cast:
  case tok::kw_reinterpret_cast:
  case tok::kw_static_cast:
  case tok::kw_addrspace_cast:
    if (NotPrimaryExpression)
      *NotPrimaryExpression = true;
    Res = ParseCXXCasts();
    break;
''','''  case tok::kw_const_cast:
  case tok::kw_dynamic_cast:
  case tok::kw_reinterpret_cast:
  case tok::kw_static_cast:
  case tok::kw_addrspace_cast:
    return ExprError(Diag(Tok, diag::err_expected_expression));
'''),
    ('''  case tok::kw_typeid:
    if (NotPrimaryExpression)
      *NotPrimaryExpression = true;
    Res = ParseCXXTypeid();
    break;
''','''  case tok::kw_typeid:
    return ExprError(Diag(Tok, diag::err_expected_expression));
'''),
    ('''  case tok::kw_this:
    Res = ParseCXXThis();
    break;
''','''  case tok::kw_this:
    return ExprError(Diag(Tok, diag::err_expected_expression));
'''),
    ('''  case tok::kw_new: // [C++] new-expression
    if (NotPrimaryExpression)
      *NotPrimaryExpression = true;
    Res = ParseCXXNewExpression(false, Tok.getLocation());
    AllowSuffix = false;
    break;

  case tok::kw_delete: // [C++] delete-expression
    if (NotPrimaryExpression)
      *NotPrimaryExpression = true;
    Res = ParseCXXDeleteExpression(false, Tok.getLocation());
    AllowSuffix = false;
    break;

  case tok::kw_requires: // [C++2a] requires-expression
    Res = ParseRequiresExpression();
    AllowSuffix = false;
    break;
''','''  case tok::kw_new:
  case tok::kw_delete:
  case tok::kw_requires:
    return ExprError(Diag(Tok, diag::err_expected_expression));
'''),
]
STMT_REPLACEMENTS=[
    ('''  case tok::kw_template: {
    SourceLocation DeclEnd;
    ParsedAttributes Attrs(AttrFactory);
    ParseTemplateDeclarationOrSpecialization(DeclaratorContext::Block, DeclEnd,
                                             Attrs,
                                             getAccessSpecifierIfPresent());
    return StmtError();
  }
''','''  case tok::kw_template:
    return StmtError(Diag(Tok, diag::err_expected_statement));
'''),
    ('''  case tok::kw_co_return:            // C++ Coroutines: co_return statement
    Res = ParseReturnStatement();
    SemiError = "co_return";
    break;
''','''  case tok::kw_co_return:
    return StmtError(Diag(Tok, diag::err_expected_statement));
'''),
    ('''  case tok::kw_try:                 // C++ 15: try-block
    return ParseCXXTryBlock();
''','''  case tok::kw_try:
    return StmtError(Diag(Tok, diag::err_expected_statement));
'''),
    ('''  bool IsCoreturn = Tok.is(tok::kw_co_return);
''','''  constexpr bool IsCoreturn = false;
'''),
]
# More C++-only blocks are larger and are selected by exact begin/end anchors.
# A hash of the original content ensures nothing beyond that pristine pinned
# source range (or a conflicting patch from another module) is removed.
import hashlib
def replace_hashed_range(text,first,last,expected_hash,new,path):
    if text.count(first)!=1 or text.count(last)!=1:
        raise ValueError(f'{path}: ambiguous begin or end anchor')
    start=text.index(first)
    end=text.index(last,start+len(first))
    old=text[start:end]
    actual=hashlib.sha256(old.encode()).hexdigest()
    if actual!=expected_hash:
        raise ValueError(f'{path}: range hash mismatch for {first!r}: {actual} != {expected_hash}')
    return text[:start]+new+text[end:]
EXPR_RANGES=[
    ('  case tok::annot_cxxscope: { // [C++] id-expression: qualified-id\n',
     '  case tok::kw_new: // [C++] new-expression\n',
     '731b037d2709a7450395a2b2fa84963ab0256b97b16608535513cb32fba16e26',
     '''  case tok::annot_cxxscope:
  case tok::annot_template_id:
  case tok::kw_operator:
  case tok::coloncolon:
    return ExprError(Diag(Tok, diag::err_expected_expression));

'''),
    ("  case tok::kw_noexcept: { // [C++0x] 'noexcept' '(' expression ')'\n",
     '#define TYPE_TRAIT(N,Spelling,K) \\'+'\n',
     'c3bebabaf0a4ff6eeb898c649151dd7ab4c634c01ec5536e6881841d645641fc',
     '''  case tok::kw_noexcept:
    return ExprError(Diag(Tok, diag::err_expected_expression));

'''),
]
PARSER_INIT_ORIGINAL='''  if (Tok.is(tok::kw_try))
    return ParseFunctionTryBlock(Res, BodyScope);

  // If we have a colon, then we're probably parsing a C++
  // ctor-initializer.
  if (Tok.is(tok::colon)) {
    ParseConstructorInitializer(Res);

    // Recover from error.
    if (!Tok.is(tok::l_brace)) {
      BodyScope.Exit();
      Actions.ActOnFinishFunctionBody(Res, nullptr);
      return Res;
    }
  } else
    Actions.ActOnDefaultCtorInitializers(Res);
'''
PARSER_INIT_REPLACEMENT='''  if (getLangOpts().gdccCxxDisabled()) {
    if (Tok.is(tok::kw_try))
      return ParseFunctionTryBlock(Res, BodyScope);

    // Constructor initializer handling is unreachable for a C function.
    if (Tok.is(tok::colon)) {
      ParseConstructorInitializer(Res);
      if (!Tok.is(tok::l_brace)) {
        BodyScope.Exit();
        Actions.ActOnFinishFunctionBody(Res, nullptr);
        return Res;
      }
    } else
      Actions.ActOnDefaultCtorInitializers(Res);
  }
'''

def apply(root:Path, *, dry_run:bool=False):
    root=Path(root)
    ver=(root/'cmake/Modules/LLVMVersion.cmake').read_text(encoding="utf-8")
    for field,value in [('MAJOR',20),('MINOR',1),('PATCH',8)]:
        if f'set(LLVM_VERSION_{field} {value})' not in ver:
            raise ValueError('patch_cxx requires pinned LLVM 20.1.8')
    source=root/'clang'
    changes={}
    counts=Counter()
    changed_files={}
    skipped=[]
    dispatch_count=0

    def get(rel):
        p=source/rel
        return changes.get(p,p.read_text(encoding="utf-8"))
    def put(rel,text):
        p=source/rel
        if text != p.read_text(encoding="utf-8"): changes[p]=text

    lang='include/clang/Basic/LangOptions.h'
    put(lang,inject_helper(get(lang),HELPER,'  // Define simple language options (with no accessors).\n'))
    diag='include/clang/Basic/DiagnosticFrontendKinds.td'
    old='def err_fe_error_opening : Error<"error opening \'%0\': %1">;\n'
    put(diag,once(get(diag),old,
        'def err_fe_gdcc_cxx_disabled : Error<"C++ is unavailable in the GDCC C-only compiler">;\n'+old,diag))
    ci='lib/Frontend/CompilerInstance.cpp'
    old='''  raw_ostream &OS = getVerboseOutputStream();

  if (!Act.PrepareToExecute(*this))
'''
    put(ci,once(get(ci),old,'''  // Reject the real language mode before invoking specialized code.
  if (getLangOpts().CPlusPlus || getLangOpts().CPlusPlusModules ||
      getLangOpts().CXXExceptions || getLangOpts().Coroutines) {
    getDiagnostics().Report(diag::err_fe_gdcc_cxx_disabled);
    return false;
  }

'''+old,ci))

    expr='lib/Parse/ParseExpr.cpp'
    text=get(expr)
    for first,last,h,new in EXPR_RANGES:
        text=replace_hashed_range(text,first,last,h,new,expr)
        dispatch_count+=1
    for old,new in EXPR_REPLACEMENTS:
        text=once(text,old,new,expr)
        dispatch_count+=1
    put(expr,text)
    stmt='lib/Parse/ParseStmt.cpp'
    text=get(stmt)
    for old,new in STMT_REPLACEMENTS:
        text=once(text,old,new,stmt)
        dispatch_count+=1
    put(stmt,text)
    parser='lib/Parse/Parser.cpp'
    put(parser,once(get(parser),PARSER_INIT_ORIGINAL,PARSER_INIT_REPLACEMENT,parser))
    dispatch_count+=1

    for d in DIRS:
        for p in sorted((source/'lib'/d).rglob('*.cpp')):
            relative=p.relative_to(source/'lib').as_posix()
            if relative in EXCLUDE:
                continue
            old=changes.get(p,p.read_text(encoding="utf-8"))
            # Cheap skip avoids lexing many irrelevant units.
            if not any(f in old for f in FIELDS):
                continue
            new,n,sk=read_specialize(old,FIELDS,HELPER,
                            (*BASE_RECEIVERS,*EXTRA.get(relative,())),path=relative)
            if n:
                changes[p]=new
                changed_files[relative]=sum(n.values())
                counts.update(n)
            skipped.extend(sk)
    if skipped:
        # Explicitly document any potential mutation/address-of occurrences.
        # They are never rewritten, and in pinned source should be absent
        # once printing-helper files above have been excluded.
        raise ValueError('unexpected C++ LangOptions write/address context: '+json.dumps(skipped[:8], indent=2))
    if sum(counts.values())<1000:
        raise ValueError(f'unexpectedly low specialization count: {counts}')
    if not dry_run:
        for p,text in changes.items():
            p.write_text(text, encoding="utf-8", newline="\n")
    return {
        'name':'C++ frontend specialization',
        'llvm_version':'20.1.8',
        'changed_files':len(changes),
        'specialized_reads':sum(counts.values()),
        'read_counts':dict(sorted(counts.items())),
        'read_files':changed_files,
        'parser_dispatch_edits':dispatch_count,
        'skipped_write_or_address_contexts':skipped,
        'scope_note':'C-only input required; retains AST/ABI/shared C11 and C23 paths, LangOptions storage and TableGen marshalling. Experimental compile-time dispatch pruning, not a complete C++ frontend removal.',
        'dry_run':dry_run,
    }

def main():
    arg=argparse.ArgumentParser()
    arg.add_argument('source',type=Path)
    arg.add_argument('--dry-run',action='store_true')
    arg.add_argument('--json',type=Path,default=None)
    args=arg.parse_args()
    result=apply(args.source,dry_run=args.dry_run)
    out=json.dumps(result,indent=2)+'\n'
    if args.json: args.json.write_text(out, encoding="utf-8", newline="\n")
    print(out)
if __name__=='__main__':
    main()
