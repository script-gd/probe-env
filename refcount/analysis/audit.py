"""Recompute all tables from GitHub artifacts. Run with Python 3.9+."""
from pathlib import Path
import csv
import hashlib
import io
import json
from statistics import median
import sys
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent))
import run
from build import ASSETS

def check(condition, what):
    if not condition:
        raise ValueError(what)

def rows(z, name):
    return list(csv.DictReader(io.StringIO(z.read(name).decode("utf8"))))

def group(row):
    return row["base_refs"], row["access"], row["mode"]

def audit(path, provenance):
    with ZipFile(path) as z:
        label = path.stem
        check(hashlib.sha256(path.read_bytes()).hexdigest() == provenance["sha256"], path)
        m = json.loads(z.read("machine.json"))
        meta = json.loads(z.read("metadata.json"))
        check(m["commit"] == provenance["commit"], "commit")
        check(meta["platform"] == label == m["target"], "platform")
        check(m["archive_sha256"] == ASSETS[label][1], "Godot archive")
        locators = []
        data = {}
        for n in run.PROCESSES:
            loc, times = run.parse(z.read(f"process-{n}.log").decode())
            locators.append(loc)
            for key, samples in times.items():
                for index, value in samples.items():
                    data[(n, key, index)] = value

        check(locators == meta["locators"] and len(set(locators)) == 1, "unstable locator")
        layout = dict(kv.split("=") for kv in locators[0].split(",")[1:])
        samples = rows(z, "samples.csv")
        raw = {(int(r["process"]), group(r), int(r["round"])): float(r["ns_per_pair"]) for r in samples}
        check(len(data) == len(samples) == 2200 and data == raw, "sample mismatch")
        check(all(r["platform"] == label for r in samples), "sample labels")
        medians = {k: [median(data[n,k,i] for i in run.ROUNDS) for n in run.PROCESSES] for k in run.GROUPS}
        summary = rows(z, "summary.csv")
        check([group(r) for r in summary] == run.GROUPS, "summary groups")
        for row in summary:
            key = group(row)
            check(row["platform"] == label, "summary label")
            proc = medians[key]
            base = medians[key[:2] + ("ptrcall",)]
            paired = [b/v for b,v in zip(base,proc)]
            expected = [median(proc), median(base)/median(proc), min(proc), max(proc), *proc]
            for col, value in zip(list(row)[4:], expected):
                check(abs(float(row[col])-value) < 1e-6, (label,key,col))
            row.update(paired_min=f"{min(paired):.6f}", paired_median=f"{median(paired):.6f}",
                       paired_max=f"{max(paired):.6f}", processes_faster=sum(r > 1 for r in paired))
        return meta, layout, summary

def table(headers, body):
    return "\n".join("| " + " | ".join(map(str,row)) + " |" for row in
                     [headers, ["---"]*len(headers), *body]) + "\n"

def main():
    sources = json.loads((ROOT / "evidence/source.json").read_text())
    check(set(sources) == set(ASSETS), "expected six native targets")
    all_rows, machines, table_rows, paired_rows = [], [], [], []
    for target in ASSETS:
        meta, loc, summary = audit(ROOT / "evidence" / (target+".zip"), sources[target])
        print(target, meta["cpu"], loc)
        all_rows.extend(summary)
        machines.append([target, meta["cpu"], loc["bind_size"], hex(int(loc["bind"])), loc["object_size"],
                         hex(int(loc["rc"])), loc["ref"], loc["unref"], loc["get"]])
        by_group = {group(r): r for r in summary}
        for rc, access in run.WORKLOADS:
            key = rc, access
            entries = [by_group.get(key+(mode,)) for mode in run.MODES]
            numbers = [f'{float(r["median_ns_per_pair"]):.2f}' if r else "—" for r in entries]
            hybrid = entries[3]
            table_rows.append([target, rc, access, *numbers, f'{float(hybrid["speedup_vs_ptrcall"]):.2f}×'])
            base = entries[0]
            engine = entries[1]
            def interval(r):
                return f'{float(r["min_process_median"]):.2f}–{float(r["max_process_median"]):.2f}'
            paired_rows.append([target,rc,access,interval(base),interval(hybrid),
                f'{float(hybrid["paired_min"]):.2f}–{float(hybrid["paired_max"]):.2f}×',
                f'{float(hybrid["paired_median"]):.2f}×',f'{hybrid["processes_faster"]}/5',
                f'{float(engine["median_ns_per_pair"])/float(hybrid["median_ns_per_pair"]):.2f}×'])
    with (ROOT / "summary.csv").open("w", encoding="utf8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(all_rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(all_rows)
    sections = [
        "# Godot 4.8 RefCounted 六平台实测",
        "由 [audit.py](audit.py) 读取 [GitHub Actions 原始产物](evidence/source.json) 生成。每个架构执行 5 个独立进程，每个进程 22 组，每组 20 轮，共校验 13,200 条原始样本。参见[方法说明](../README.md)和[可计算数据](summary.csv)。",
        "## 无符号定位",
        "所有偏移均以字节计，大小为十进制，后三列为相对引擎镜像基址的函数地址，仅用于审计这一次运行。每个平台五次启动的定位结果一致。",
        table(["平台","CPU","Bind 大小","方法偏移","对象大小","计数偏移","reference","unreference","getter"],machines),
        "## 耗时",
        "单位为 ns/对，越低越好。先取各进程 20 轮的中位数，再取 5 个进程的中位数。末列为 ptrcall 与 hybrid 汇总耗时之比，大于 1 表示混合优化更快。mix 表示两种初始引用数各半。pinned 需要额外的持有条件。",
        table(["平台","起始 RC","访问",*run.MODES,"混合加速"],table_rows),
        "## 进程间波动",
        "前两列范围为各自五个进程的耗时中位数范围，单位 ns/对。配对加速按同一进程的 ptrcall 耗时除以 hybrid 耗时计算。胜出次数仅统计 hybrid 严格更快的进程数。最后一列为引擎直调汇总耗时除以 hybrid 汇总耗时。",
        table(["平台","起始 RC","访问","ptrcall 范围","hybrid 范围","配对加速范围","配对中位数","胜出","相对直调"],paired_rows)]
    (ROOT/"RESULTS.md").write_text("\n\n".join(x.rstrip() for x in sections)+"\n",encoding="utf8")
    print(f"Verified {len(all_rows)} groups, {len(all_rows)*100} raw samples.")

if __name__ == "__main__":
    main()
