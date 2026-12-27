"""4D-2 仅供手动启动的 DeepSeek Q1 单题试测。默认只展示范围和预算，不读取密钥。"""

import argparse
import asyncio
from datetime import datetime, timezone
from getpass import getpass
import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from unittest.mock import patch
from uuid import uuid4

from app.db.postgres import prepare_retrieval
from app.llm import provider
from app.observability.usage import normalize_usage
from tests.pg_fixture import temporary_postgres
from tests.phase4_pilot import events, excerpts, finished, require, run, send
from tests.pilot_fixtures import CASES, PAPER, PAPER_HASH, paper_pdf
from tests.test_chat import CONFIG


# 2026-12-20 价格快照。按高峰、输入全部未命中缓存估算，单位为百万分之一元。
INPUT_PRICE, OUTPUT_PRICE = 2, 8
INPUT_LIMIT, OUTPUT_LIMIT = 1_048_576, 3000
RESERVE = INPUT_LIMIT * INPUT_PRICE + OUTPUT_LIMIT * OUTPUT_PRICE
MAX_CALLS, RETRY_CALLS, LIMIT = 4, 8, 10_000_000
READ_ONLY = {"inspect_paper", "search_paper", "read_paper"}
TOOL_CHARS = 20000
REPEAT_HINT = "本轮没有新增证据，请换检索词或阅读区间。"
REPORT_DIR = Path(__file__).resolve().parents[1] / "data" / "evaluations" / "deepseek-q1"


def cache_counts(raw, usage):
    """核对 DeepSeek 顶层缓存计数。缺失时保留未知，不能假设缓存全未命中。"""
    total = usage["input_tokens"]
    hit = raw.get("prompt_cache_hit_tokens", usage.get("cached_tokens"))
    miss = raw.get("prompt_cache_miss_tokens")
    if hit is None and miss is None:
        return {}
    if any(type(v) is not int or not 0 <= v <= total for v in (hit, miss) if v is not None):
        raise ValueError("缓存用量无效")
    if hit is None:
        hit = total - miss
    if miss is None:
        miss = total - hit
    if hit + miss != total or hit != usage.get("cached_tokens", hit):
        raise ValueError("缓存用量冲突")
    return {"cached_tokens": hit, "uncached_tokens": miss}


def save_local(report, folder):
    """按批次保存复核记录，凭证、HTTP 原始报文及临时账号不进入文件。"""
    folder.mkdir(parents=True, exist_ok=True)
    name = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex
    path = folder / (name + ".json")
    pending = path.with_suffix(".tmp")
    with pending.open("x", encoding="utf8") as out:
        json.dump(report, out, ensure_ascii=False, indent=2)
    pending.replace(path)
    return path


def upper_cost(call):
    """单位为百万分之一元。已知请求按实际 Token 数和保守单价核算。"""
    if (call.get("usage_state") != "complete" or
            any(type(call.get(k)) is not int or call[k] < 0 for k in ("input_tokens", "output_tokens")) or
            call["input_tokens"] + call["output_tokens"] != call.get("total_tokens")):
        raise ValueError("已有请求用量未知或冲突，不能继续试测")
    return call["input_tokens"] * INPUT_PRICE + call["output_tokens"] * OUTPUT_PRICE


def retry_budget(folder, *, bounded=False):
    """复测只接续相应失败记录。原始试测、次数复测和受限收尾共用一份预算。"""
    paths = sorted(folder.glob("*.json"))
    if len(paths) < (2 if bounded else 1):
        raise ValueError("未找到本机首轮报告")
    prior = json.loads(paths[-2 if bounded else -1].read_text(encoding="utf8"))
    if (prior.get("case") != "Q1" or prior.get("paper_sha256") != PAPER_HASH or
            prior.get("model") != "deepseek-flash" or prior.get("status") != "failed" or
            prior.get("error") != "已到单题请求上限或预算不足" or
            len(prior.get("requests", [])) != MAX_CALLS or prior.get("retry_of") or not prior.get("run_id")):
        raise ValueError("最近报告不满足复测条件，请核对结果，避免重复付费")
    cost = sum(upper_cost(call) for call in prior["requests"])
    if not bounded:
        return prior["run_id"], cost
    second = json.loads(paths[-1].read_text(encoding="utf8"))
    if (second.get("retry_of") != prior["run_id"] or second.get("status") != "failed"
            or second.get("case") != "Q1" or second.get("paper_sha256") != PAPER_HASH
            or second.get("model") != "deepseek-flash" or not second.get("run_id")
            or second.get("error") != "问题、可用工具或论文片段长度超出单题范围"):
        raise ValueError("没有可用于受限收尾对照的复测记录")
    return second["run_id"], cost + sum(upper_cost(call) for call in second["requests"])


def bounded_messages(messages):
    """保持工具调用配对和引用编号。按时间保留能完整装入的证据，绝不截断单条原文。"""
    omitted = '{"ok":false,"error":"资料量已达上限，本次结果未传入。"}'
    remaining = sum(m["role"] == "tool" for m in messages)
    space = TOOL_CHARS
    sent = []
    for msg in messages:
        if msg["role"] != "tool":
            sent.append(msg)
            continue
        remaining -= 1
        available = space - remaining * len(omitted)
        body = msg["content"]
        if len(body) > available:
            original = json.loads(body)
            body = omitted
            rows = []
            for row in original.get("results", []):
                candidate = json.dumps({"ok":original.get("ok", False), "partial":True,
                                        "results":[*rows, row]}, ensure_ascii=False, separators=(",",":"))
                if len(candidate) > available:
                    break
                rows.append(row)
                body = candidate
        space -= len(body)
        sent.append(dict(msg, content=body))
    return sent


class Probe:
    """串行请求。外部凭证只传给指定 HTTPS 出口，临时账号中仍是测试占位值。"""

    def __init__(self, secret, transport, *, retry_of=None, prior_cost=0, bounded=False):
        self.secret = secret
        self.transport = transport
        self.calls = []
        self.stop_reason = None
        self.retry_of = retry_of
        self.prior_cost = prior_cost
        self.max_calls = RETRY_CALLS if retry_of else MAX_CALLS
        self.bounded = bounded

    def stop(self, reason):
        self.stop_reason = self.stop_reason or reason
        raise provider.ProviderError("provider_error")

    def request(self, host, port, path, key, payload):
        if self.stop_reason or len(self.calls) >= self.max_calls:
            self.stop("已到单题请求上限或预算不足")
        try:
            spent = self.prior_cost + sum(upper_cost(c) for c in self.calls)
        except ValueError:
            self.stop("请求用量不完整，已暂停")
        if spent + RESERVE > LIMIT:
            self.stop("剩余预算不够预留下一次请求")
        if ((host, port, path, key) != ("api.deepseek.com", 443, "/chat/completions", CONFIG["api_key"])
                or payload.get("model") != "deepseek-flash" or payload.get("thinking") != {"type":"disabled"}
                or not 0 < payload["max_tokens"] <= OUTPUT_LIMIT):
            self.stop("目标地址、模型或输出限制不符")
        tools = [t for t in payload.get("tools", []) if t["function"]["name"] in READ_ONLY]
        messages = payload["messages"]
        if not tools:
            self.stop("未提供允许的只读工具")
        reasons = []
        if (self.bounded and len(messages) >= 2 and messages[-2]["role"] == "tool"
                and messages[-1] == {"role":"user", "content":REPEAT_HINT}):
            messages = messages[:-1]
            reasons.append("repeat_hint")
        if [m["content"] for m in messages if m["role"] == "user"] != [CASES["Q1"][0]]:
            self.stop("单题消息出现额外用户输入")
        chars = sum(len(m["content"]) for m in messages if m["role"] == "tool")
        if self.bounded and chars > TOOL_CHARS:
            messages = bounded_messages(messages)
            reasons.append("tool_size")
        sent_chars = sum(len(m["content"]) for m in messages if m["role"] == "tool")
        if sent_chars > TOOL_CHARS:
            self.stop("工具返回的论文片段超过字符限制")
        if self.bounded and len(self.calls) + 1 == self.max_calls:
            reasons.append("last_request")
        outgoing = dict(payload, tools=tools, messages=messages)
        if reasons:
            outgoing["tool_choice"] = "none"
        call = {"usage_state": "unknown", "started_utc": datetime.now(timezone.utc).isoformat(),
                "tool_chars":chars, "sent_tool_chars":sent_chars, "finish_reasons":reasons}
        return self.exchange(host, port, path, outgoing, call, READ_ONLY)

    def exchange(self, host, port, path, outgoing, call, allowed):
        """各试测在校验任务范围及预留预算后，共用同一响应和用量校验。"""
        self.calls.append(call)
        try:
            status, raw = self.transport(host, port, path, self.secret, outgoing)
        except (TimeoutError, OSError, provider.ProviderError):
            self.stop_reason = "连接异常，核对账单后再决定是否重试"
            raise
        if status != 200:
            self.stop_reason = f"HTTP {status}，已停止请求"
            return status, b""
        try:
            body = json.loads(raw)
            usage = normalize_usage(body.get("usage"))
            if usage["usage_state"] != "complete" or usage.get("invalid_detail"):
                self.stop("用量缺失或不一致，请核对账单")
            try:
                call.update(cache_counts(body["usage"], usage))
            except ValueError:
                self.stop("缓存计数不一致，请核对账单")
            call.update(usage)
            call["peak_uncached_cny"] = (usage["input_tokens"] * INPUT_PRICE +
                                          usage["output_tokens"] * OUTPUT_PRICE) / 1_000_000
            if usage["input_tokens"] > INPUT_LIMIT or usage["output_tokens"] > outgoing["max_tokens"]:
                self.stop("用量超过预留范围，请核对账单")
            message = body["choices"][0]["message"]
            if self.secret in json.dumps(message, ensure_ascii=False):
                self.stop("响应含凭证，已拦截")
            if any(c["function"]["name"] not in allowed for c in message.get("tool_calls") or []):
                self.stop("模型请求了本题范围外的工具")
            call["tool_names"] = [c["function"]["name"] for c in message.get("tool_calls") or []]
            if outgoing.get("tool_choice") == "none" and call["tool_names"]:
                self.stop("收尾请求仍返回了工具调用")
        except (KeyError, IndexError, AttributeError, TypeError, ValueError, RecursionError):
            self.stop("模型响应格式异常，请核对账单")
        return status, raw

    async def collect(self, client, config, paper):
        res = await client.post("/sessions", json={"paper_id": paper["paper_id"]})
        require(res.status_code == 201, "无法创建试测会话")
        chat = "/sessions/" + res.json()["session_id"]
        question = CASES["Q1"][0]
        report = {"case":"Q1", "question":question, "model":"deepseek-flash", "status":"failed",
                  "paper_sha256":PAPER_HASH, "requests":self.calls, "retrieval":"pypdf + BM25"}
        report.update(max_calls=self.max_calls, retry_of=self.retry_of, prior_peak_cny=self.prior_cost/1_000_000,
                      bounded=self.bounded)
        start = monotonic()
        try:
            path = await send(client, chat, dict(config, question=question, request_id=uuid4().hex))
            state = await finished(client, path)
            report.update(run_id=state["run_id"], elapsed_ms=round((monotonic()-start)*1000))
            steps = events(await client.get(path + "/events"))
            report["tools"] = [e["data"]["tool"] for e in steps
                               if e["event"] in ("tool.completed", "tool.failed")]
            report["failed_tools"] = [e["data"]["tool"] for e in steps if e["event"] == "tool.failed"]
            if state["status"] != "completed":
                report["error"] = self.stop_reason or state.get("error_code") or state["status"]
                return report
            result = state["result"]
            report["answer"] = result["answer"]
            refs = await excerpts(client, result, paper)
            report["sources"] = [{"number": ref["number"], "page": ref.get("page_number"),
                                  "section":ref.get("section_path"), "text":refs[ref["number"]]}
                                 for ref in result["citations"]]
            report["status"] = "pending_review"
        except (ValueError, TimeoutError, KeyError, IndexError, AssertionError) as exc:
            report["error"] = self.stop_reason or type(exc).__name__
        return report


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--live-q1", action="store_true", help="向 DeepSeek 发送 Q1，可能计费")
    parser.add_argument("--save-local", action="store_true", help="将单题报告另存到 data/evaluations/deepseek-q1")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--retry-q1", action="store_true", help="只在上次四请求触顶时，另起会话复测，最多八次")
    mode.add_argument("--bounded-q1", action="store_true", help="在原范围检查拦截后进行受限收尾对照")
    parser.add_argument("--paper", type=Path, default=PAPER)
    args = parser.parse_args()
    pdf = paper_pdf(args.paper)
    print("Q1 · 公开论文 1912.01214v1 · deepseek-flash 非思考模式。")
    try:
        retry_of, prior = (retry_budget(REPORT_DIR, bounded=args.bounded_q1)
                           if args.retry_q1 or args.bounded_q1 else (None, 0))
    except (OSError, ValueError, TypeError, AttributeError) as err:
        parser.error(str(err))
    count = RETRY_CALLS if retry_of else MAX_CALLS
    print(f"付费模式将发送系统提示、只读工具定义、Q1 和工具返回的相关片段。本次最多 {count} 次请求。")
    print(f"按 2026-12-20 高峰费率，已计入此前 {prior/1_000_000:.6f} 元，"
          f"每次发送前预留 {RESERVE/1_000_000:.6f} 元，计划总上限 10 元。请先核对官网价格。")
    if not args.live_q1:
        print("仅预览。没有网络请求。")
        return 0
    if not sys.stdin.isatty():
        parser.error("只能在交互终端输入密钥。")
    if retry_of:
        args.save_local = True
    if args.save_local:
        REPORT_DIR.mkdir(parents=True, exist_ok=True)
    with patch.dict(os.environ, PAPERLENS_QA_QUEUE="local", PAPERLENS_RAG_QUEUE="local"), \
            temporary_postgres() as engine, TemporaryDirectory(prefix="pl-q1-") as folder:
        prepare_retrieval(engine)
        secret = getpass("在本机输入本次使用的 DeepSeek Key，留空退出：").strip()
        if not secret:
            return 0
        if not secret.isascii() or not secret.isprintable() or " " in secret or len(secret) < 12:
            parser.error("Key 格式不正确，未发送。")
        probe = Probe(secret, provider._request, retry_of=retry_of, prior_cost=prior, bounded=args.bounded_q1)
        report = asyncio.run(run(Path(folder), ["Q1"], pdf, q1_probe=probe))
        if secret in json.dumps(report, ensure_ascii=False):
            parser.error("结果包含凭证，已阻止输出和保存。")
        if args.save_local:
            path = save_local(report, REPORT_DIR)
            print("本机报告已保存", path)
    # 只在本机展示，转义控制字符，避免把模型输出解释为终端控制指令。
    display = {k:v for k,v in report.items() if k != "sources"} if args.save_local else report
    print(json.dumps(display, ensure_ascii=False, indent=2))
    return int(report["status"] != "pending_review")


if __name__ == "__main__":
    raise SystemExit(main())
