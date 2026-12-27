"""4D-2 合成材料 A 的 Q2 与 H1。默认只预览，显式启动后共用一次隐藏输入和本地预算。"""

import argparse
import asyncio
from datetime import datetime, timezone
from getpass import getpass
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import monotonic
from unittest.mock import patch
from uuid import uuid4

from app.agents.agent import MAIN, PLANNER
from app.db.postgres import prepare_retrieval
from app.llm import provider
from tests.pg_fixture import temporary_postgres
from tests.phase4_deepseek import (
    INPUT_LIMIT, INPUT_PRICE, LIMIT, OUTPUT_PRICE, Probe, READ_ONLY, REPORT_DIR,
    TOOL_CHARS, bounded_messages, upper_cost,
)
from tests.phase4_pilot import delivery, events, excerpts, file_list, finished, require, send, upload, workbench
from tests.pilot_fixtures import CASES, synthetic_pdf
from tests.test_chat import CONFIG


OUTPUT = REPORT_DIR.parent / "deepseek-q2-h1"
PRESENTATION = READ_ONLY | {"list_artifacts", "read_artifact", "plan_presentation",
                            "render_presentation", "preview_presentation"}
CAPS = {("Q2", 1): 8, ("H1", 1): 20, ("H1", 2): 0, ("H1", 3): 20}
EXTENSIONS = {"plan":"json", "outline":"md", "html":"html", "report":"json", "screenshot":"png"}


def prior_budget(folder):
    """把已有 Q1 报告全部按高峰未命中计费，任何未知用量先核账。"""
    total = 0
    for p in folder.glob("*.json"):
        report = json.loads(p.read_text(encoding="utf8"))
        require(report["case"] == "Q1" and report["model"] == "deepseek-flash", "无法识别既有报告")
        total += sum(upper_cost(c) for c in report["requests"])
    return total


class TaskProbe(Probe):
    """在独立工作台中只放行固定任务。所有计费模型调用和 JSON 修复都从同一出口经过。"""

    def begin(self, case, turn):
        self.case, self.turn = case, turn
        self.before = len(self.calls)
        self.cap = CAPS[case, turn]

    def request(self, host, port, path, key, payload):
        if self.stop_reason:
            self.stop(self.stop_reason)
        if (host, port, path, key) != ("api.deepseek.com", 443, "/chat/completions", CONFIG["api_key"]):
            self.stop("请求地址未获允许")
        if payload.get("model") != "deepseek-flash" or payload.get("thinking") != {"type":"disabled"}:
            self.stop("模型不符")
        if len(self.calls)-self.before >= self.cap:
            self.stop("本轮已达到请求上限")
        messages = payload["messages"]
        system = messages[0]["content"]
        users = [m["content"] for m in messages if m["role"] == "user"]
        question = CASES[self.case][self.turn-1]
        is_json = payload.get("response_format") == {"type":"json_object"}
        allowed = READ_ONLY if self.case == "Q2" else PRESENTATION
        if not users or messages[0]["role"] != "system":
            self.stop("缺少固定任务消息")
        if is_json or system == PLANNER:
            if (self.case != "H1" or not users[0].startswith("用户原话 " + question + "\n规划建议 ")
                    or (is_json and ("页面 schema" not in system or payload.get("tools")))):
                self.stop("规划任务或结构化请求不在试测范围内")
            stage = "plan_json" if is_json else "planner"
            allowed = set() if is_json else READ_ONLY | {"read_artifact"}
        else:
            if not system.startswith(MAIN) or question not in users:
                self.stop("当前问题不在试测范围内")
            if self.turn == 1 and users[0] != question:
                self.stop("新会话混入其他问题")
            stage = "main"
        output = payload["max_tokens"]
        if type(output) is not int or not 0 < output <= (8192 if is_json else 3000):
            self.stop("输出限制不符")
        spent = self.prior_cost + sum(upper_cost(c) for c in self.calls)
        if spent + INPUT_LIMIT*INPUT_PRICE + output*OUTPUT_PRICE > LIMIT:
            self.stop("余额不足以预留下一次请求")
        outgoing = dict(payload)
        if not is_json:
            outgoing["tools"] = [t for t in payload["tools"] if t["function"]["name"] in allowed]
            if not outgoing["tools"]:
                self.stop("当前步骤没有可用工具")
        chars = sum(len(m["content"]) for m in messages if m["role"] == "tool")
        if chars > TOOL_CHARS:
            outgoing["messages"] = bounded_messages(messages)
        sent = sum(len(m["content"]) for m in outgoing["messages"] if m["role"] == "tool")
        if sent > TOOL_CHARS:
            self.stop("工具返回超出发送范围")
        finish = not is_json and (len(self.calls)-self.before+1 == self.cap or
                                  (self.case == "Q2" and chars > TOOL_CHARS))
        if finish:
            outgoing["tool_choice"] = "none"
        call = dict(case=self.case, turn=self.turn, stage=stage, usage_state="unknown",
                    started_utc=datetime.now(timezone.utc).isoformat(), tool_chars=chars,
                    sent_tool_chars=sent, force_answer=finish)
        return self.exchange(host, port, path, outgoing, call, allowed)


def write_report(folder, report, secret):
    raw = json.dumps(report, indent=2, ensure_ascii=False)
    require(secret not in raw, "禁止写入含凭证的记录")
    tmp = folder / "report.tmp"
    tmp.write_text(raw, encoding="utf8")
    tmp.replace(folder / "report.json")


async def archive(client, chat, folder, secret):
    """临时工作台回收前，按真实交付版本保存可打开的成品、原稿、截图和检查报告。"""
    files = []
    for row in await file_list(client, chat):
        if row["kind"] not in EXTENSIONS:
            continue
        item = await client.get("/artifacts/" + row["artifact_id"])
        require(item.status_code == 200 and item.content, "无法下载已登记的文件")
        require(secret.encode() not in item.content, "禁止写入含凭证的文件")
        name = Path(row["filename"]).name
        require(name == row["filename"] and name.endswith("." + EXTENSIONS[row["kind"]])
                and ":" not in name and "\\" not in name, "产物文件名异常")
        target = folder / name
        if target.exists():
            require(target.read_bytes() == item.content, "旧版内容被覆盖")
        else:
            target.write_bytes(item.content)
        files.append({"file":name, "version":row["revision"], "kind":row["kind"]})
    return files


async def evaluate(client, config, paper, probe, report, folder, case):
    session = await client.post("/sessions", json={"paper_id":paper["paper_id"]})
    require(session.status_code == 201, "无法创建试测会话")
    chat = "/sessions/" + session.json()["session_id"]
    task = {"case":case, "status":"running", "turns":[]}
    report["cases"].append(task)
    saved = {}
    for turn, question in enumerate(CASES[case], 1):
        probe.begin(case, turn)
        row = {"turn":turn, "question":question}
        task["turns"].append(row)
        print(f"{case} 第 {turn} 轮进行中…", flush=True)
        start = monotonic()
        try:
            path = await send(client, chat, dict(config, question=question, request_id=uuid4().hex))
            row["run_id"] = path.rsplit("/", 1)[-1]
            state = await finished(client, path)
            row.update(status=state["status"], elapsed_ms=round((monotonic()-start)*1000))
            timeline = events(await client.get(path + "/events"))
            row["tools"] = [{"name":e["data"]["tool"], "status":e["event"].split(".")[1]}
                            for e in timeline if e["event"] in ("tool.completed", "tool.failed")]
            if case == "H1":
                task["files"] = await archive(client, chat, folder, probe.secret)
            require(state["status"] == "completed", probe.stop_reason or state.get("error_code") or state["status"])
            result = state["result"]
            row["answer"] = result["answer"]
            if case == "Q2":
                texts = await excerpts(client, result, paper)
                row["sources"] = [{"number":r["number"], "page":r.get("page_number"),
                                   "text":texts[r["number"]]} for r in result["citations"]]
            else:
                row.update(await delivery(client, chat, result, turn, saved, paper, fixed=False))
                if turn == 2:
                    require(row["page_2_title"] != "实验设计", "原题同名，无法验证改动")
        except (ValueError, AssertionError, KeyError, IndexError, TimeoutError, TypeError) as err:
            row["error"] = probe.stop_reason or (str(err) if type(err) is ValueError else type(err).__name__)
            task["status"] = "failed"
            break
        finally:
            row["requests"] = len(probe.calls)-probe.before
            write_report(folder, report, probe.secret)
    else:
        task["status"] = "pending_review"
    print(case, task["status"], flush=True)
    write_report(folder, report, probe.secret)


async def batch(root, folder, probe):
    report = {"model":"deepseek-flash", "thinking":False, "material":"A", "retrieval":"pypdf + BM25",
              "prior_peak_cny":probe.prior_cost/1_000_000, "requests":probe.calls, "cases":[]}
    async with workbench(root, probe) as (client, config):
        _, paper = await upload(client, synthetic_pdf())
        for case in ("Q2", "H1"):
            if probe.stop_reason:
                break
            await evaluate(client, config, paper, probe, report, folder, case)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--live", action="store_true", help="使用 DeepSeek 运行一次 Q2 和 H1，可能计费")
    args = parser.parse_args()
    prior = prior_budget(REPORT_DIR)
    print("Q2 和 H1 只用合成材料 A。会发送系统提示、工具定义、问题、测试记录和合成稿件。")
    print(f"Q1 已计入 {prior/1_000_000:.6f} 元，沿用 10 元总预算，每次按高峰费率预留。")
    print("Q2 上限 8 次，H1 三轮上限分别为 20、0、20 次。仅使用 deepseek-flash 非思考模式。")
    if not args.live:
        print("仅预览，未读取凭证或请求模型。")
        return 0
    if OUTPUT.exists():
        parser.error(f"已存在试测目录，请先查看其中的 report.json，避免重复付费。{OUTPUT}")
    if not sys.stdin.isatty():
        parser.error("请在交互终端中操作。")
    with patch.dict(os.environ, PAPERLENS_QA_QUEUE="local", PAPERLENS_RAG_QUEUE="local"), \
            temporary_postgres() as engine, TemporaryDirectory(prefix="pl-tasks-") as root:
        prepare_retrieval(engine)
        secret = getpass("本机隐藏输入 DeepSeek 官方 Key，留空退出：").strip()
        if not secret:
            return 0
        if len(secret) < 12 or not secret.isascii() or not secret.isprintable() or " " in secret:
            parser.error("凭证格式错误，未发送。")
        probe = TaskProbe(secret, provider._request, prior_cost=prior)
        OUTPUT.mkdir(parents=True, exist_ok=False)
        report = asyncio.run(batch(Path(root), OUTPUT, probe))
    print("本机试测结果", OUTPUT / "report.json")
    return int(len(report["cases"]) != 2 or any(c["status"] == "failed" for c in report["cases"]))


if __name__ == "__main__":
    raise SystemExit(main())
