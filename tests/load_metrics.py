"""汇总混合负载实验。导出不含账号、任务标识、提示词和文件内容的逐任务记录及汇总结果。"""

import argparse
from collections import Counter, defaultdict
from datetime import datetime
import csv
import json
from math import ceil
from pathlib import Path
from statistics import median


def p95(values):
    """按最近秩计算，样本数不足 20 时等于最大值。"""
    return sorted(values)[ceil(len(values)*.95)-1] if values else None


def peak(tasks):
    # 同一时刻先释放，区间按 [start, end) 计算。
    edges = [(t[key], v) for t in tasks for key,v in (("start",1),("end",-1))]
    value = highest = 0
    for _,change in sorted(edges):
        value += change
        highest = max(value, highest)
    return highest


def concurrency(tasks):
    chat = [t for t in tasks if t["kind"] in ("qa","agent","switch_summary")]
    research = [t for t in chat if t["kind"]!="qa"]

    def personal(rows):
        return max((peak([t for t in rows if t["owner"] == uid]) for uid in {t["owner"] for t in rows}), default=0)

    counts = dict(chat=peak(chat), research=peak(research), user_chat=personal(chat),
                  user_research=personal(research),
                  ingest=peak([t for t in tasks if t["kind"]=="ingest"]),
                  embed=peak([t for t in tasks if t["kind"]=="embed"]))
    for key,limit in dict(chat=3,research=2,user_chat=2,user_research=1,ingest=2,embed=1).items():
        assert counts[key]<=limit, (key, counts[key])
    return counts


def duplicates(tasks):
    """仅统计本波内同账号同模型同输入、其他任务在当前查询开始时已完成或仍在进行的情况。"""
    counts = Counter(queries=0, reusable=0, overlapping=0)
    by_key = defaultdict(list)
    for index,t in enumerate(tasks):
        for v in t["vectors"]:
            by_key[t["owner"], v["key"]].append((v["begin"],v["end"],index))
    for group in by_key.values():
        prev = []
        for start,end,index in sorted(group):
            counts["queries"] += 1
            earlier = [stop for stop,i in prev if i!=index]
            if earlier and min(earlier) <= start:
                counts["reusable"] += 1
            elif earlier:
                counts["overlapping"] += 1
            prev.append((end,index))
    return dict(counts)


def span(tasks):
    return (datetime.fromisoformat(max(t["end"] for t in tasks)) -
            datetime.fromisoformat(min(t["created"] for t in tasks))).total_seconds()


def measures(tasks, wall):
    waits = [t["wait"] for t in tasks]
    totals = [t["total"] for t in tasks]
    hits = [ms for t in tasks for ms in t["hits"]]
    return dict(completed=len(tasks), per_sec=round(len(tasks)/wall,3),
                wait_median=round(median(waits),2),wait_p95=p95(waits),wait_max=max(waits),
                total_median=round(median(totals),2),total_p95=p95(totals),hit_p95=p95(hits),hits=len(hits),
                **{k:sum(t[k] for t in tasks) for k in ("calls","prompt","output","requests","backend","alerts")})


def summarize(results):
    groups = defaultdict(list)
    details = []
    for name,number,tasks in results:
        groups[name].append((number,tasks))
        concurrency(tasks)
        for t in tasks:
            details.append(dict(group=name, cycle=number, kind=t["kind"], trace=t["trace"],
                                wait_ms=t["wait"],total_ms=t["total"],calls=t["calls"],
                                prompt_units=t["prompt"],output_units=t["output"],backend=t["backend"],
                                requests=t["requests"],hits=len(t["hits"]),alerts=t["alerts"],
                                query_vectors=len(t["vectors"])))
    summary = {}
    for name,waves in groups.items():
        rows = [t for _,tasks in waves for t in tasks]
        capacity = concurrency(rows)
        vectors = [duplicates(tasks) for _,tasks in waves]
        wall = sum(span(tasks) for _,tasks in waves)
        kinds = {kind:measures([t for t in rows if t["kind"]==kind],wall)
                 for kind in sorted({t["kind"] for t in rows})}
        summary[name] = dict(seconds=round(wall,3), peak=capacity, kinds=kinds,
                             vectors={k:sum(v[k] for v in vectors) for k in vectors[0]},
                             waves=[dict(cycle=n,seconds=round(span(tasks),3),
                                         qa_wait_p95=p95([t["wait"] for t in tasks if t["kind"]=="qa"]),
                                         agent_total_median=round(median(t["total"] for t in tasks
                                                                         if t["kind"]=="agent"),2))
                                    for n,tasks in waves])
    return summary, details


def export(results, output):
    summary, details = summarize(results)
    output.mkdir(parents=True,exist_ok=True)
    with (output/"tasks.csv").open("x",encoding="utf-8",newline="") as file:
        writer = csv.DictWriter(file, fieldnames=list(details[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(details)
    with (output/"summary.json").open("x", encoding="utf-8") as file:
        json.dump(summary, file, indent=2, ensure_ascii=False)
        file.write("\n")


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument("measurements", type=Path)
    cli.add_argument("output", type=Path)
    args = cli.parse_args()
    export(json.loads(args.measurements.read_text(encoding="utf-8")),args.output)
