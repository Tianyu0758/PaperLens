"""4D-2 本地试跑。固定模型回复，实际上传、检索、回查、下载并用浏览器检查两版演示。"""

import argparse
import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from html import escape
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from time import monotonic
from unittest.mock import patch
from uuid import uuid4

from app.db.postgres import prepare_retrieval
from app.llm import provider
from app.rag.settings import RagSettings
from tests.pg_fixture import temporary_postgres
from tests.pilot_fixtures import CASES, PAPER, PAPER_HASH, paper_pdf, reply, synthetic_pdf
from tests.test_agent import file_list
from tests.test_chat import CONFIG, ROOT, events, send
from tests.test_papers import register, running, upload


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


class LocalModel:
    """阻断真实 HTTP。模拟服务端只接收当前用例的假密钥，按轮记录请求计数。"""

    def __init__(self):
        self.case, self.turn = None, 0
        self.requests = 0
        self.problem = None

    def request(self, host, port, path, key, payload):
        self.requests += 1
        try:
            require(host == "api.deepseek.com" and port == 443 and path == "/chat/completions"
                    and key == CONFIG["api_key"] and payload["model"] == "deepseek-flash"
                    and payload["thinking"] == {"type": "disabled"}, "请求配置与模拟协议不符")
            message = reply(self.case, self.turn, payload)
            return 200, json.dumps({"choices": [{"message": message}]}).encode()
        except (KeyError, IndexError, ValueError, StopIteration) as exc:
            self.problem = f"模拟回复构造失败 {type(exc).__name__}，请核对实际取证结果"
            raise provider.ProviderError("invalid_response") from None


def qa_checks(case, answer, excerpts):
    """仅校验固定样例的事实锚点，不能用词面命中给真实模型的自然语言自动打分。"""
    cited = {int(n) for n in re.findall(r"\[(\d+)\]", answer)}
    require(cited and cited <= excerpts.keys(), "正文引用缺失或编号无效")
    support = " ".join(excerpts[n] for n in cited)
    if case == "Q1":
        for pattern in ("Europarl", "Multi[- ]?UN"):
            require(re.search(pattern, answer, re.I), "Q1 漏答数据集")
            require(re.search(pattern, support, re.I), "Q1 正文所引片段未涵盖两项")
        require(answer.count("。") == 1 and "\n" not in answer, "Q1 未按一句话回答")
    else:
        require("80%" in support and "85%" in support, "Q2 引用未同时给出基线和新方法")
        require(re.search(r"(?<![\d.])5\s*个百分点", answer), "Q2 差值或单位错误")
        require("无法判断" in answer and "无法给出" in answer and
                not re.search(r"p\s*(?:值)?\s*(?:[<>=≤≥约为]|是)*\s*[\d.]", answer, re.I),
                "Q2 需要明确证据不足且不报告 p 值")
    return {"cited_numbers": sorted(cited), "fixture_answer": answer}


async def excerpts(client, result, paper):
    """按工作台打开引用时使用的论文、批次、偏移量和长度回读。"""
    evidence = {}
    for ref in result["citations"]:
        require(ref["paper_id"] == paper["paper_id"] and
                ref["ingestion_id"] == paper["active_ingestion_id"], "引用归属或入库批次错误")
        params = {k: ref[k] for k in ("ingestion_id", "offset", "limit")}
        field = "chunk_id" if ref.get("chunk_id") else "section_id"
        params[field] = ref[field]
        res = await client.get("/papers/" + paper["paper_id"] + "/read", params=params)
        require(res.status_code == 200 and res.json()["results"], "来源无法打开")
        evidence[ref["number"]] = res.json()["results"][0]["text"]
    return evidence


def check_edit(old, new, plan_id):
    expected = deepcopy(old)
    require(expected["slides"][1]["title"] != "实验设计", "初稿与目标同名，无法验证修改")
    expected["slides"][1]["title"] = "实验设计"
    expected.update(revision=2, parent_artifact_id=plan_id)
    require(new == expected, "第 2 页标题、其他字段或版本链与预期不符")


async def delivery(client, chat, result, turn, saved, paper, *, fixed=True):
    """逐轮检查所有已发布的版本，避免只检查最新文件而遗漏覆盖旧版。"""
    rows = await file_list(client, chat)
    files = {}
    for row in rows:
        if row["kind"] == "screenshot":
            continue
        key = row["kind"], row["revision"]
        require(key not in files, "同一版本重复交付")
        item = await client.get("/artifacts/" + row["artifact_id"])
        require(item.status_code == 200 and item.content, "交付物无法下载")
        files[key] = (row["artifact_id"], item.content)
    expected = {("plan", 1), ("outline", 1)}
    if turn >= 2:
        expected.update({("html", 1), ("report", 1)})
    if turn == 3:
        expected.update({(kind, 2) for kind in ("plan", "outline", "html", "report")})
    require(files.keys() == expected, "未按约定交付或提前渲染")
    require(all(files[k] == v for k, v in saved.items()), "旧版本文件被替换")
    saved.update(files)
    first_id, original = files["plan", 1]
    old = json.loads(original)
    require(len(old["slides"]) == 4, "汇报页数错误")
    evidence = {r["evidence_id"]:r for r in old["evidence"]}
    require(all(r["paper_id"] == paper["paper_id"] and r["ingestion_id"] == paper["active_ingestion_id"]
                for r in evidence.values()), "演示引用归属或批次错误")
    if fixed:
        require([s["title"] for s in old["slides"]] == ["研究问题", "研究方法", "实验结果", "研究局限"],
                "固定示例主题或顺序错误")
        facts = old["slides"][2]
        support = " ".join(evidence[k]["text"] for k in facts["evidence_ids"])
        require(all(v in support and v in " ".join(facts["bullets"]) for v in ("80%", "85%")),
                "结果页的两组数据或引用不完整")
    if turn == 1:
        offer = result.get("next_action", {})
        require(result["kind"] == "outline" and offer.get("plan_id") == first_id and
                offer.get("revision") == 1, "未提供针对当前版本的确认入口")
        return {"delivery": "outline", "version": 1}
    version = turn-1
    require(result["kind"] == "html", "没有交付 HTML")
    deck = json.loads(files["plan", version][1])
    if turn == 3:
        check_edit(old, deck, first_id)
    html = files["html", version][1].decode("utf8")
    require("PaperLensPresentation" in html and f'<h1>{escape(deck["slides"][1]["title"])}</h1>' in html
            and f'name="paperlens-source" content="{files["plan", version][0]}"' in html
            and f'name="paperlens-revision" content="{version}"' in html,
            "成品与目标源稿、版次或第 2 页标题不符")
    report = json.loads(files["report", version][1])
    require(report.get("html_artifact_id") == files["html", version][0]
            and report.get("passed") and len(report["pages"]) == 4,
            "四页浏览器检查未通过：" + report["status"])
    return {"delivery": "html", "version": version, "browser_pages": len(report["pages"]),
            "page_2_title": deck["slides"][1]["title"]}


async def finished(client, path):
    async with asyncio.timeout(150):
        while True:
            res = await client.get(path)
            require(res.status_code == 200, "任务状态不可用")
            row = res.json()
            if row["finished_at"]:
                return row
            await asyncio.sleep(.05)


async def trial(client, config, case, paper, model):
    created = await client.post("/sessions", json={"paper_id": paper["paper_id"]})
    require(created.status_code == 201, "无法创建独立会话")
    chat = "/sessions/" + created.json()["session_id"]
    saved = {}
    summary = {"case": case, "planned_turns": len(CASES[case]), "turns": [], "status": "failed"}
    for index, question in enumerate(CASES[case], 1):
        model.case, model.turn, model.problem = case, index, None
        before, start = model.requests, monotonic()
        record = {"turn": index, "question": question}
        summary["turns"].append(record)
        try:
            path = await send(client, chat, dict(config, question=question, request_id=uuid4().hex))
            state = await finished(client, path)
            record["run_id"] = state["run_id"]
            record["elapsed_ms"] = round(1000*(monotonic()-start))
            record["mock_requests"] = model.requests-before
            timeline = events(await client.get(path + "/events"))
            record["tools"] = [e["data"]["tool"] for e in timeline if e["event"] == "tool.completed"]
            record["failed_tools"] = [e["data"]["tool"] for e in timeline if e["event"] == "tool.failed"]
            require(state["status"] == "completed", model.problem or state.get("error_code") or state["status"])
            result = state["result"]
            if case == "H1":
                if index == 2:
                    require(record["mock_requests"] == 0, "确认已有源稿时重复请求模型")
                record.update(await delivery(client, chat, result, index, saved, paper))
            else:
                refs = await excerpts(client, result, paper)
                record.update(qa_checks(case, result["answer"], refs))
                record["cited_pages"] = [r.get("page_number") for r in result["citations"]
                                         if r["number"] in record["cited_numbers"]]
        except (AssertionError, ValueError, KeyError, IndexError, TimeoutError) as exc:
            record["error"] = str(exc) if type(exc) is ValueError else type(exc).__name__
            break
    else:
        summary["status"] = "passed"
    return summary


@asynccontextmanager
async def workbench(root, model):
    """各组试测使用独立临时账号、固定模型设置与调用出口。"""
    post = provider.post_message

    def nonthinking(url, key, payload):
        return post(url, key, dict(payload, thinking={"type": "disabled"}))

    with patch.object(provider, "_request", model.request), patch.object(provider, "post_message", nonthinking):
        async with running(root, RagSettings()) as (_, client):
            await register(client)
            response = await client.post(ROOT, json=dict(CONFIG, base_url="https://api.deepseek.com",
                                                        model_name="deepseek-flash"))
            require(response.status_code == 201, "无法创建临时测试配置")
            cfg = response.json()
            config = dict(mode="agent", context_epoch=1, model_config_id=cfg["config_id"],
                          model_config_revision=cfg["revision"])
            yield client, config


async def run(root, cases, pdf, *, q1_probe=None):
    if q1_probe is not None:
        require(cases == ["Q1"] and pdf and sha256(pdf).hexdigest() == PAPER_HASH,
                "单题试测只接受固定论文和 Q1")
    model = q1_probe if q1_probe is not None else LocalModel()
    async with workbench(root, model) as (client, config):
        papers = {}
        if "Q1" in cases:
            _, papers["P"] = await upload(client, pdf)
        if any(c != "Q1" for c in cases):
            _, papers["A"] = await upload(client, synthetic_pdf())
        if q1_probe is not None:
            return await q1_probe.collect(client, config, papers["P"])
        trials = [await trial(client, config, c, papers["P" if c == "Q1" else "A"], model) for c in cases]
    return {"mode": "offline_fixture", "external_calls": 0, "mock_requests": model.requests,
            "paper_sha256": PAPER_HASH if pdf else None, "retrieval": "pypdf + BM25", "cases": trials}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", choices=list(CASES), action="append", help="可多次指定，默认跑全部三题")
    parser.add_argument("--paper", type=Path, default=PAPER, help="1912.01214v1.pdf 本机路径")
    args = parser.parse_args()
    cases = args.case or list(CASES)
    pdf = paper_pdf(args.paper) if "Q1" in cases else None
    with patch.dict(os.environ, PAPERLENS_QA_QUEUE="local", PAPERLENS_RAG_QUEUE="local"), \
            temporary_postgres() as engine, TemporaryDirectory(prefix="pl-pilot-") as folder:
        prepare_retrieval(engine)
        report = asyncio.run(run(Path(folder), cases, pdf))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return int(any(r["status"] != "passed" for r in report["cases"]))


if __name__ == "__main__":
    raise SystemExit(main())
