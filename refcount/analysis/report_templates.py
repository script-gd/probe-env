"""Recreate the report using the audited samples. No third-party dependencies."""
import csv
import json
from statistics import median
import verify_templates as verify

ROOT = verify.ROOT
TARGETS = ("windows-x64", "windows-arm64", "linux-x64", "linux-arm64", "macos-x64", "macos-arm64")
VARIANTS = verify.run.VARIANTS
MODES = verify.run.MATRIX_MODES
GROUPS = verify.run.WORKLOADS


def table(headers, rows):
    return "\n".join("| " + " | ".join(map(str, row)) + " |" for row in
                     (headers, ["---"] * len(headers), *rows))


def heatmap(rows):
    """One grid for the effect of the extra in-flight counter, by workload."""
    delta = {tuple(r[:4]): 100*(float(r[7])-1) for r in rows}
    svg = ['<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1170 470" role="img">',
           '<title>维护在途计数后的耗时变化</title>',
           '<rect width="1170" height="470" fill="#f7f9fb"/>',
           '<g font-family="system-ui,sans-serif" fill="#142e43">']
    def label(x,y,value,size=16,align="middle",color="#142e43",weight=500):
        svg.append(f'<text x="{x}" y="{y}" font-size="{size}" text-anchor="{align}" '
                   f'fill="{color}" font-weight="{weight}">{value}</text>')
    label(24,37,"维护 dereference_count 后的耗时变化",24,"start",weight=700)
    label(24,64,"相对 hybrid，每对加减引用的中位耗时增幅。颜色越深，额外耗时占比越高。",15,"start","#466076")
    workloads=[("2","hot","同一对象 · RC = 2"),("2","random","10 万对象 · RC = 2"),("mix","random","10 万对象 · RC = 1 和 2 各半")]
    for col,(rc,access,title) in enumerate(workloads):
        x=174+col*329
        label(x+155,100,title,17,weight=700)
        for j,v in enumerate(VARIANTS):
            cx=x+104*j
            label(cx+50,127,["编辑器","Debug","Release"][j],15,color="#466076")
            for i,t in enumerate(TARGETS):
                cy=140+49*i
                if not col and not j:
                    label(24,cy+28,t,16,"start",weight=600)
                pct=delta[t,v,rc,access]
                colors=["#deefed","#faeacb","#f9d8a3","#f4b775","#d97444","#ab4628","#7f2e24"]
                level=sum(pct>=k for k in (0,10,25,50,75,100))
                bg=colors[level]
                svg.append(f'<rect x="{cx}" y="{cy}" width="100" height="44" rx="4" fill="{bg}"/>')
                label(cx+50,cy+28,f"{pct:+.1f}%",17,color="#fff" if level>=5 else "#142235",weight=650)
    label(24,455,"Godot 4.8 stable   /   GitHub Actions 原生 runner   /   每组 5 个进程，每进程 20 轮",14,"start","#466076")
    svg += ["</g>","</svg>"]
    (ROOT/"counter-cost.svg").write_text("\n".join(svg)+"\n",encoding="utf8")


def report():
    with (ROOT / "summary.csv").open(encoding="utf8") as f:
        data = {(r["platform"], r["variant"], r["base_refs"], r["access"], r["mode"]): r
                for r in csv.DictReader(f)}
    with (ROOT / "layout.csv").open(encoding="utf8") as f:
        positions = {(r["platform"], r["variant"]): r for r in csv.DictReader(f)}
    sources = json.loads((ROOT/"evidence/source.json").read_text())
    if len(data) != 486 or len(positions) != 18:
        raise ValueError("run verify_templates.py first")

    def cost(target, variant, rc, access, mode):
        return float(data[target, variant, rc, access, mode]["median_ns_per_pair"])

    def throughput(ns):
        return f"{1000/ns:.2f}"

    def percent(ratio):
        return "0.0%" if abs(ratio-1)<0.0005 else f"{(ratio-1)*100:+.1f}%"

    def fmt(*values):
        return [f"{x:.2f}" if x else "—" for x in values]

    comparison, overhead, pairs, layout, hot = [], [], [], [], []
    full = {v: [] for v in VARIANTS}
    relative = []
    release_summary = []
    for t in TARGETS:
        for rc, access in GROUPS:
            for m in MODES:
                if (t,"editor",rc,access,m) not in data:
                    continue
                ed, dbg, rel = (cost(t,v,rc,access,m) for v in VARIANTS)
                relative.append([t,rc,access,m,*(f"{x:.6f}" for x in (ed,dbg,rel,dbg/ed,rel/ed,rel/dbg))])
        for v in VARIANTS:
            p = positions[t, v]
            layout.append([t,v,*(hex(int(p[k])) for k in ("bind","rc","pending")),
                           *(p[k] for k in ("ref","unref","get"))])
            for rc, access in GROUPS:
                key = (t,v,rc,access)
                values = [cost(*key,m) if (*key,m) in data else None for m in MODES]
                api, engine, guarded, hybrid, counted, pinned = values
                full[v].append([t,rc,access,*fmt(*values),f"{api/counted:.2f}×",percent(counted/hybrid)])
                h, c = (data[(*key, m)] for m in ("hybrid", "counted"))
                ratios = [float(c[k])/float(h[k]) for k in (f"process_{i}" for i in verify.run.PROCESSES)]
                pairs.append([*key,f"{hybrid:.6f}",f"{counted:.6f}",f"{counted-hybrid:+.6f}",
                              f"{counted/hybrid:.6f}",f"{api/counted:.6f}",f"{engine/counted:.6f}",
                              f"{min(ratios):.6f}",f"{median(ratios):.6f}",f"{max(ratios):.6f}",
                              sum(x>1 for x in ratios)])
                if access=="random" and rc=="mix":
                    comparison.append([t,v,*fmt(api,engine,hybrid,counted),throughput(counted),
                                       f"{api/counted:.2f}×",percent(counted/hybrid),
                                       percent(counted/cost(t,"editor",rc,access,"counted"))])
                    if v=="release":
                        def wins(mode):
                            other=data[(*key,mode)]
                            return sum(float(c[k])<float(other[k]) for k in
                                       (f"process_{i}" for i in verify.run.PROCESSES))
                        release_summary.append([t,*fmt(api,engine,hybrid,counted),percent(counted/hybrid),
                                    f"{api/counted:.2f}×",f"{wins('ptrcall')}/5",f"{wins('engine')}/5"])
                if rc=="2":
                    row = [t,v,*fmt(api,engine,hybrid,counted),f"{counted-hybrid:+.2f}",
                           percent(counted/hybrid),f"{api/counted:.2f}×",
                           f"{percent(min(ratios))} 至 {percent(max(ratios))}"]
                    (hot if access=="hot" else overhead).append(row)
    verify.write_csv("variants.csv", ["platform","base_refs","access","mode","editor_ns","debug_ns",
        "release_ns","debug_over_editor","release_over_editor","release_over_debug"], relative)
    verify.write_csv("paired.csv", ["platform","variant","base_refs","access","hybrid_ns","counted_ns",
        "delta_ns","counted_over_hybrid","ptrcall_over_counted","engine_over_counted",
        "paired_min","paired_median","paired_max","processes_counted_slower"], pairs)
    heatmap(pairs)
    headings = ["平台","引擎","ptrcall","engine","hybrid","counted","增加 ns","时间变化","相对官方","配对时间变化范围"]
    sections = [
        "# Godot 4.8 编辑器与官方导出模板对比",
        "使用 [同一份 GDExtension](../../probe.cpp) 进行单线程、无竞争的引用计数测试。每个目标在同一台机器上顺序轮换三种引擎。各平台 3 个启动校验进程和 15 个计时进程，共 48,600 个有效样本。详见[方法和限制](../../README.md)、[全部计时数据](summary.csv)、[配对比较](paired.csv)、[各方法跨构建对比](variants.csv)及[原始数据清单](evidence/source.json)。",
        "每次操作包括一次加引用和紧接的一次减引用。表内耗时以 ns/对计，越低越好。相对官方的倍数为 ptrcall 耗时除以 counted 耗时，大于 1 时 counted 更快。时间变化为 counted 耗时相对 hybrid 的增幅。相对编辑器一列比较同一平台相同模式的 counted 耗时。",
        "![在途计数成本对比](counter-cost.svg)",
        "## Release 下的混合负载",
        "10 万对象随机访问，起始 RC=1 和 2 各半。最后两列统计同一进程内 counted 比相应基线更快的次数。",
        table(["平台","ptrcall","engine","hybrid","counted","时间变化","相对官方","快于官方","快于直调"],release_summary),
        "## 三种构建的混合负载",
        table(["平台","引擎","ptrcall","engine","hybrid","counted","counted 百万对/秒","相对官方","时间变化","相对编辑器"],comparison),
        "## 所有减引用均命中快速路径，起始 RC=2",
        "每个计时进程先分别取 20 轮中位数，然后对 5 个进程的中位数再次取中位数。增加 ns 与时间变化基于汇总中位数。配对范围独立计算同一进程内 counted 相对于 hybrid 的耗时变化，展示跨进程波动。",
        "### 10 万对象随机访问",table(headings,overhead),
        "### 重复访问同一对象", table(headings,hot),
        "## 布局与相对地址",
        "本轮所有编辑器的二进制 SHA-256 和五个定位结果均与上一次基于分配前缀的记录吻合。每组入口经独立校验，六次进程启动的相对地址和偏移完全相同。bind 是成员指针在绑定对象中的位置，rc 和 pending 是两个计数器相对于引擎原生对象的偏移。后三列是引擎镜像相对地址，不能作为其他构建的固定输入。",
        table(["平台","引擎","bind","rc","pending","reference","unreference","getter"],layout),
        "## 所有场景",
        "ptrcall 是预缓存的公开接口，engine 是原函数直调。guarded 和 hybrid 分别回退到公开接口和原函数。counted 在 hybrid 上额外维护 dereference_count。pinned 要求已有两份独立的强引用。起始 RC=1 时 hybrid 和 counted 均回退，此时的时间差不代表原子计数开销。"]
    for v in VARIANTS:
        sections += ["### "+v,table(["平台","起始 RC","访问",*MODES,"相对官方","时间变化"],full[v])]
    sections += ["## 运行环境和证据",
        table(["任务","CPU","原始归档"],[[f"[{t}]({sources[t]['job']})",positions[t,"editor"]["cpu"],
                                  f"[{t}.zip](evidence/{t}.zip)"] for t in TARGETS])]
    (ROOT/"RESULTS.md").write_text("\n\n".join(sections)+"\n",encoding="utf8")


if __name__=="__main__":
    verify.main()
    report()
