#!/usr/bin/env python3
"""Positive pure-C and negative removed-feature JNI checks for the ablation."""
from __future__ import annotations
import argparse
import base64
import json
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
TRIPLES = ('x86_64-linux-gnu', 'aarch64-linux-gnu',
           'x86_64-w64-windows-gnu', 'aarch64-w64-windows-gnu',
           'x86_64-apple-macosx11.0.0', 'arm64-apple-macosx11.0.0')
C23 = r"""
constexpr int n = 3;
static_assert(n * 7 == 21);
enum { k = n + 5 };
int arr[k];
int *gdcc_ptr = nullptr;
[[maybe_unused]] static int helper(_BitInt(17) x) {
    typeof(x) y = x + 1;
    return _Generic(y, _BitInt(17): (int)y, default: 0);
}
int gdcc_c23(int x) {
    return helper(x) + (gdcc_ptr == nullptr) + sizeof(arr);
}
"""
C17 = r"""
enum { a = 3, b = a * 5 };
_Static_assert(b == 15, "constant evaluator");
static int values[b] = {1, 2, 3};
int gdcc_c17(int x) { return values[x % b] + __builtin_constant_p(b); }
"""
BLOCKS = r"""
int gdcc_availability(int x) {
    int (^b)(void) = ^{ return x + 1; };
    if (__builtin_available(macOS 11.0, *)) return b();
    return 0;
}
"""

def enc(arg: str) -> str:
    return base64.b64encode(arg.encode()).decode()

def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--native-lib', type=Path, required=True)
    p.add_argument('--clang', type=Path, required=True)
    p.add_argument('--out', type=Path, required=True)
    a = p.parse_args()
    out = a.out.resolve(); out.mkdir(parents=True, exist_ok=False)
    classes = out/'classes'; classes.mkdir()
    clang = str(a.clang.resolve(strict=True))
    native = str(a.native_lib.resolve(strict=True))
    cases = []
    def add(label, argv, good, obj):
        cases.append({'label': label, 'argv': argv, 'good': good,
                      'object': str(obj)})
    c23, c17, blocks = [out/name for name in ('c23.c','c17.c','blocks.c')]
    c23.write_text(C23,encoding='utf-8')
    c17.write_text(C17,encoding='utf-8')
    blocks.write_text(BLOCKS,encoding='utf-8')
    def cmd(src, dest, target=TRIPLES[0], opts=()):
        return [clang,'--no-default-config','-target',target,'-x','c',
                '-std=c23','-ffreestanding','-fno-stack-protector','-O2',
                *opts,'-c',str(src),'-o',str(dest)]
    for i, triple in enumerate(TRIPLES):
        obj=out/f'c23-{i}.o'; add(f'c23-{i}',cmd(c23,obj,triple),True,obj)
        obj=out/f'c17-{i}.o'; add(f'c17-{i}',cmd(c17,obj,triple,('-std=c17',)),True,obj)
    obj=out/'darwin-blocks.o'
    add('darwin-c-blocks',cmd(blocks,obj,TRIPLES[4],('-fblocks',)),True,obj)
    # Explicitly unsupported options must be rejected as ordinary errors
    # before using any specialized frontend. No output and no poisoning.
    bad = {
        'cxx': ('-x','c++','-std=c++20'),
        'objc': ('-x','objective-c'),
        'objcxx': ('-x','objective-c++'),
        'openmp': ('-fopenmp',),
        'openmp-simd': ('-fopenmp-simd',),
        'openacc': ('-fopenacc',),
        'bytecode': ('-fexperimental-new-constant-interpreter',),
        'cuda': ('-x','cuda'),
        'hip': ('-x','hip'),
        'sycl': ('-fsycl',),
        'hlsl': ('-x','hlsl'),
        'foreign-cpu': ('-target','riscv64-linux-gnu'),
        'pch': ('-include-pch','not-present.pch'),
        'modules': ('-fmodules',),
    }
    for label, opts in bad.items():
        dest=out/f'{label}.o'
        add(label,cmd(c23,dest,opts=opts),False,dest)
    obj=out/'after-errors.o'
    add('after-errors',cmd(c23,obj),True,obj)
    plan=out/'plan.tsv'
    plan.write_text(''.join('\t'.join([c['label'],'0','ok' if c['good'] else 'error',
                                     *[enc(arg) for arg in c['argv']]])+'\n' for c in cases))
    subprocess.run(['javac','-encoding','UTF-8','-d',str(classes),str(REPO/'probe-clang-jni/Probe.java')],check=True)
    protocol=out/'protocol.tsv'
    with (out/'java.log').open('w') as log:
        code=subprocess.run(['java','--enable-native-access=ALL-UNNAMED','-cp',str(classes),
                             'Probe',native,str(plan),str(protocol)],stdout=log,stderr=subprocess.STDOUT).returncode
    print((out/'java.log').read_text(encoding='utf-8',errors='replace'),end='')
    result={}
    if protocol.exists():
        for line in protocol.read_text().splitlines():
            f=line.split('\t')
            if len(f)==5 and f[0]=='JNI_RESULT':
                result[f[1]]={'code':int(f[2]),'can_run_again':f[3]=='true',
                              'diagnostics':base64.b64decode(f[4]).decode(errors='replace')}
    for c in cases:
        r=result.get(c['label'],{})
        obj=Path(c['object'])
        c['result']=r
        if c['good']:
            c['passed']=r.get('code')==0 and r.get('can_run_again') and obj.is_file() and obj.stat().st_size>0
        else:
            c['passed']=r.get('code',0)!=0 and r.get('can_run_again') and 'GDCC C-only:' in r.get('diagnostics','') and not obj.exists()
        print(c['label'], 'PASS' if c['passed'] else 'FAIL', r.get('code'),
              r.get('diagnostics','')[-500:],flush=True)
    passed=code==0 and all(c['passed'] for c in cases)
    (out/'summary.json').write_text(json.dumps({'passed':passed,'jvm_exit':code,'cases':cases},indent=2)+'\n')
    if not passed: raise SystemExit(1)

if __name__=='__main__': main()
