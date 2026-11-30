#!/usr/bin/env python3
"""File-backed section, static map, strip and linker ablation of the JNI probe.

The targets2 variant is a diagnostic shortcut, NOT a production compiler:
replace excluded TargetSelect registration entry points with no-ops to measure
the effects of not extracting backend archives. Real release builds must
configure LLVM_TARGETS_TO_BUILD=X86;AArch64 and rebuild consistently.
"""
from __future__ import annotations
import argparse, gzip, hashlib, json, os, re, shutil, struct, subprocess, sys, zipfile
from pathlib import Path
from collections import defaultdict

from audit_link_map import summarize_map

def run(args, log: Path | None = None, check=True, cwd=None):
    argv = list(map(str, args))
    print("+", subprocess.list2cmdline(argv), flush=True)
    p = subprocess.run(argv, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                       encoding="utf-8", errors="replace")
    if log:
        log.write_text(p.stdout, encoding="utf-8")
    if check and p.returncode:
        print(p.stdout[-6000:], flush=True)
        raise RuntimeError(f"command failed {p.returncode}: {argv[0]}")
    return p

def save(path, value):
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False)+"\n", encoding="utf-8")

def cstr(b):
    return b.split(b"\0",1)[0].decode("utf-8","replace")

def elf_group(name, typ, flags):
    if name.startswith((".debug", ".zdebug", ".gdb_index")): return "debug"
    if name in (".symtab", ".strtab", ".shstrtab", ".symtab_shndx"): return "static_symbols"
    if name.startswith((".rela", ".rel.", ".relr")): return "relocations"
    if name.startswith((".eh_frame", ".gcc_except", ".ARM.exidx", ".ARM.extab")): return "unwind_exception"
    if name in (".dynsym", ".dynstr", ".dynamic", ".hash", ".gnu.hash", ".interp") or name.startswith((".gnu.version", ".got", ".plt", ".init_array", ".fini_array")): return "loader_metadata"
    if flags & 4: return "code"
    if flags & 2: return "writable_data" if flags & 1 else "read_only_data"
    return "other_sections"

def read_sections(path):
    b=path.read_bytes(); n=len(b); rows=[]; supplemental={}
    def row(name,off,size,group,virtual=0):
        if size and (off < 0 or off+size>n): raise ValueError(f"invalid section range {name}: {off},{size},{n}")
        rows.append(dict(section=name,file_offset=off,file_bytes=size,virtual_bytes=virtual,group=group))
    if b[:4]==b"\x7fELF":
        assert b[4:6]==b"\x02\x01"
        shoff=struct.unpack_from("<Q",b,40)[0]
        ents,num,strings=struct.unpack_from("<HHH",b,58)
        def elfsec(i): return struct.unpack_from("<IIQQQQIIQQ",b,shoff+i*ents)
        if num==0:num=elfsec(0)[5]
        if strings==0xffff:strings=elfsec(0)[6]
        _,_,_,_,o,z,*_=elfsec(strings); names=b[o:o+z]
        for i in range(1,num):
            name,typ,flags,addr,off,size,*_=elfsec(i)
            name=cstr(names[name:])
            row(name,off,0 if typ==8 else size, "zero_fill" if typ==8 else elf_group(name,typ,flags),size)
        kind="elf"
    elif b[:2]==b"MZ":
        pe=struct.unpack_from("<I",b,60)[0]; assert b[pe:pe+4]==b"PE\0\0"
        machine,count,ts,sym,nsyms,optsz,flags=struct.unpack_from("<HHIIIHH",b,pe+4)
        off=pe+24+optsz
        for i in range(count):
            name,vs,va,raw,ptr,*_=struct.unpack_from("<8sIIIIIIHHI",b,off+40*i)
            name=cstr(name)
            g=(".text","code") if name==".text" else (name,
                "read_only_data" if name==".rdata" else "writable_data" if name==".data" else
                "unwind_exception" if name in (".pdata",".xdata") else "relocations" if name==".reloc" else
                "debug" if name.startswith(".debug") else "loader_metadata" if name in (".idata",".edata",".rsrc",".fptable") else "other_sections")
            row(name,ptr,raw,g[1],vs)
        if sym and nsyms and sym+nsyms*18+4<=n:
            end=sym+18*nsyms;z=struct.unpack_from("<I",b,end)[0]
            row("COFF symbols and strings",sym,18*nsyms+z,"static_symbols")
        supplemental.update(machine=hex(machine),coff_symbol_count=nsyms)
        kind="pe"
    elif b[:4]==b"\xcf\xfa\xed\xfe":
        ncmd=struct.unpack_from("<I",b,16)[0]; p=32; linkedit={}
        for _ in range(ncmd):
            cmd,sz=struct.unpack_from("<II",b,p)
            if cmd==0x19:
                _,_,seg,vm,vs,off,fs,mp,ip,ns,fl=struct.unpack_from("<II16sQQQQiiII",b,p)
                seg=cstr(seg)
                if seg=="__LINKEDIT":
                    row(seg,off,fs,"linkedit",vs)
                for i in range(ns):
                    name,sg,addr,z,o,align,reloff,nrel,flags,*_=struct.unpack_from("<16s16sQQIIIIIIII",b,p+72+i*80)
                    name=cstr(name); sg=cstr(sg)
                    zero=(flags&0xff) in (1,0xc,0x12)
                    g=("zero_fill" if zero else "debug" if sg=="__DWARF" or name.startswith("__debug") else
                       "code" if name=="__text" or name in ("__stubs","__stub_helper") else
                       "unwind_exception" if name in ("__unwind_info","__eh_frame","__gcc_except_tab") else
                       "read_only_data" if sg in ("__TEXT","__DATA_CONST","__AUTH_CONST") else
                       "writable_data" if sg.startswith(("__DATA","__AUTH")) else "other_sections")
                    row(sg+","+name,o,0 if zero else z,g,z)
            elif cmd==2:
                so,ns,st,ss=struct.unpack_from("<IIII",b,p+8)
                linkedit["symbol_table"]=ns*16;linkedit["string_table"]=ss
            elif cmd in (0x1d,0x26,0x29,0x80000033,0x80000034,0x2b,0x2e):
                o,z=struct.unpack_from("<II",b,p+8)
                linkedit[{0x1d:"code_signature",0x26:"function_starts",0x29:"data_in_code",0x80000033:"exports_trie",0x80000034:"chained_fixups",0x2b:"dylib_code_sign_drs",0x2e:"linker_optimization_hint"}[cmd]]=z
            elif cmd in (0x22,0x80000022):
                v=struct.unpack_from("<10I",b,p+8)
                for nm,j in zip(("rebase","bind","weak_bind","lazy_bind","export"),range(1,10,2)):linkedit["dyld_"+nm]=v[j]
            p+=sz
        supplemental["linkedit_subregions_not_additive"]=linkedit
        kind="macho"
    else: raise ValueError(f"Unknown library format: {path}")
    groups=defaultdict(int)
    spans=sorted((x["file_offset"],x["file_offset"]+x["file_bytes"],x["section"]) for x in rows if x["file_bytes"])
    for i,(a,z,name) in enumerate(spans):
        if i and a<spans[i-1][1]:raise ValueError(f"Overlapping sections {spans[i-1]}, {name}")
    for x in rows:groups[x["group"]]+=x["file_bytes"]
    groups["headers_padding_other"]=n-sum(groups.values())
    return {"format":kind,"file_bytes":n,"groups":dict(sorted(groups.items(),key=lambda i:-i[1])),
            "sections":rows,"supplemental":supplemental}

def zip_bytes(path, path_tmp):
    with zipfile.ZipFile(path_tmp,"w",compression=zipfile.ZIP_DEFLATED,compresslevel=6) as z:z.write(path,arcname=path.name)
    n=path_tmp.stat().st_size;path_tmp.unlink();return n

def parse_cache(path):
    result={}
    for line in path.read_text(encoding="utf-8",errors="replace").splitlines():
        m=re.match(r"^([^#/:][^:]*):[^=]+=(.*)$",line)
        if m:result[m[1]]=m[2]
    return result

def stub_object(out, cache, llvm_bin, kind):
    incl=Path(run([llvm_bin/("llvm-config.exe" if kind=="pe" else "llvm-config"),"--includedir"]).stdout.strip())
    cfg=incl/"llvm/Config"; allowed={"X86","AArch64"}; names=set(); targets=set()
    for filename,macro,suffixes in (
        ("Targets.def","LLVM_TARGET",("TargetInfo","Target","TargetMC")),
        ("AsmPrinters.def","LLVM_ASM_PRINTER",("AsmPrinter",)),
        ("AsmParsers.def","LLVM_ASM_PARSER",("AsmParser",)),
        ("Disassemblers.def","LLVM_DISASSEMBLER",("Disassembler",)),
        ("TargetMCAs.def","LLVM_TARGETMCA",("TargetMCA",))):
        p=cfg/filename
        if not p.is_file():continue
        for t in re.findall(r"^\s*"+macro+r"\s*\(\s*([A-Za-z0-9_]+)\s*\)",p.read_text(),re.M):
            if filename=="Targets.def":targets.add(t)
            if t not in allowed:
                names.update("LLVMInitialize"+t+suffix for suffix in suffixes)
    if not allowed<=targets or not names:raise RuntimeError(f"unexpected configured targets {sorted(targets)}")
    src=out/"excluded-registration-stubs.cpp"
    src.write_text("// Diagnostic only: production must rebuild LLVM for two targets.\n"+
                   "\n".join('extern "C" void '+n+'() {}' for n in sorted(names))+"\n")
    obj=out/("excluded-registration-stubs.obj" if kind=="pe" else "excluded-registration-stubs.o")
    cxx=cache["CMAKE_CXX_COMPILER"]
    args=[cxx,"/nologo","/c","/O2","/MT","/Fo"+str(obj),src] if kind=="pe" else [cxx,"-c","-O2","-fPIC","-fvisibility=hidden","-o",obj,src]
    if kind=="macho" and cache.get("CMAKE_OSX_ARCHITECTURES"):args += ["-arch",cache["CMAKE_OSX_ARCHITECTURES"]]
    run(args,out/"stubs-compile.log")
    save(out/"target-registration-ablation.json",{"configured_targets":sorted(targets),"retained_targets":sorted(allowed),"stubs":sorted(names)})
    return obj

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--build",type=Path,required=True);p.add_argument("--out",type=Path,required=True)
    p.add_argument("--llvm-bin",type=Path,required=True);p.add_argument("--host",required=True)
    a=p.parse_args();build=a.build.resolve();out=a.out.resolve();out.mkdir(exist_ok=False,parents=True)
    llvm=a.llvm_bin.resolve();kind={"linux":"elf","windows":"pe","macos":"macho"}[a.host.split("-")[0]]
    name={"elf":"libgdcc_jni_probe.so","pe":"gdcc_jni_probe.dll","macho":"libgdcc_jni_probe.dylib"}[kind]
    lib=build/"lib"/name; assert lib.is_file()
    cache=parse_cache(build/"CMakeCache.txt"); orig=cache.get("CMAKE_SHARED_LINKER_FLAGS","")
    linker_map=build/"jni-link.map"; assert linker_map.is_file()
    exe=".exe" if kind=="pe" else ""
    metrics={};best=None
    def measure_file(path, directory, tag):
        if kind=="macho":run(["codesign","--force","--sign","-",path],directory/(tag+"-codesign.log"))
        res=read_sections(path)
        with path.open("rb") as f:res["sha256"]=hashlib.file_digest(f,"sha256").hexdigest()
        res["deflated_zip_bytes"]=zip_bytes(path,directory/"temp.zip")
        save(directory/(tag+"-sections.json"),res)
        return {"bytes":res["file_bytes"],"zip_bytes":res["deflated_zip_bytes"],"groups":res["groups"]}
    def measure_variant(label, use=True):
        nonlocal best
        d=out/label; d.mkdir()
        raw=d/name; shutil.copy2(lib,raw)
        if linker_map.is_file():
            with linker_map.open("rb") as f,gzip.open(d/"jni-link.map.gz","wb",compresslevel=5) as g:shutil.copyfileobj(f,g)
            try:save(d/"map-summary.json",summarize_map(linker_map,kind))
            except Exception as e: (d/"map-error.log").write_text(str(e))
        t={"status":"linked","raw":measure_file(raw,d,"raw")}
        debug=d/("debug-stripped-"+name); shutil.copy2(raw,debug)
        compact=d/("compact-"+name); shutil.copy2(raw,compact)
        if kind=="macho":
            ds=run(["/usr/bin/strip","-S",debug],d/"strip-debug.log",check=False)
            st=run(["/usr/bin/strip","-S","-x",compact],d/"strip-compact.log",check=False)
        else:
            ds=run([llvm/("llvm-strip"+exe),"--strip-debug",debug],d/"strip-debug.log",check=False)
            st=run([llvm/("llvm-strip"+exe),"--strip-unneeded",compact],d/"strip-compact.log",check=False)
        if ds.returncode==0:t["debug_stripped"]=measure_file(debug,d,"strip-debug")
        if st.returncode==0:t["compact"]=measure_file(compact,d,"strip-compact")
        else:compact=raw;t["strip_error"]=st.returncode
        if use and (best is None or compact.stat().st_size<best[1]):
            best=(compact,compact.stat().st_size,label)
        metrics[label]=t; save(out/"size-summary.json",{"host":a.host,"variants":metrics})
    def relink(label, flags, use=True):
        print("\n=== relink",label,"===",flush=True)
        log=out/(label+"-build.log")
        p=run(["cmake","-S",cache["CMAKE_HOME_DIRECTORY"],"-B",build,"-D"+"CMAKE_SHARED_LINKER_FLAGS="+orig+" "+flags],out/(label+"-configure.log"),check=False)
        if p.returncode==0:
            p=run(["cmake","--build",build,"--verbose","--parallel","2"],log,check=False)
        if p.returncode:
            metrics[label]={"status":"link_failed","exit_code":p.returncode}
            save(out/"size-summary.json",{"host":a.host,"variants":metrics})
            return False
        measure_variant(label,use);return True
    measure_variant("baseline")
    gc={"elf":"-Wl,--gc-sections,--icf=safe","macho":"-Wl,-dead_strip,-dead_strip_dylibs","pe":"/OPT:REF /OPT:ICF"}[kind]
    relink("gc",gc)
    # Make a diagnostic target2 ablation with explicit empty registrations,
    # leaving all real X86/AArch64 functions resolved by their stock archives.
    # Link failure (e.g. a real excluded backend is referenced) is reported.
    try:
        obj=stub_object(out,cache,llvm,kind)
        relink("gc-targets2",gc+' "'+obj.as_posix()+'"')
    except Exception as e:metrics["gc-targets2"]={"status":"ablation_failed","error":str(e)}
    if kind=="elf":
        # This requires newer glibc loaders; report only, do not choose it
        # as the default for GDCC's broadly compatible Linux host artifact.
        relink("gc-relr",gc+" -Wl,-z,pack-relative-relocs",use=False)
    compact=out/"compact";compact.mkdir();shutil.copy2(best[0],compact/name)
    summary={"host":a.host,"variants":metrics,"selected_for_smoke":{"variant":best[2],"bytes":best[1],"file":str(compact/name)},
             "targets2_scope":"diagnostic registration no-ops; production must rebuild with LLVM_TARGETS_TO_BUILD=X86;AArch64"}
    save(out/"size-summary.json",summary)
    print(json.dumps(summary,indent=2,ensure_ascii=False),flush=True)

if __name__=="__main__":main()
