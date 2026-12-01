#!/usr/bin/env python3
"""Measure actual stripped native ablation, including real LLVM/Clang map."""
from __future__ import annotations
import argparse,gzip,hashlib,json,shutil,zlib
from pathlib import Path
from attribute_modules import analyze

BASELINE_BYTES=73_567_248
BASELINE_SHA256='b5e9319035d1dccc2d5620c43a6cf3a6541362ebeffdfe5eca3990ac322651fc'
BASELINE_DEFLATE_BYTES=27_462_865

def main():
    p=argparse.ArgumentParser()
    p.add_argument('--native-lib',type=Path,required=True)
    p.add_argument('--metadata',type=Path,required=True)
    p.add_argument('--map',type=Path,required=True)
    p.add_argument('--out',type=Path,required=True)
    a=p.parse_args()
    a.out.mkdir(parents=True,exist_ok=False)
    md=json.loads(a.metadata.read_text())
    native=a.native_lib.resolve(strict=True)
    h=hashlib.sha256(); comp=zlib.compressobj(6,zlib.DEFLATED,-15)
    deflated=0
    with native.open('rb') as f:
        while chunk:=f.read(1<<20):
            h.update(chunk);deflated+=len(comp.compress(chunk))
    deflated+=len(comp.flush())
    assert h.hexdigest()==md['sha256'] and native.stat().st_size==md['stripped_bytes']
    for k,filename in [('raw_sections','raw-sections.json'),('stripped_sections','stripped-sections.json')]:
        (a.out/filename).write_text(json.dumps(md[k],indent=2)+'\n')
    with a.map.open('rb') as f,gzip.open(a.out/'jni-link.map.gz','wb',compresslevel=5) as out:
        shutil.copyfileobj(f,out)
    n=native.stat().st_size
    report={'features':md.get('c_only_features',[]),'changed_files':md.get('c_only_changed_files'),
            'native_file_bytes':n,'sha256':h.hexdigest(),'deflate_level6_bytes':deflated,
            'reference':{'run':'46575266276','host':'linux-x64','bytes':BASELINE_BYTES,
                         'sha256':BASELINE_SHA256,'deflate6_bytes':BASELINE_DEFLATE_BYTES},
            'saved_bytes':BASELINE_BYTES-n,'saved_percent':100*(BASELINE_BYTES-n)/BASELINE_BYTES,
            'deflate_saved_bytes':BASELINE_DEFLATE_BYTES-deflated}
    try:
        attr=analyze(a.out)
        (a.out/'module-attribution.json').write_text(json.dumps(attr,indent=2)+'\n')
        report['by_module']=attr['by_module']
        report['by_archive']=attr['by_archive']
        report['candidate_groups']={k:{'bytes':v['bytes'],'members':len(v['members'])}
                                    for k,v in attr['candidate_groups'].items()}
        report['map_accounting']='verified'
    except Exception as error:
        report['map_accounting']='failed; full compressed raw map retained'
        report['map_error']=repr(error)
    (a.out/'summary.json').write_text(json.dumps(report,indent=2)+'\n')
    print(json.dumps(report,indent=2),flush=True)

if __name__=='__main__':main()
