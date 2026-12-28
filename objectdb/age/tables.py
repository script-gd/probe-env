"""Build the per-platform Markdown tables from the audited CSV data."""
import csv
from pathlib import Path
from audit import TARGETS, ROOT
from summary import RATES

LABEL = {'linux':'Linux', 'macos':'macOS', 'windows':'Windows'}

def display(target):
    os, cpu = target.split('-')
    return LABEL[os] + ' ' + ('ARM64' if cpu=='arm64' else 'x64')

def table(cols, rows):
    def line(items):
        return '| ' + ' | '.join(map(str,items)) + ' |'
    return '\n'.join([line(cols),line([':---']+['---:']*(len(cols)-1))]+[line(row) for row in rows])+'\n'

def index():
    with (ROOT/'summary.csv').open(newline='',encoding='utf-8') as f:
        return {(r['target'],int(r['pct']),r['workload'],r['mode']): r for r in csv.DictReader(f)}

def make():
    d=index()
    text="""# 六平台分项数据

[本次实验](README.md) · [完整结果及四分位数](evidence/summary.csv) · [相同样本顺序与随机访问的配对比较](evidence/ordering.csv)

纵向比较同一平台的四档过期比例。吞吐量单位均为百万 ID/秒。×1 至 ×4 表示一批只加一次锁。Linux 和 Windows 使用引擎 CAS，macOS 使用引擎的 `os_unfair_lock`。私有 CAS 与无锁对照均无法和引擎写入互斥。

“完整”指代际相等时还读取对象指针并判断非空，“布尔”只读取槽头校验非零代际。官方列为缓存函数指针后间接调用。句柄列用预绑定的原子对象指针判断，输入为句柄地址。判空列统计空值，其余列统计存活对象。每个数据点含 5 个独立 Godot 进程、100 轮、1.2 亿次判断。

"""
    for w, label in [('random','随机顺序'),('ordered','创建顺序')]:
        text+='## '+label+'\n\n'
        def rows(modes,key='million_ids_per_s', digits=1,unit=''):
            return [[display(t),str(p)+'%']+
                    [f'{float(d[t,p,w,m][key]):.{digits}f}'+unit for m in modes]
                    for t in TARGETS for p in RATES]
        b=[f'cas{i}validator' for i in range(1,5)]
        full=[f'cas{i}' for i in range(1,5)]
        for title,cols,modes in [
            ('引擎锁内纯布尔与预绑定句柄',['官方','布尔 ×1','×2','×3','×4','句柄判活'],
             ['official',*b,'handle']),
            ('引擎锁内完整查询',['官方','完整 ×1','×2','×3','×4'],
             ['official',*full]),
            ('单次判活与判空',['官方判活','句柄判活','官方判空','句柄判空'],
             ['official','handle','official_null','handle_null']),
            ('不加锁的对照',['完整','布尔','完整展开 ×4','整遍缓存表地址'],
             ['direct','validator','direct4','hoist']),
            ('扩展私有 CAS 对照',['私有 ×1','×2','×3','×4'],
             [f'private{i}' for i in range(1,5)])]:
            text+='### '+title+'\n\n'
            text+=table(['平台','过期',*cols],rows(modes))+'\n'
        text+='### 吞吐相对各自官方接口的倍数\n\n以相同进程和轮次配对后取中位数。大于 1 表示该路径更快。句柄判空与官方判空配对。\n\n'
        text+=table(['平台','过期','布尔 ×1','×2','×3','×4','句柄判活','句柄判空'],
                    rows([*b,'handle','handle_null'],'official_over_mode',2,'×'))+'\n'
        text+='### 布尔相对同锁、同批宽完整路径的倍数\n\n控制批宽后比较省略指针读取的效果。大于 1 表示纯布尔更快。\n\n'
        text+=table(['平台','过期','布尔 ×1','×2','×3','×4','无锁 ×1'],
                    rows([*b,'validator'],'full_over_validator',3,'×'))+'\n'
    (ROOT.parent/'TABLES.md').write_text(text,encoding='utf-8')

if __name__=='__main__':
    make()
