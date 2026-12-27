"""模拟查证片段缺失，对比可选项交付和用户明确要求时的阻断。"""
import json

import pytest

from app.llm import provider
from app.presentation import presentation_service
from tests.agent_fixtures import tool
from tests.test_agent import anyio_backend, live, file_list, simulated_inspection
from tests.test_chat import done, send
from tests.test_semantic_routing import proposed

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("paper_db")]


@pytest.mark.parametrize("required", [False,True])
async def test_author_limitations(live, monkeypatch, required):
    app,c,_,_,chat,data,model = live
    data.pop("mode")
    data["question"] = "先查证论文方法和作者自述的局限性，再制作组会汇报，生成 HTML" + ("，必须覆盖全部内容" if required else "")
    monkeypatch.setattr(presentation_service,"_inspect",simulated_inspection)
    misses = []
    original = app.state.chat.rag.for_task

    async def search(*args,**kw):
        if len(args)>2 and args[2].startswith("limits"):
            misses.append(args[2])
            return {"results":[], "warnings":[]}
        return await original(*args,**kw)

    def reply(url,key,payload):
        messages = payload["messages"]
        if "AgentDecision" in messages[0]["content"]:
            obj = dict(proposed(), action="start",target_task_id=None,deliveries=["html"])
            obj["stages"][1]["depends_on"] = ["limits"]
            obj["stages"].insert(1,dict(id="limits",name="局限性",goal="作者自述的局限性",
                depends_on=["S1"],required_capabilities=["evidence_retrieval"],accept="有原文"))
            return {"content":json.dumps(obj)}
        names = {t["function"]["name"] for t in payload.get("tools",[])}
        if "search_library" in names and "evidence_2" in messages[-1]["content"]:
            return tool("search_paper",question="limits"+str(len(misses)))
        if names=={"plan_presentation"}:
            assert "未找到作者自述的局限性" in json.dumps(messages,ensure_ascii=False)
            assert not any(m["role"]=="tool" for m in messages)
        if names=={"render_presentation"}:
            draft = next(json.loads(m["content"]) for m in messages if m["role"]=="tool")
            return tool("render_presentation",plan_artifact_id=draft["plan_artifact_id"])
        return model(url,key,payload)

    monkeypatch.setattr(app.state.chat.rag,"for_task",search)
    monkeypatch.setattr(provider,"post_message",reply)
    res = await done(c,await send(c,chat,data),"failed" if required else "completed")
    assert len(misses)==3
    files = await file_list(c,chat)
    if required:
        assert not files and res["error_code"]=="stage_evidence"
        return
    note = "未找到作者自述的局限性"
    assert note in res["result"]["answer"]
    stages = res["plan"]["stages"]
    assert stages[1]["status"]=="blocked" and note in stages[1]["gap"]
    assert all(s["status"]=="passed" for s in stages[2:])
    assert {"outline","plan","html"} <= {r["kind"] for r in files}
    for f in files:
        if f["kind"] in {"plan","outline","html"}:
            assert note in (await c.get("/artifacts/"+f["artifact_id"])).text
