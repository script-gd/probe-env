"""Reproduce on a native GitHub-hosted runner. No Godot source changes."""
import hashlib
import json
import os
import platform
import shutil
import subprocess as sp
import sys
import zipfile
from pathlib import Path

ASSETS = {
    "linux-arm64": [
        "linux.arm64",
        "0d9b5588338eec74d190e0b48f2c5667a67dbfc6571be2ef1372a1363fdda8eb"
    ],
    "linux-x64": [
        "linux.x86_64",
        "df6cc1aa1dab73ae61bfe9607a4cbcd8e9d8312f1c2792bc7234c2c3bb3b8893"
    ],
    "macos-arm64": [
        "macos.arm64",
        "dfeed8673bc0795672fd895cec7ec0b0a7fe11185b1bff75cfe9883af6f1868a"
    ],
    "macos-x64": [
        "macos.x86_64",
        "257f25b6b488a922db01ada7bb417284d77b8655cde27bb7f52a2835db39fdde"
    ],
    "windows-x64": [
        "win64.exe",
        "a7e86c1dcbf8a1846f5f26c3d35a2bdd222459b5fc74c52f13f4422941e38001"
    ],
    "windows-arm64": [
        "windows_arm64.exe",
        "3fa3b3305fc8b419947a8e08a9cba71dd373ad1787434cc4999577090b633af5"
    ]
}
ROOT = Path(__file__).resolve().parent
os.chdir(ROOT)
target = sys.argv[1]
system, arch = target.split('-')
expected = {'Windows':'windows','Linux':'linux','Darwin':'macos'}[platform.system()]
native = os.getenv('RUNNER_ARCH', platform.machine()).lower()
native = {'amd64':'x64','x86_64':'x64','aarch64':'arm64'}.get(native,native)
if expected != system or native != arch:
    raise SystemExit(f'Expected native {target}, got {expected}-{native}')
out, rt = ROOT/'results', ROOT/'runtime'
out.mkdir(exist_ok=True)
rt.mkdir(exist_ok=True)
(rt/'.gdignore').touch()
(out/'.gdignore').touch()
env = os.environ.copy()
def call(*args, **kw):
    print('+', *args, flush=True)
    return sp.run(args, env=env, check=True, timeout=300, **kw)
def digest(path):
    with path.open('rb') as f:
        h=hashlib.sha256()
        for block in iter(lambda:f.read(1048576),b''):
            h.update(block)
        return h.hexdigest()
asset, sha = ASSETS[target]
name = 'Godot_v4.8-stable_'+asset
archive = rt/(name+'.zip')
if not archive.is_file() or digest(archive)!=sha:
    call('curl','-fsSL','--retry','3','--max-time','240','-o',archive,
         'https://github.com/godotengine/godot-builds/releases/download/4.8-stable/'+archive.name)
if digest(archive)!=sha:
    raise SystemExit('Official release SHA-256 mismatch')
if system=='macos':
    call('ditto','-x','-k',archive,rt)
    godot=rt/'Godot.app/Contents/MacOS/Godot'
else:
    with zipfile.ZipFile(archive) as z:
        z.extractall(rt)
    godot=rt/name
if system!='windows':
    godot.chmod(0o755)
if system=='linux':
    affinity=sorted(os.sched_getaffinity(0))
    os.sched_setaffinity(0, {affinity[0]})
    cpu=sp.run(['lscpu'],text=True,capture_output=True).stdout or Path('/proc/cpuinfo').read_text().split('\n\n')[0]
elif system=='macos':
    cpu=sp.check_output(['sysctl','-n','machdep.cpu.brand_string'],text=True)
else:
    cpu=sp.check_output(['powershell','-NoProfile','-Command','(Get-CimInstance Win32_Processor).Name'],text=True)
meta={'target':target,'platform':platform.platform(),'cpu':cpu.strip(),'image':os.getenv('ImageVersion'),
      'godot':name, 'sha256':digest(godot),'commit':os.getenv('GITHUB_SHA')}
(out/'machine.json').write_text(json.dumps(meta,indent=2),encoding='utf-8')
print(json.dumps(meta))
call(godot,'--headless','--dump-gdextension-interface')
if not (ROOT/'gdextension_interface.h').is_file(): raise SystemExit('Interface not dumped')
def build(source):
    if system=='windows':
        vswhere = Path(os.environ['ProgramFiles(x86)'])/'Microsoft Visual Studio/Installer/vswhere.exe'
        vs=sp.check_output([vswhere,'-latest','-products','*','-prerelease','-property','installationPath'],text=True).strip()
        if not vs: raise SystemExit('missing Visual Studio')
        dev=Path(vs)/'Common7/Tools/VsDevCmd.bat'
        cmd=rt/'compile.cmd'
        cmd.write_text('@echo off\ncall "'+str(dev)+'" -arch='+arch+' -host_arch='+arch+' -no_logo\nif errorlevel 1 exit /b 1\ncl /O2 /std:c++17 /DNOMINMAX /D_CRT_SECURE_NO_WARNINGS /EHsc /utf-8 /LD '+source+' /Fe:ext/bench.dll /link /INCREMENTAL:NO\n',encoding='ascii')
        call('cmd.exe','/d','/c',cmd)
    else:
        cc = 'clang++' if system=='macos' else 'g++'
        call(cc,'--version')
        if system=='macos':
            call(cc,'-std=c++17','-O3','-fvisibility=hidden','-fPIC','-dynamiclib',source,'-o','ext/libbench.dylib')
            call('codesign','--force','--sign','-','ext/libbench.dylib')
        else:
            call(cc,'-std=c++17','-O3','-fvisibility=hidden','-fPIC','-shared',source,'-o','ext/libbench.so','-ldl')
def launch():
    call(godot,'--headless','--single-threaded-scene','--path',ROOT)
n=int(os.getenv('ODB_RUNS','5'))
if not 1<=n<=30: raise SystemExit('invalid runs')

suite = sys.argv[2] if len(sys.argv)>2 else 'objectdb'
if suite == 'age':
    if any(out.glob('p*-r*.csv')):
        raise SystemExit('Use an empty output directory for the aging benchmark')
    build('age/bench_age.cpp')
    # Rotate the scenario run order. All four ratios run on the same native VM.
    pct_order = [25, 75, 50, 90]
    for i in range(1,n+1):
        for pct in pct_order:
            prefix=f'p{pct}-r{i}'
            env.update(ODB_RUN=str(i),ODB_PCT=str(pct),ODB_CSV=f'results/{prefix}.csv',
                       ODB_LOG=f'results/{prefix}.log')
            call(godot,'--headless','--single-threaded-scene','--path',ROOT,'res://binding/Handles.tscn')
            probe=(out/(prefix+'.log')).read_text()
            if 'BENCH_PASS postcheck=ok samples=800' not in probe:
                raise SystemExit('missing postcheck: '+prefix)
            print(prefix, next(line for line in probe.splitlines() if line.startswith('HISTORY ')))
        pct_order=pct_order[1:]+pct_order[:1]
    call(sys.executable,'age/summary.py',out,str(n))
    raise SystemExit(0)
if suite not in ('objectdb','binding','both'):
    raise SystemExit('expected objectdb, binding, both or age')
if suite in ('binding','both'):
    handles = out/'binding'
    handles.mkdir(exist_ok=True)
    if any(handles.glob('run*.csv')):
        raise SystemExit('Use a clean output directory for binding')
    build('binding/handles.cpp')
    for i in range(1,n+1):
        env.update(ODB_RUN=str(i),ODB_CSV=f'results/binding/run{i}.csv')
        call(godot,'--headless','--single-threaded-scene','--path',ROOT,'res://binding/Handles.tscn')
    call(sys.executable,'binding/summarize_handles.py',handles,str(n))
    if suite == 'binding':
        raise SystemExit(0)

build('inspect.cpp')
launch()
print('ENTRY', (out/'entry.txt').read_text().strip())
if not Path('bench.cpp').is_file():
    raise SystemExit(0)
build('bench.cpp')
for f in out.glob('run*.csv'):
    raise SystemExit('Use a clean output directory. Found '+str(f))
env.update(ODB_ROUNDS='17', ODB_PASSES='24')
for i in range(1,n+1):
    env.update(ODB_RUN=str(i),ODB_CSV=f'results/run{i}.csv')
    for fname in ('error.txt','probe.log'):
        (out/fname).unlink(missing_ok=True)
    try:
        launch()
    finally:
        for fname in ('error.txt','probe.log'):
            f=out/fname
            if f.is_file():
                print(f.read_text(encoding='utf-8'))
                f.rename(out/f'run{i}-{fname}')
    log=(out/f'run{i}-probe.log').read_text()
    if 'BENCH_PASS postcheck=ok samples=867' not in log or 'stale=100000 reused=100000 mismatches=0' not in log:
        raise SystemExit('missing integrity checks')
call(sys.executable,'summarize.py',out)
