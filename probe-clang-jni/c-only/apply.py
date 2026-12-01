#!/usr/bin/env python3
"""Apply independently selectable C-only ablations to the pinned LLVM 20.1.8 source.

The driver/JNI contract is separately enforced by the bridge. Feature scripts
must perform real source transformations; a no-change feature fails.
"""
from __future__ import annotations
import argparse
import hashlib
import importlib.util
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
# Precise anchored modifications before broad, field-specific read pruning.
ORDER = ('bytecode', 'targets', 'objc', 'offload', 'parallel', 'cxx')

def inventory(root: Path) -> dict[str, str]:
    roots = ('clang/include', 'clang/lib', 'clang/utils/TableGen',
             'llvm/include', 'llvm/lib')
    suffixes = {'.cpp', '.c', '.h', '.hh', '.hpp', '.inc', '.def', '.td', '.cmake'}
    result = {}
    for sub in roots:
        for p in (root / sub).rglob('*'):
            if p.is_file() and (p.name == 'CMakeLists.txt' or p.suffix in suffixes):
                result[p.relative_to(root).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
    for name in ('clang/CMakeLists.txt', 'llvm/CMakeLists.txt'):
        p = root / name
        if p.is_file():
            result[name] = hashlib.sha256(p.read_bytes()).hexdigest()
    return result

def apply(root: Path, features: list[str] | tuple[str, ...]) -> dict:
    root = root.resolve(strict=True)
    names = tuple(x for x in ORDER if x in features)
    if not names or set(features) != set(names):
        raise ValueError(f'Expected nonempty subset of {ORDER}, got {features}')
    if not (root/'clang/include/clang/Basic/LangOptions.def').is_file():
        raise RuntimeError(f'Expected LLVM monorepo source root: {root}')
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))
    current = inventory(root)
    before = current.copy()
    records = []
    for name in names:
        path = HERE / f'patch_{name}.py'
        spec = importlib.util.spec_from_file_location('gdcc_c_only_' + name, path)
        if spec is None or spec.loader is None:
            raise RuntimeError(f'Cannot load {path}')
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        print(f'Applying C-only ablation: {name}', flush=True)
        detail = module.apply(root)
        updated = inventory(root)
        changes = [{'path': p, 'before_sha256': current.get(p), 'after_sha256': updated.get(p)}
                   for p in sorted(set(current) | set(updated)) if current.get(p) != updated.get(p)]
        if not changes:
            raise RuntimeError(f'Feature {name} did not modify source')
        record = {'feature': name, 'script_sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
                  'changed_file_count': len(changes), 'changes': changes,
                  'details': detail}
        records.append(record)
        print(f'Applied {name}: {len(changes)} changed files', flush=True)
        current = updated
    changed_paths = [p for p in sorted(set(before) | set(current)) if before.get(p) != current.get(p)]
    return {'features': list(names), 'records': records,
            'changed_paths': changed_paths, 'changed_files_total': len(changed_paths)}

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('root', type=Path)
    p.add_argument('--feature', action='append', choices=ORDER)
    p.add_argument('--out',type=Path)
    a=p.parse_args()
    result=apply(a.root,a.feature or ORDER)
    data=json.dumps(result,indent=2,ensure_ascii=False)+'\n'
    if a.out: a.out.write_text(data,encoding='utf-8')
    print(f"Total changed files: {result['changed_files_total']}",flush=True)
