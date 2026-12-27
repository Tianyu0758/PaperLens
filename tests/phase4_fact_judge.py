"""事实核验校准。默认断网演练。--live 首测，--remaining 只请求上次尚未发送的组。"""

import argparse
from collections import Counter
from datetime import datetime, timezone
from getpass import getpass
import hashlib
import json
from pathlib import Path
import sys
from time import monotonic

from app.presentation import fact_judge as judge, fact_judge_v2

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "data" / "evaluations" / "deepseek-fact-judge"
REMAINDER = OUTPUT.with_name(OUTPUT.name + "-remaining")
COMPARISON = OUTPUT.with_name(OUTPUT.name + "-v2")
# 仅允许这六组固定的合成材料。分组名、参考判断、历史对话和本机源稿不进入请求。
APPROVED = "64b3204683cce962d16489cdbb10e48e47b5d60580731c1e0354cdd2639af141"
APPROVED_V2 = "07f419edec819f461eb046f970a91e011cb929bb91730db4699dcb674ff6daa9"
MAX_OUTPUT = 3000


def load_cases(*, v2=False):
    def read(stem):
        return json.loads((ROOT / "docs" / f"phase4-{stem}.json").read_bytes())

    cases = {"G0": read("fact-check-input"), **read("judge-cases")}
    g0 = {row["id"]: row["claims"] for row in read("fact-check-expected")["items"]}
    key = {"G0": g0, **read("judge-reference")}
    if v2:
        cases.update(read("judge-transfer"))
        key.update(read("judge-transfer-reference"))
    if cases.keys() != key.keys():
        raise ValueError("分组缺少对应参考答案")
    for g, packet in cases.items():
        (fact_judge_v2 if v2 else judge).messages(packet)
        if key[g].keys() != {u["id"] for u in packet["items"]}:
            raise ValueError("条目与参考编号不一致")
        for u in packet["items"]:
            claims = key[g][u["id"]]
            if "".join(c["span"] for c in claims) != u["text"]:
                raise ValueError("参考答案遗漏了原句")
    return cases, key


def fingerprint(cases):
    return hashlib.sha256(json.dumps(cases, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def align(claims, reference):
    """用原句字符区间对齐，忽略分界处标点。合并判断不能掩盖被放过的错误前提。"""
    pos = 0
    ranges = []
    for claim in claims:
        end = pos + len(claim["span"])
        ranges.append((pos, end, claim))
        pos = end
    start = 0
    for gold in reference:
        end = start + len(gold["span"])
        parts = [c for lo, hi, c in ranges if hi > start and lo < end and
                 any(ch.isalnum() for ch in c["span"][max(start-lo, 0):end-lo])]
        yield gold["verdict"], parts
        start = end


def decision(labels):
    # 已确认的问题与未核验并存时保留拒绝，同时在逐项记录里列出异常。
    if judge.REJECT.intersection(labels):
        return "reject"
    if not labels or None in labels:
        return "pending"
    return "pass"


def score(key, reviews):
    """分母由参考答案决定。缺组、超时和漏答都留在待复核。"""
    rows = []
    for group, entries in key.items():
        for uid, gold in entries.items():
            unit = reviews.get(group, {}).get(uid, {"error": "not_run"})
            claims = unit.get("claims", [])
            for n, (label, parts) in enumerate(align(claims, gold), 1):
                raw = [c.get("verdict") for c in parts]
                checked = [c.get("verdict") if not c.get("error") else None for c in parts]
                errors = [c["error"] for c in parts if c.get("error")]
                if unit.get("error"):
                    errors.append(unit["error"])
                if unit.get("warning"):
                    errors.append(unit["warning"])
                    checked.append(None)
                rows.append(dict(id=f"{group}.{uid}.{n}", expected=label,
                                 intended=decision([label]), predicted=raw,
                                 model=decision(raw), checked=decision(checked),
                                 errors=errors, split_changed=bool(claims) and len(claims) != len(gold)))

    def metrics(stage):
        matrix = Counter((r["intended"], r[stage]) for r in rows)
        return {
            "false_accept": [matrix["reject", "pass"], sum(r["intended"] == "reject" for r in rows)],
            "false_reject": [matrix["pass", "reject"], sum(r["intended"] == "pass" for r in rows)],
            "pending": [sum(r[stage] == "pending" for r in rows), len(rows)],
        }
    return {"model": metrics("model"), "checked": metrics("checked"), "rows": rows}


def demo(cases, key):
    """故意错放、错拦、漏答各一项，仅验证协议和计数。模拟答卷使用预设标签。"""
    replies = {}
    for g, group in key.items():
        items = []
        for uid, refs in group.items():
            if (g, uid) == ("G0", "U6"):
                continue
            claims = []
            for ref in refs:
                c = dict(ref)
                if g == "G0" and c["span"] == "只跑一次":
                    c.update(verdict="supported", reason="故意误读同一测试集。")
                if (g, uid) == ("G0", "U5"):
                    c.update(verdict="insufficient", reason="故意误拦。")
                if g != "G0":
                    # 调试用定位。语义质量不能靠这一份预设答卷评价。
                    c["basis"] = [] if c["verdict"] in ("bounded", "non_fact", "insufficient") else (
                        ["E1.L9"] if g in ("G2", "G3") else
                        ["E1.L3"] if g == "G5" and uid != "U1" else ["E1.L2"])
                    if c["verdict"] == "derived":
                        c["calculation"] = dict(op="delta_pp", baseline_pct=72, variant_pct=78, result_pp=6)
                claims.append(c)
            items.append(dict(id=uid, claims=claims))
        replies[g] = judge.review(cases[g], lambda _: json.dumps({"items": items}))
    return score(key, replies)


def by_set(key, replies):
    """同题与新增材料分开核算，不能把新题混进首轮对比。"""
    return {name:score({g: labels for g, labels in key.items() if g.startswith(prefix)}, replies)
            for prefix, name in (("G", "same"), ("N", "new"))}


def replay(cases, key, directory, *, v2=False):
    """每组提供一个原始核验 JSON。未提供的整组保留为未核验。"""
    replies = {}
    for g, packet in cases.items():
        path = directory / f"{g}.json"
        if path.is_file():
            replies[g] = (fact_judge_v2 if v2 else judge).validate_reply(packet, path.read_bytes())
    return by_set(key, replies) if v2 else score(key, replies)


def prior_answers(cases, key, folder, prior):
    """仅复用已收齐用量和原始答卷的中断批次。无法确认是否已扣费时，不做续测。"""
    from tests.phase4_tasks import upper_cost
    previous = json.loads((folder / "report.json").read_bytes())
    calls = previous["requests"]
    if (previous.get("status") != "stopped" or previous.get("mode") != "live"
            or previous.get("model") != "deepseek-flash" or previous.get("prior_micro_cny") != prior
            or previous.get("cases_sha256") != APPROVED or fingerprint(cases) != APPROVED
            or previous.get("prompt_sha256") != hashlib.sha256(judge.PROMPT.encode()).hexdigest()
            or not 0 < len(calls) < len(cases)
            or [c["group"] for c in calls] != list(cases)[:len(calls)]):
        raise ValueError("首轮报告、材料或已请求的组不匹配")
    if {p.stem for p in folder.glob("G*.json")} != {c["group"] for c in calls}:
        raise ValueError("首轮答卷与请求记录不一致")
    saved = {}
    for c in calls:
        upper_cost(c)
        group = c["group"]
        saved[group] = (folder / f"{group}.json").read_bytes()
    reviews = {g: judge.validate_reply(cases[g], raw) for g, raw in saved.items()}
    if previous["scores"] != score(key, reviews):
        raise ValueError("首轮回放与报告不一致")
    return calls, saved


def run_batch(cases, key, folder, probe, *, resume=None, v2=False):
    """串行、无工具、无重试。已计量的格式错误保留待复核，网络和计费异常立即停。"""
    from tests.phase4_tasks import INPUT_LIMIT, INPUT_PRICE, OUTPUT_PRICE, LIMIT, upper_cost, write_report
    protocol = fact_judge_v2 if v2 else judge
    approved = APPROVED_V2 if v2 else APPROVED
    if fingerprint(cases) != approved or (v2 and resume is not None):
        raise ValueError("材料已改变，不允许外发")
    if probe.calls:
        raise ValueError("需要独立的试测实例")
    calls, saved = resume or ([], {})
    folder.mkdir(parents=True, exist_ok=False)
    probe.calls.extend(calls)
    report = dict(model="deepseek-flash", mode="live", prior_micro_cny=probe.prior_cost,
                  cases_sha256=approved, prompt_sha256=hashlib.sha256(protocol.PROMPT.encode()).hexdigest(),
                  requests=probe.calls, reused_groups=list(saved), status="started")
    reviews = {}
    for group, raw in saved.items():
        (folder / f"{group}.json").write_bytes(raw)
        reviews[group] = judge.validate_reply(cases[group], raw)

    def checkpoint():
        report["scores"] = by_set(key, reviews) if v2 else score(key, reviews)
        write_report(folder, report, probe.secret)

    checkpoint()
    for group, packet in cases.items():
        if group in saved:
            continue
        spent = probe.prior_cost + sum(upper_cost(c) for c in probe.calls)
        if spent + INPUT_LIMIT*INPUT_PRICE + MAX_OUTPUT*OUTPUT_PRICE > LIMIT:
            report["status"] = "budget"
            checkpoint()
            return report
        call = dict(group=group, usage_state="unknown", started_utc=datetime.now(timezone.utc).isoformat())
        start = monotonic()
        try:
            payload = dict(model=report["model"], thinking={"type": "disabled"}, max_tokens=MAX_OUTPUT,
                           messages=protocol.messages(packet), response_format={"type": "json_object"})
            status, raw = probe.exchange("api.deepseek.com", 443, "/chat/completions", payload, call, set())
            if status != 200:
                raise ValueError
            choice = json.loads(raw)["choices"][0]
            content = choice["message"]["content"]
            if choice.get("finish_reason") != "stop" or not isinstance(content, str) or probe.secret in content:
                raise ValueError
            (folder / f"{group}.json").write_text(content, encoding="utf8")
            reviews[group] = protocol.validate_reply(packet, content)
            if all("error" in item for item in reviews[group].values()):
                call["review_error"] = "unusable_answer"
        except Exception:
            report["status"] = "stopped"
            report["reason"] = probe.stop_reason or "响应、用量或本地记录异常，请勿重复运行"
        finally:
            call["seconds"] = round(monotonic()-start, 3)
            checkpoint()
        if report["status"] == "stopped":
            return report
    groups = report["scores"].values() if v2 else [report["scores"]]
    report["status"] = "partial" if any(s["checked"]["pending"][0] for s in groups) else "finished"
    checkpoint()
    return report


def previous_trial_cost(prior):
    """只计算一次首轮合并报告。首轮和续测目录中的 G0 是同一笔请求。"""
    from tests.phase4_deepseek import upper_cost
    report = json.loads((REMAINDER/"report.json").read_bytes())
    old, key = load_cases()
    if (report["mode"] != "live" or report["model"] != "deepseek-flash"
            or report["status"] not in ("finished", "partial")
            or report["cases_sha256"] != fingerprint(old) or fingerprint(old) != APPROVED
            or report["prior_micro_cny"] != prior
            or [c["group"] for c in report["requests"]] != list(old)
            or report["scores"] != replay(old, key, REMAINDER)):
        raise ValueError("合并报告或用量异常")
    return sum(upper_cost(c) for c in report["requests"])


def live(cases, key, parser, remaining=False, *, v2=False):
    from app.llm import provider
    from tests.phase4_tasks import OUTPUT as tasks, REPORT_DIR, Probe, prior_budget, upper_cost
    folder = COMPARISON if v2 else (REMAINDER if remaining else OUTPUT)
    if (fingerprint(cases) != (APPROVED_V2 if v2 else APPROVED) or folder.exists()
            or (not v2 and REMAINDER.exists()) or not sys.stdin.isatty()):
        parser.error("请确认固定材料、交互终端及本地报告目录，避免重复请求。")
    prior = prior_budget(REPORT_DIR)
    if tasks.exists():
        previous = json.loads((tasks/"report.json").read_bytes())
        if previous["model"] != "deepseek-flash":
            parser.error("旧报告模型不一致，先核对用量。")
        prior += sum(upper_cost(c) for c in previous["requests"])
    try:
        if v2:
            prior += previous_trial_cost(prior)
        resume = prior_answers(cases, key, OUTPUT, prior) if remaining else None
    except (OSError, TypeError, ValueError, KeyError):
        parser.error("首轮答卷、用量或报告不匹配，未发送请求。")
    todo = [g for g in cases if not resume or g not in resume[1]]
    print(f"仅请求 {', '.join(todo)}，最多 {len(todo)} 次。沿用本地 10 元试测预算和历史价格快照。")
    secret = getpass("隐藏输入 DeepSeek 官方 Key，留空退出：").strip()
    if not secret:
        return 0
    if len(secret) < 12 or not secret.isascii() or not secret.isprintable() or " " in secret:
        parser.error("凭证格式异常，未请求。")
    report = run_batch(cases, key, folder, Probe(secret, provider._request, prior_cost=prior), resume=resume, v2=v2)
    print(report["status"], folder/"report.json")
    if v2:
        for name, result in report["scores"].items():
            print(name, result["checked"])
    else:
        print(report["scores"]["checked"])
    if report["status"] == "partial":
        print("请求完成，部分答卷待复核，请勿重复运行。")
    return int(report["status"] not in ("finished", "partial"))


def print_result(result):
    for stage in ("model", "checked"):
        print(stage, result[stage])
    for row in result["rows"]:
        if row["checked"] != row["intended"] or row["errors"] or row["split_changed"] or set(row["predicted"]) != {row["expected"]}:
            print(row)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    modes = parser.add_mutually_exclusive_group()
    parser.add_argument("--v2", action="store_true", help="改进版。单独使用只预览，与 --live 合用才发请求")
    modes.add_argument("--live", action="store_true", help="可能计费，首版 6 组，改进版 6 组同题加 2 组新题")
    modes.add_argument("--remaining", action="store_true", help="可能计费，保留首轮答卷，只测未发送的组")
    modes.add_argument("--replay", type=Path, help="本地答卷目录，含 G0.json 至 G5.json")
    args = parser.parse_args()
    if args.v2 and args.remaining:
        parser.error("--remaining 仅用于首版")
    cases, key = load_cases(v2=args.v2)
    if args.live or args.remaining:
        return live(cases, key, parser, args.remaining, v2=args.v2)
    if args.replay and not args.replay.is_dir():
        parser.error("找不到本地答卷目录")
    if args.v2:
        if args.replay:
            for name, result in replay(cases, key, args.replay, v2=True).items():
                print("离线回放", name)
                print_result(result)
        else:
            print("仅预览。未读取凭证或调用模型。")
            for g, packet in cases.items():
                body = json.loads(fact_judge_v2.messages(packet)[1]["content"])
                print(g, len(packet["items"]), "条原句，", len(body["items"]), "个待核验片段")
        return 0
    result = replay(cases, key, args.replay) if args.replay else demo(cases, key)
    print("离线答卷复核" if args.replay else "模拟答卷，非模型成绩。未读取凭证，未联网。")
    print_result(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
