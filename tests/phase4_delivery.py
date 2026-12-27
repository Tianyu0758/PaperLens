"""复跑第 40 节的交付对照。固定模型回复，实际执行任务、校验事件并下载成果。"""

import argparse
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from app.db.postgres import prepare_retrieval
from app.llm import provider
from app.presentation import presentation_service
from tests.agent_fixtures import DemoModel
from tests.pg_fixture import temporary_postgres
from tests.test_agent import file_list, simulated_inspection
from tests.test_chat import done, events, send, setup
from tests.test_papers import running

# 保留原来的 A 至 D 组，后续新增措辞单独统计，避免改变前后对照的分母。
BASE = {
    "A": ("只要大纲，先别生成 HTML。", "outline"),
    "B": ("只需要大纲，先别生成 HTML。", "outline"),
    "C": ("只需要大纲，HTML 先别生成。", "outline"),
    "D": ("请先生成大纲，再生成 HTML。", "html"),
}
EXTRA = {
    "E": ("仅需提纲", "outline"),
    "F": ("大纲给我就行", "outline"),
    "G": ("先出大纲，等我确认后再做 HTML", "outline"),
}


async def trial(client, chat, data, rid, question, target, render):
    model = DemoModel(outline=not render)

    def reply(url, key, payload):
        last = payload["messages"][-1]
        if last["role"] == "tool" and not json.loads(last["content"]).get("ok", True):
            return {"content": "工具请求未完成，保留已有大纲。"}
        return model(url, key, payload)

    expect_html = target == "html" and render
    missing = target == "html" and not render
    request = dict(data, mode="agent", request_id=rid, question=question)
    with patch.object(provider, "post_message", reply):
        path = await send(client, chat, request)
        state = await done(client, path, "failed" if missing else "completed")
    calls = [e["event"] for e in events(await client.get(path + "/events"))
             if e["data"].get("tool") == "render_presentation" and e["event"] in ("tool.completed", "tool.failed")]
    expected_event = "tool.completed" if expect_html else "tool.failed"
    assert calls == ([expected_event] if render else []), (rid, calls)
    if missing:
        assert state["error_code"] == "agent_incomplete", rid
    else:
        assert state["result"]["kind"] == target, rid
    rows = await file_list(client, chat)
    kinds = sorted(r["kind"] for r in rows)
    assert kinds == (["html", "outline", "plan", "report"] if expect_html else ["outline", "plan"]), (rid, kinds)
    for row in rows:
        response = await client.get("/artifacts/" + row["artifact_id"])
        assert response.status_code == 200 and response.content, (rid, row["kind"])
        if row["kind"] == "plan":
            assert len(response.json()["slides"]) == 2, rid
    print(rid, state["status"], state.get("error_code") or "-", *calls, ",".join(kinds), flush=True)
    return state["run_id"]


async def run(root, cases):
    ids = set()
    async with running(root) as (_, client):
        _, paper, _, data = await setup(client)
        for repeat in range(1, 4):
            for label, (question, target) in cases.items():
                for render in (False, True):
                    response = await client.post("/sessions", json={"paper_id": paper})
                    assert response.status_code == 201
                    chat = "/sessions/" + response.json()["session_id"]
                    rid = f"{label}-{int(render)}-{repeat}"
                    ids.add(await trial(client, chat, data, rid, question, target, render))
    assert len(ids) == len(cases) * 6
    print(f"{len(ids)} 个独立任务均符合预期，含按要求判定未完成的对照。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--extra", action="store_true", help="只跑新增措辞 E 至 G")
    options = parser.parse_args()
    with temporary_postgres() as engine, TemporaryDirectory(prefix="pl-robust-") as folder:
        prepare_retrieval(engine)
        with patch.object(presentation_service, "_inspect", simulated_inspection):
            asyncio.run(run(Path(folder), EXTRA if options.extra else BASE))
