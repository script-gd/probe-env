#!/usr/bin/env python3
"""Account stripped ELF size from LLD input sections, including ThinLTO origin names.

Attribution is to *emitting object*; it is not a removable size estimate.
No symbol-size summation or namespace inference is necessary for available
maps. Unknown/pooled/synthesized bytes are reported, never allocated pro rata.
"""
from __future__ import annotations
import argparse
import collections as C
import csv
import gzip
import json
import re
from pathlib import Path

ROW = re.compile(r'^\s*([\da-fA-F]+)\s+([\da-fA-F]+)\s+([\da-fA-F]+)\s+(\d+)( +)(.*)$')
ARCHIVE = re.compile(r'(?:^|[/.])(lib[^./() ]+\.a)\(([^()]*)\)(?:\.o)?$')
LTO_OFFSET = re.compile(r' at \d+$')

CLANG_CORE = {'Sema','AST','CodeGen','Driver','Basic','Frontend','Parse','Lex','Serialization'}
LLVM_OPT = {'Analysis','Passes','ipo','IPO','ScalarOpts','InstCombine','AggressiveInstCombine','TransformUtils','Vectorize','Instrumentation','ProfileData','ObjCARCOpts','Coroutines','SandboxIR','CFGuard'}
LLVM_BACKEND = {'CodeGen','CodeGenTypes','AsmPrinter','SelectionDAG','GlobalISel','Target','MC','MCParser','MCDisassembler','MCA','CGData'}
LLVM_IR = {'Core','IRReader','IRPrinter','BitReader','BitWriter','BitstreamReader','AsmParser','Linker'}
LLVM_SUPPORT = {'Support','TargetParser','Demangle','Option','Remarks','Extensions'}
LLVM_OBJECT = {'Object','BinaryFormat','TextAPI','Symbolize'}

def classify_file(obj, input_sec, out_sec):
    m = ARCHIVE.search(obj)
    if m:
        archive, member = m.groups()
        member = LTO_OFFSET.sub('', member)
        return archive, member, 'archive_provenance'
    if obj.endswith('bridge.cpp.o'):
        return 'JNI glue','bridge.cpp.o','direct_object'
    if obj == '<internal>':
        if out_sec in ('.rodata','.data.rel.ro','.data') and input_sec.startswith(('.rodata.str','.rodata.cst','.data.rel.ro')):
            return '<merged constants>','<linker pooled>','pooled_unknown_origin'
        if out_sec.startswith(('.rela','.rel.','.relr')):
            return '<dynamic relocations>','<linker synthesized>','linker_synthetic'
        if out_sec in ('.eh_frame_hdr',):
            return '<unwind index>','<linker synthesized>','linker_synthetic'
        return '<other linker synthesized>','<linker synthesized>','linker_synthetic'
    if re.fullmatch(r'(?:crt(?:begin|end)S|crti|crtn|Scrt1|crt1)\.o',obj.rsplit('/',1)[-1]):
        return 'Host CRT',obj.rsplit('/',1)[-1],'direct_object'
    return '<unknown object provenance>',obj,'unknown'

def group(a):
    if a.startswith('libclang') and a.endswith('.a'):
        k=a[len('libclang'):-2]
        return 'Clang '+(k if k in CLANG_CORE else 'other')
    if a.startswith('libLLVM') and a.endswith('.a'):
        k=a[len('libLLVM'):-2]
        if k.startswith('X86'): return 'LLVM X86'
        if k.startswith('AArch64'): return 'LLVM AArch64'
        if k in LLVM_OPT: return 'LLVM optimizer/analysis'
        if k in LLVM_BACKEND: return 'LLVM common backend/MC'
        if k in LLVM_IR: return 'LLVM IR/core'
        if k in LLVM_SUPPORT: return 'LLVM support/target parser'
        if k in LLVM_OBJECT or k.startswith('DebugInfo'): return 'LLVM object/debug'
        if k=='LTO': return 'LLVM LTO'
        return 'LLVM other integration'
    if a.startswith('liblld'):
        k=a[len('liblld'):-2]
        if k in ('ELF','COFF','MinGW','MachO','Common'): return 'LLD '+k
        return 'LLD other'
    return a

# Conservative disjoint filename selection; report candidate footprints only.
# Names can contain common C implementation (static asserts, target ABI mangling,
# C23 expressions, builtin extensions); they are not dead-code estimates.
ARCHES_UNSUPPORTED = {
    'AMDGPU','ARC','ARM','AVR','BPF','CSKY','DirectX','Hexagon','Lanai','LoongArch',
    'M68k','MSP430','Mips','MIPS','NVPTX','PNaCl','PPC','RISCV','SPIR','SPIRV',
    'Sparc','SystemZ','TCE','VE','Wasm','WebAssembly','XCore','Xtensa'
}
CPP_DIRECT = {
    'ASTConcept','CXXInheritance','DeclCXX','DeclFriend','DeclTemplate','ExprConcepts','ExprCXX',
    'ItaniumCXXABI','ItaniumMangle','MicrosoftCXXABI','MicrosoftMangle','Mangle',
    'StmtCXX','TemplateBase','TemplateName','TemplateArgumentHasher','ParseCXXInlineMethods',
    'ParseDeclCXX','ParseExprCXX','ParseTemplate','ParseTentative','SemaAccess',
    'SemaCXXScopeSpec','SemaConcept','SemaCoroutine','SemaDeclCXX','SemaExceptionSpec',
    'SemaExprCXX','SemaLambda','SemaOverload','SemaTemplate','SemaTemplateDeduction',
    'SemaTemplateDeductionGuide','SemaTemplateInstantiate','SemaTemplateInstantiateDecl',
    'SemaTemplateVariadic','CGCXX','CGCXXABI','CGClass','CGCoroutine','CGDeclCXX',
    'CGException','CGExprCXX','CGVTT','CGVTables','VTableBuilder','VTTBuilder','CXXABI','CXXRecordDecl'
}
# AST interpreter lives in libclangAST, and the original source member paths
# are often basenames: explicit names only, supplemented by a checked list below.
# Exact basename set from pinned llvmorg-20.1.8
# clang/lib/AST/CMakeLists.txt's ByteCode/*.cpp entries.
# Unique within clangAST's source list, so no guessing needed.
INTERP_DIRECT = {
    'BitcastBuffer','ByteCodeEmitter','Compiler','Context','Descriptor','Disasm',
    'EvalEmitter','Frame','Function','FunctionPointer','InterpBuiltin',
    'InterpBuiltinBitCast','Floating','EvaluationResult','DynamicAllocator','Interp',
    'InterpBlock','InterpFrame','InterpStack','InterpState','Pointer','PrimType',
    'Program','Record','Source','State','MemberPointer','InterpShared',
}
def candidates(a,m):
    if not a.startswith('libclang'): return None
    base=m.rsplit('/',1)[-1]
    stem=re.sub(r'\.(?:cpp|c|cc|cxx|S)\.o$','',base)
    # Never infer from symbols or namespaces.
    if a=='libclangAST.a' and (('/Interp/' in m or m.startswith('Interp/')) or stem in INTERP_DIRECT):
        return 'AST bytecode interpreter named TUs'
    if 'ObjC' in stem or stem=='ParseObjc':
        return 'ObjC-named TUs'
    if 'OpenMP' in stem or 'OpenACC' in stem:
        return 'OpenMP/OpenACC-named TUs'
    if 'OpenCL' in stem or 'CUDA' in stem or 'HLSL' in stem or 'SYCL' in stem or 'HIP' in stem or 'SPIR' in stem:
        return 'Other language/offload-named TUs'
    # Same basename of e.g. ARM.cpp in Clang Basic, Driver, CodeGen is a
    # supported frontend target tuning module; target-specific only if checked.
    if stem in ARCHES_UNSUPPORTED or (stem.startswith('Sema') and stem[4:] in ARCHES_UNSUPPORTED):
        return 'Unsupported CPU/frontend target-named TUs'
    if stem in CPP_DIRECT or stem.startswith(('SemaTemplate','SemaCXX','SemaCoroutine','SemaLambda','SemaConcept','ParseCXX','CGCXX')):
        return 'C++-related named TUs'
    return None

def sort_counter(c): return dict(sorted(c.items(),key=lambda kv:(-kv[1],kv[0])))

def analyze(root:Path):
    stripped=json.loads((root/'stripped-sections.json').read_text())
    raw=json.loads((root/'raw-sections.json').read_text())
    sizes={x['section']:x['file_bytes'] for x in stripped['sections'] if x['file_bytes']>0}
    number_groups={x['section']:x['group'] for x in stripped['sections']}
    # strip regenerates .shstrtab; .symtab/.strtab disappear and are not counted.
    outputs={}
    by_sec=C.Counter()
    direct=C.Counter()
    archives=C.Counter()
    objects=C.Counter()
    group_sections=C.defaultdict(C.Counter)
    archive_sections=C.defaultdict(C.Counter)
    object_sections=C.defaultdict(C.Counter)
    candidate_objects=C.defaultdict(C.Counter)
    confidence=C.Counter()
    unknown=C.Counter()
    raw_map_outputs={}
    skipped=C.Counter()
    rows=C.Counter()
    issues=[]
    lto_origins=C.defaultdict(set)
    previous_end=None
    out_sec=None
    n=0
    def credit(a,m,method,s,b):
        archives[a]+=b
        g=group(a)
        direct[g]+=b
        by_sec[s]+=b
        group_sections[g][s]+=b
        archive_sections[a][s]+=b
        confidence[method]+=b
        objects[(a,m)]+=b
        object_sections[(a,m)][s]+=b
        if method=='unknown': unknown[m]+=b
        cand=candidates(a,m)
        if cand: candidate_objects[cand][(a,m)]+=b
    with gzip.open(root/'jni-link.map.gz','rt',encoding='utf-8',errors='strict') as f:
        for n,line in enumerate(f,1):
            if n==1 and 'VMA' in line: continue
            if not line.strip(): continue
            mm=ROW.match(line.rstrip('\n'))
            if not mm:
                issues.append(f'Unparsed line {n}: {line[:160]}'); continue
            vma,lma,size=int(mm[1],16),int(mm[2],16),int(mm[3],16)
            nspace=len(mm[5]); data=mm[6]
            if nspace==1:
                out_sec=data
                if data in raw_map_outputs: issues.append(f'Duplicate output section {data}')
                raw_map_outputs[data]=(vma,size)
                previous_end=vma
                rows['output_sections']+=1
                continue
            if nspace==17: # symbols overlap parent input sections; NEVER sum.
                rows['symbol_rows_ignored']+=1
                continue
            if nspace!=9:
                issues.append(f'Unrecognized row level {n}: {nspace}'); continue
            rows['input_sections']+=1
            if size==0: continue
            if out_sec not in sizes or out_sec=='.shstrtab':
                skipped[out_sec]+=size
                continue
            v0,orig_size=raw_map_outputs[out_sec]
            if orig_size!=sizes[out_sec]:
                issues.append(f'Unexpected map/ELF size mismatch for {out_sec}: {orig_size} vs {sizes[out_sec]}')
            if vma < previous_end:
                issues.append(f'Overlapping input rows at {n} {out_sec}: 0x{vma:x} vs prior end 0x{previous_end:x}')
            if not(v0<=vma<=vma+size<=v0+orig_size):
                issues.append(f'Input outside output section at {n} {out_sec}')
            previous_end=vma+size
            if ':(' not in data or not data.endswith(')'):
                issues.append(f'Unparseable input-section path at {n}: {data[:120]}')
                credit('<unknown object provenance>',data,'unknown',out_sec,size)
                continue
            obj,in_sec=data.rsplit(':(',1)
            am=ARCHIVE.search(obj)
            if am and LTO_OFFSET.search(am[2]):
                m0=LTO_OFFSET.sub('',am[2])
                lto_origins[am[1],m0].add(LTO_OFFSET.search(am[2])[0])
            in_sec=in_sec[:-1]
            a,m,method=classify_file(obj,in_sec,out_sec)
            credit(a,m,method,out_sec,size)
    for s,size in sizes.items():
        if s=='.shstrtab':
            credit('<stripped section-name table>','<strip metadata>','strip_metadata',s,size)
            continue
        if s not in raw_map_outputs:
            issues.append(f'Actual output not in map: {s}')
            credit('<unmapped section>','<unmapped>','unknown',s,size)
            continue
        rem=size-by_sec[s]
        if rem<0:
            issues.append(f'Overcount {s}: {by_sec[s]} vs {size}')
        elif rem:
            credit('<section gaps/padding>','<alignment or unassigned residual>','padding_residual',s,rem)
    headers=stripped['file_bytes']-sum(sizes.values())
    credit('<ELF headers/file padding>','<not part of section>','header_padding','<file headers/gaps>',headers)
    assert sum(archives.values())==stripped['file_bytes'],(sum(archives.values()),stripped['file_bytes'])
    assert sum(direct.values())==stripped['file_bytes']
    conflicting_lto_origins={
        f'{arc}({mem})':sorted(offsets) for (arc,mem),offsets in lto_origins.items()
        if len(offsets)>1
    }
    if conflicting_lto_origins:
        issues.append(f'Ambiguous original archive member basename: {conflicting_lto_origins}')
    summary_path=root/'map-summary.json'
    checked_old_summary=summary_path.exists()
    if checked_old_summary:
        old=json.loads(summary_path.read_text())
        normalized=C.Counter()
        for k,v in old['by_archive'].items():
            normalized[k.replace('libgdcc_jni_probe.so.lto.','')]+=v
        for k,v in archives.items():
            if k.startswith('lib') or k=='JNI glue':
                old_key='bridge.cpp.o' if k=='JNI glue' else k
                if normalized[old_key]!=v:
                    issues.append(f'Archive summary discrepancy for {k}: {v} vs {normalized[old_key]}')
    assert not issues, f'{len(issues)} map consistency issues: {issues[:10]}'
    candidate_list={}
    for k,vs in candidate_objects.items():
        candidate_list[k]={'bytes':sum(vs.values()),'members':[{'archive':a,'member':m,'bytes':sz,'sections':sort_counter(object_sections[(a,m)])} for (a,m),sz in sorted(vs.items(),key=lambda kv:-kv[1])]}
    return {
        'stripped_bytes':stripped['file_bytes'],
        'raw_bytes':raw['file_bytes'],
        'rows':dict(rows),
        'duplicate_archive_member_offsets':conflicting_lto_origins,
        'archive_totals_match_prior_raw_map_summary':checked_old_summary,
        'consistency_issues':issues,
        'file_bytes_by_section':sort_counter(by_sec),
        'section_groups':number_groups,
        'skipped_raw_sections':sort_counter(skipped),
        'zero_fill_virtual_bytes':sum(x['virtual_bytes'] for x in stripped['sections'] if x['file_bytes']==0),
        'by_module':sort_counter(direct),
        'by_archive':sort_counter(archives),
        'by_provenance_method':sort_counter(confidence),
        'module_sections':{k:sort_counter(group_sections[k]) for k in sort_counter(direct)},
        'archive_sections':{k:sort_counter(archive_sections[k]) for k in sort_counter(archives)},
        'objects':[{'archive':a,'member':m,'bytes':sz,'sections':sort_counter(object_sections[(a,m)])} for (a,m),sz in sorted(objects.items(),key=lambda kv:(-kv[1],kv[0])) if not a.startswith('<')],
        'unidentified_objects':sort_counter(unknown),
        'candidate_groups':candidate_list,
        'accounting': 'Only final mapped input section bytes in on-disk output sections; symbol rows ignored. Archive names preserved by ThinLTO. LTO inlining/imports attributed to receiving object. Shared linker data and gaps not allocated to modules. .shstrtab taken from stripped ELF metadata.',
    }

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--source',type=Path,default=Path(__file__).parent/'source-size')
    parser.add_argument('--output',type=Path,default=Path(__file__).parent)
    args=parser.parse_args()
    result={}
    for v in ('Os-thin','Os-none'):
        result[v]=analyze(args.source/v/'source-size')
    args.output.mkdir(parents=True,exist_ok=True)
    (args.output/'module-attribution.json').write_text(json.dumps(result,indent=2)+'\n')
    for key,filename in [('by_module','modules.csv'),('by_archive','archives.csv')]:
        all_entries=set(result['Os-thin'][key])|set(result['Os-none'][key])
        with open(args.output/filename,'w',newline='') as f:
            w=csv.writer(f); w.writerow(['module','Os_thin_bytes','Os_none_bytes','difference_bytes','Os_thin_pct'])
            for name in sorted(all_entries,key=lambda n:-result['Os-thin'][key].get(n,0)):
                t,o=[result[v][key].get(name,0) for v in ('Os-thin','Os-none')]
                w.writerow([name,t,o,t-o,round(100*t/result['Os-thin']['stripped_bytes'],4)])
    for v,r in result.items():
        with open(args.output/(v+'-objects.csv'),'w',newline='') as f:
            w=csv.writer(f);w.writerow(['archive','member','file_bytes','text_bytes','rodata_bytes','eh_frame_bytes','data_rel_ro_bytes'])
            for x in r['objects']:
                w.writerow([x['archive'],x['member'],x['bytes'],*(x['sections'].get(k,0) for k in ('.text','.rodata','.eh_frame','.data.rel.ro'))])
    print(json.dumps({v:{k:r[k] for k in ('stripped_bytes','by_module','by_provenance_method','unidentified_objects','consistency_issues')} for v,r in result.items()},indent=2))
if __name__=='__main__': main()
