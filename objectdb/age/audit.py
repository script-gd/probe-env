#!/usr/bin/env python3
"""Validate native archives and rebuild the aggregate CSVs in evidence/."""
import csv
import hashlib
import json
import re
import zipfile
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from itertools import product

import summary as stats

HERE = Path(__file__).resolve().parent
ROOT = HERE / 'evidence'
TARGETS = ('linux-x64', 'linux-arm64', 'windows-x64', 'windows-arm64', 'macos-x64', 'macos-arm64')
PASSES = 12
RUNS = 5


def require(condition, message):
    if not condition:
        raise ValueError(message)


def verify(root, target, meta, commit):
    path = ROOT / (target + '.zip')
    require(hashlib.sha256(path.read_bytes()).hexdigest() == meta['sha256'], path)
    stems = {f'p{p}-r{r}' for p, r in product(stats.RATES, range(1, RUNS+1))}
    expected = {s + ext for s in stems for ext in ('.csv', '.log')}
    with zipfile.ZipFile(path) as z:
        for name in sorted(expected | {'summary.csv', 'machine.json'}):
            (root / name).write_bytes(z.read(name))
    machine = json.loads((root / 'machine.json').read_text(encoding='utf-8'))
    require(machine['commit']==commit and machine['target']==target, 'unexpected source or machine')
    wanted = list(stats.summarize(root, RUNS))
    with (root / 'summary.csv').open(encoding='utf-8', newline='') as f:
        actual = list(csv.reader(f))
    require(actual == [list(stats.SUMMARY_FIELDS)] + [list(map(str, row)) for row in wanted],
            target + ' native summary differs')
    cpu = re.search(r'^Model name:\s*(.+)$', machine['cpu'], re.M)
    engine = 'os_unfair_lock' if target.startswith('macos') else 'atomic_bool_cas'
    histories = []
    # Ratios of wall times in the same process, workload, and round.
    comparisons = []
    for pct in stats.RATES:
        runs=[]
        for run in range(1, RUNS+1):
            stem=root / f'p{pct}-r{run}'
            _, times = stats.read_run(stem.with_suffix('.csv'), pct, run, PASSES)
            runs.append(times)
            log = stem.with_suffix('.log').read_text()
            require('engine_lock='+engine in log and 'passes='+str(PASSES) in log, stem)
            fields=dict(re.findall(r'(\w+)=(\S+)',log))
            histories.append([target,pct,run,*(fields[k] for k in (
                'issued','expired','live','permanent','reused','sample_slots','capacity',
                'ext_cas_retries','busy_failures'))])
        for mode in stats.MODES:
            # Same ID sample sorted vs shuffled, within each process.
            ratio = [t['random',mode,r] / t['ordered',mode,r] for t,r in product(runs,stats.ROUNDS)]
            comparisons.append([target,pct,mode,f'{median(ratio):.6f}',sum(x>1 for x in ratio)])
    machine_row = [target,engine,cpu[1] if cpu else machine['cpu'],machine['platform'],
                   machine['image'],machine['godot'],machine['sha256']]
    print(target,'verified',len(wanted),'groups of',RUNS*len(stats.ROUNDS),'samples')
    return machine_row, [[target,engine,*row] for row in wanted], histories, comparisons


def neighbors(root, target):
    """Stratify handle samples by whether the opposite predicate ran just before."""
    for pct, workload in product(stats.RATES,stats.WORKLOADS):
        for mode,opposite in [('handle','handle_null'),('handle_null','handle')]:
            by_previous = {True: [], False: []}
            for run in range(1,RUNS+1):
                with (root / f'p{pct}-r{run}.csv').open(encoding='utf-8',newline='') as f:
                    rows=list(csv.DictReader(f))
                for i,row in enumerate(rows):
                    if row['mode'] != mode or row['workload'] != workload:
                        continue
                    adjacent = bool(i and rows[i-1]['mode']==opposite and
                                    rows[i-1]['workload']==workload and
                                    rows[i-1]['round']==row['round'])
                    by_previous[adjacent].append(int(row['wall_ns']) / int(row['queries']))
            warmed,other = by_previous[True], by_previous[False]
            require(len(warmed)==RUNS and len(other)==RUNS*19,'handle neighbor imbalance')
            yield [target,pct,workload,mode,len(warmed),len(other),
                   f'{1000/median(warmed):.4f}',f'{1000/median(other):.4f}']


def main():
    source = json.loads((ROOT/'source.json').read_text())
    require(set(source['targets'])==set(TARGETS), 'need all six platforms')
    machines = [['target','engine_lock','cpu','platform','image','godot','executable_sha256']]
    summary = [['target','engine_lock',*stats.SUMMARY_FIELDS]]
    histories = [['target','pct','run','issued','expired','live','permanent','reused','sample_slots',
                  'capacity','ext_cas_retries','busy_failures']]
    compare = [['target','pct','mode','ordered_throughput_over_random','ordered_faster_rounds']]
    adjacent = [["target","pct","workload","mode","adjacent_n","other_n","adjacent_million_per_s","other_million_per_s"]]
    for target in TARGETS:
        with TemporaryDirectory() as tmp:
            m,s,h,c=verify(Path(tmp),target,source['targets'][target],
                              source['targets'][target].get('commit',source['commit']))
            adjacent.extend(neighbors(Path(tmp),target))
            machines.append(m)
            summary.extend(s)
            histories.extend(h)
            compare.extend(c)
    # Check that even slot cardinality agrees across compilers for each seed.
    for pct,run in product(stats.RATES,range(1,RUNS+1)):
        same=[row[3:9] for row in histories[1:] if row[1:3]==[pct,run]]
        require(len(same)==6 and all(x==same[0] for x in same), 'history divergence')
    for name,data in [('summary',summary),('machines',machines),('history',histories),('ordering',compare),('neighbors',adjacent)]:
        with (ROOT/(name+'.csv')).open('w',encoding='utf-8',newline='') as out:
            csv.writer(out,lineterminator='\n').writerows(data)


if __name__=='__main__':
    main()
