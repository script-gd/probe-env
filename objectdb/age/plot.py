"""Regenerate the optional figure from evidence/summary.csv with matplotlib."""
from pathlib import Path
import csv
import math
import matplotlib as mpl
mpl.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.ticker import NullLocator

BASE = Path(__file__).resolve().parent
rates = [25,50,75,90]
names = ('linux-x64','windows-x64','macos-x64','linux-arm64','windows-arm64','macos-arm64')
series = [
    ("handle", "预绑定句柄", "#047965", "o", "-"),
    ("cas4validator", "仅 validator ×4", "#2858CE", "s", "-"),
    ("cas4", "完整查询 ×4", "#B75F18", "D", "--"),
    ("cas1validator", "仅 validator ×1", "#95489A", "^", "-"),
]
def draw(path=BASE/'evidence/summary.csv', out=BASE/'speed.png'):
    with path.open(encoding='utf-8', newline='') as f:
        vals={(r['target'],int(r['pct']),r['mode']):float(r['official_over_mode'])
              for r in csv.DictReader(f) if r['workload']=='random'}
    s = [vals[t,p,m] for t in names for p in rates for m,*_ in series]
    top=max(3,math.ceil(math.log2(max(s))))
    bottom=min(0,math.floor(math.log2(min(s))))
    ticks=[2**n for n in range(bottom,top+1)]
    mpl.rcParams.update({'font.family': ['DejaVu Sans','Noto Sans CJK JP'], 'font.size':10,
                         'axes.spines.top':False,'axes.spines.right':False,
                         'axes.spines.left':False, 'axes.spines.bottom':False})
    fig,axes=plt.subplots(2,3,figsize=(13.4,8.2),dpi=150,facecolor='#FAFBFD')
    fig.subplots_adjust(left=.06,right=.977,top=.783,bottom=.116,wspace=.22,hspace=.38)
    fig.text(.04,.935,'过期比例对 Node 判活吞吐的影响',fontsize=20,weight='bold',color='#132C45')
    fig.text(.04,.89,'随机读取 10 万个 ID   /   每个平台用相同过期比例下的官方接口作基线   /   纵轴每格相差 2 倍',fontsize=11,color='#455D78')
    for i,(ax,t) in enumerate(zip(axes.flat,names)):
        system,arch=t.split('-')
        ax.set_title(dict(linux="Linux",windows="Windows",macos="macOS")[system]+'  '+('ARM64' if arch=='arm64' else 'x64'),loc='left',weight='bold',fontsize=12,color='#18324B',pad=7)
        ax.set_facecolor('#FAFBFD')
        ax.set_yscale('log',base=2)
        ax.set_xlim(20,95)
        ax.set_ylim(2**(bottom-.21),2**(top+.1))
        ax.set_yticks(ticks, [f"{k:g}×" for k in ticks])
        ax.yaxis.set_minor_locator(NullLocator())
        ax.set_xticks(rates,[f"{p}%" for p in rates])
        ax.tick_params(colors='#526980',length=0,pad=6)
        ax.grid(axis='y',which='major',color='#DCE3EB',linewidth=.85)
        ax.axhline(1,color='#65758B',linewidth=1.1)
        for mode,name,color,marker,ls in series:
            ax.plot(rates,[vals[t,p,mode] for p in rates],label=name,linewidth=2.25,
                    color=color,linestyle=ls,marker=marker,markersize=6,markeredgewidth=.85,markeredgecolor='white')
    fig.legend(*axes.flat[0].get_legend_handles_labels(),ncol=4,bbox_to_anchor=(.033,.865),
               loc='upper left',fontsize=11,frameon=False,handlelength=2.7,labelcolor='#203852')
    fig.text(.04,.028,'横轴为过期 ID 比例。倍率取同进程、同轮次的耗时比中位数。×1 和 ×4 分别表示每 1 个和每 4 个 ID 共用一次引擎锁。',fontsize=10,color='#455D78')
    fig.savefig(out)
    plt.close(fig)

if __name__=='__main__':
    draw()
