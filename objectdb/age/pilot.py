"""Audit the original rotation pilot separately and extract its order diagnostic."""
from pathlib import Path
import csv
import io
import json
import re
import hashlib
import zipfile
from tempfile import TemporaryDirectory
from audit import require, stats, TARGETS, ROOT, RUNS, PASSES


def extract():
    root = ROOT / 'pilot'
    src = json.loads((root / 'source.json').read_text())
    yield ['actions_run','artifact','target','cpu','pct','process','round',
           'predecessor_in_random_block','mode','queries','wall_ns']
    for t in TARGETS:
        archive = root / (t + '.zip')
        require(hashlib.sha256(archive.read_bytes()).hexdigest()==src['targets'][t]['sha256'], t)
        with zipfile.ZipFile(archive) as z, TemporaryDirectory() as tmp:
            meta = json.loads(z.read('machine.json'))
            cpu = re.search(r'^Model name:\s*(.+)$',meta['cpu'],re.M)
            require(meta['commit']==src['commit'] and meta['target']==t, t)
            for pct in stats.RATES:
                for i in range(1,RUNS+1):
                    stem = f'p{pct}-r{i}'
                    path = Path(tmp) / (stem+'.log')
                    path.write_bytes(z.read(stem+'.log'))
                    stats.check_log(path,pct)
                    rows = list(csv.DictReader(io.StringIO(z.read(stem+'.csv').decode())))
                    keys = {(r['workload'],r['mode'],int(r['round'])) for r in rows}
                    require(keys==stats.EXPECTED and len(rows)==len(keys), stem)
                    for j,r in enumerate(rows):
                        n = PASSES*stats.N
                        hits = n*(pct if r['mode'].endswith('_null') else 100-pct)//100
                        require(int(r['pct'])==pct and int(r['run'])==i and int(r['hits'])==hits and
                                int(r['queries'])==n and int(r['passes'])==PASSES and int(r['wall_ns'])>0,stem)
                        if pct==90 and r['workload']=='random' and r['mode']=='handle':
                            prev = rows[j-1]
                            pred = (prev['mode'] if j and prev['workload']==r['workload'] and
                                    prev['round']==r['round'] else 'start')
                            yield [src['run'],src['targets'][t]['artifact_id'],t,cpu[1] if cpu else meta['cpu'],
                                   90,i,r['round'],pred,'handle',n,r['wall_ns']]


if __name__=='__main__':
    data=list(extract())
    require(len(data)==601,'pilot rows')
    with (ROOT/'pilot.csv').open('w',encoding='utf-8',newline='') as f:
        csv.writer(f,lineterminator='\n').writerows(data)
    print('Verified 6 pilot archives. Extracted 600 diagnostics.')
