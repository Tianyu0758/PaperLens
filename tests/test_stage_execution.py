"""在真实任务入口验证阶段限制、空检索和交付边界。"""
import json

import pytest

from app.llm import provider
from tests.agent_fixtures import tool
from tests.test_agent import anyio_backend, live, file_list, simulated_inspection
from tests.test_chat import done, send
from tests.test_semantic_routing import proposed
from app.presentation import presentation_service

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("paper_db")]


@pytest.mark.parametrize("scenario", ["success", "empty", "bypass", "invalid", "multiple"])
async def test_structured_presentation(live, monkeypatch, scenario):
    app,c,_,_,chat,data,model = live
    data.pop("mode")
    data["question"] = "先查看论文结构并查证方法，再做组会汇报，生成 HTML"
    monkeypatch.setattr(presentation_service, "_inspect", simulated_inspection)
    routing = []
    offered = []

    def reply(url,key,payload):
        if payload.get("response_format") and "AgentDecision" in payload["messages"][0]["content"]:
            routing.append(1)
            obj = proposed()
            obj.update(action="start",target_task_id=None,goal="查证方法并制作汇报",
                       deliveries=["outline" if scenario=="invalid" else "html"])
            obj["stages"][0]["depends_on"] = ["intro"]
            if scenario == "multiple":
                obj["stages"].insert(1,dict(id="results",name="结果",goal="查找实验结果",
                    depends_on=["S1"],required_capabilities=["evidence_retrieval"],accept="原文"))
                obj["stages"][-1]["depends_on"] = ["results"]
            obj["stages"].insert(0,dict(id="intro",name="浏览",goal="查看章节",
                depends_on=[],required_capabilities=["paper_inspection"],accept="取得论文结构"))
            return {"content":json.dumps(obj)}
        names = {t["function"]["name"] for t in payload.get("tools",[])}
        offered.append(names)
        if scenario=="bypass":
            return tool("plan_presentation",objective="跳过查证提前写稿")
        if names=={"render_presentation"}:
            draft = next(json.loads(m["content"]) for m in payload["messages"]
                         if m["role"]=="tool" and "plan_artifact_id" in m["content"])
            return tool("render_presentation",plan_artifact_id=draft["plan_artifact_id"])
        return model(url,key,payload)

    monkeypatch.setattr(provider,"post_message",reply)
    if scenario=="empty":
        original = app.state.chat.rag.for_task
        async def empty(*args,**kwargs):
            if len(args) == 2:
                return await original(*args,**kwargs)
            return {"results":[],"warnings":[]}
        monkeypatch.setattr(app.state.chat.rag,"for_task",empty)
    success = scenario in ("success","multiple")
    res = await done(c,await send(c,chat,data),"completed" if success else "failed")
    assert len(routing)==(2 if scenario=="invalid" else 1)
    if not success:
        assert not await file_list(c,chat)
        assert res["error_code"] == {"invalid":"route_invalid","bypass":"stage_tool","empty":"stage_evidence"}[scenario]
        return
    assert res["plan"]["version"]==1
    expected = ["inspect","evidence","draft","render","preview"]
    if scenario=="multiple":
        expected.insert(2,"evidence_2")
        assert any("上游查证结果" in p["messages"][1]["content"] and "查找实验结果" in p["messages"][1]["content"]
                   for p in model.calls)
    assert [s["id"] for s in res["plan"]["stages"]]==expected
    assert all(s["status"]=="passed" for s in res["plan"]["stages"])
    assert offered[0]=={"list_papers","inspect_paper"}
    assert "plan_presentation" not in offered[1]
    assert offered[expected.index("draft")]=={"plan_presentation"}
    assert res["result"]["kind"]=="html"


async def test_two_misses_allow_structure_replan(live, monkeypatch):
    from app.agents.react_graph import ReactFlow
    nodes = []
    for name in ("decide","replan","act","verify"):
        original_node = getattr(ReactFlow, name)

        async def spy(self,state,node=name,fn=original_node):
            if not self.child:
                nodes.append((node,state.get("version"),state.get("stage")))
            return await fn(self,state)
        monkeypatch.setattr(ReactFlow,name,spy)
    app,c,_,_,chat,data,model = live
    data.pop("mode")
    data["question"] = "先查证方法，再制作组会大纲"
    attempts = []
    original = app.state.chat.rag.for_task

    async def search(*args,**kwargs):
        if len(args)>2 and len(attempts)<2:
            attempts.append(args[2])
            return {"results":[],"warnings":[]}
        return await original(*args,**kwargs)

    def reply(url,key,payload):
        if "AgentDecision" in payload["messages"][0]["content"]:
            return {"content":json.dumps(dict(proposed(), action="start", target_task_id=None))}
        names = {t["function"]["name"] for t in payload.get("tools",[])}
        if names=={"search_paper","read_paper","search_library","list_papers","inspect_paper"}:
            return tool("inspect_paper")
        if "search_library" in names and len(attempts)<2:
            return tool("search_paper",question="missing"+str(len(attempts)))
        return model(url,key,payload)

    monkeypatch.setattr(provider,"post_message",reply)
    monkeypatch.setattr(app.state.chat.rag,"for_task",search)
    result = await done(c,await send(c,chat,data))
    assert attempts==["missing0","missing1"]
    assert nodes.count(("replan",1,"evidence")) == 1
    i = nodes.index(("replan",1,"evidence"))
    assert nodes[i+1:i+4] == [("act",2,"inspect"),("verify",2,"inspect"),("decide",2,"evidence")]
    assert result["plan"]["version"]==2
    assert [s["id"] for s in result["plan"]["stages"]]==["inspect","evidence","draft"]
    assert all(s["status"]=="passed" for s in result["plan"]["stages"])
