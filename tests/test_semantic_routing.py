"""真实接单与执行器结合脚本化路由模型，验证任务指向、禁止动作和重复提交。"""
import json

import pytest

from app.llm import provider
from tests.test_agent import anyio_backend, live, file_list
from tests.test_chat import done, send

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("paper_db")]


def proposed():
    return dict(action="resume", target_task_id="T1", focus_policy="set",
                goal="接续汇报，只交大纲", deliveries=["outline"], stages=[
                    dict(id="S1",name="查证",goal="核实论文",depends_on=[],
                         required_capabilities=["evidence_retrieval"],accept="找到论文依据"),
                    dict(id="S2",name="写稿",goal="整理汇报",depends_on=["S1"],
                         required_capabilities=["presentation_planning"],accept="大纲和源稿已保存")])


async def paused(live, monkeypatch):
    app,c,_,_,chat,data,model = live
    data.pop("mode")
    def fail(*_):
        raise provider.ProviderError("agent_limit")
    with monkeypatch.context() as patch:
        patch.setattr(provider, "post_message", fail)
        prev = await done(c, await send(c,chat,data),"failed")
    return app,c,chat,data,model,prev


async def test_status_never_calls_model_or_steals_focus(live, monkeypatch):
    app,c,chat,data,_,prev = await paused(live,monkeypatch)
    before = (await c.get(chat)).json()["focus_task"]
    monkeypatch.setattr(provider,"post_message",lambda *_: pytest.fail("查询不能调用模型"))
    res = await done(c,await send(c,chat,{**data,"question":"先别继续，告诉我做到哪儿了","request_id":"status"}))
    assert "暂停" in res["result"]["answer"]
    assert res["route_source"] == "rule"
    assert "组会演示" in res["result"]["answer"]
    assert [s["id"] for s in res["plan"]["stages"]] == ["report"]
    assert res["plan"]["stages"][0]["status"] == "passed"
    assert (await c.get(chat)).json()["focus_task"] == before
    assert not await file_list(c, chat)


@pytest.mark.parametrize("invalid", [0,1,2])
async def test_resume_with_constraint(live,monkeypatch,invalid):
    app,c,chat,data,model,prev = await paused(live,monkeypatch)
    model.outline = True
    calls = []
    def answer(url,key,payload):
        if payload.get("response_format") and "AgentDecision" in payload["messages"][0]["content"]:
            calls.append(payload)
            assert prev["run_id"] not in json.dumps(payload)
            assert "组会演示" in payload["messages"][1]["content"]
            result = proposed()
            if len(calls)<=invalid:
                result["target_task_id"] = "T9"
            return {"content":json.dumps(result)}
        return model(url,key,payload)
    monkeypatch.setattr(provider,"post_message",answer)
    body = {**data,"request_id":"continue","question":"继续，但这次只交大纲"}
    path = await send(c,chat,body)
    res = await done(c,path,"failed" if invalid==2 else "completed")
    assert len(calls)==min(invalid+1,2)
    assert res["question"] == body["question"]
    assert await send(c,chat,body) == path
    assert "decision_json" not in res and "route_snapshot_json" not in res
    if invalid==2:
        assert not await file_list(c,chat)
        assert (await c.get(chat)).json()["focus_task"]["last_run_id"] == prev["run_id"]
        assert res["error_code"]=="route_invalid"
        retried = await c.post(path+"/retry",json={k:v for k,v in {**data,"request_id":"retry"}.items() if k!="question"})
        assert retried.status_code==202
        ok = await done(c,"/runs/"+retried.json()["run_id"])
        assert ok["continued_from_run_id"]==prev["run_id"]
        return
    assert res["conversation_task_id"]==prev["conversation_task_id"]
    assert res["continued_from_run_id"]==prev["run_id"]
    assert res["route_source"]=="model"
    assert res["plan"]["delivery"] == "outline"
    assert [s["id"] for s in res["plan"]["stages"]] == ["evidence","draft"]
    assert res["plan"]["version"] == 1
    assert res["plan"]["stages"][0]["goal"] == "核实论文"
    assert all(s["status"] == "passed" for s in res["plan"]["stages"])
    assert {a["kind"] for a in await file_list(c,chat)}=={"plan","outline"}
    with app.state.chat.store.db.connection() as db:
        raw = db.execute("SELECT decision_json FROM runs WHERE run_id=?",(res["run_id"],)).fetchone()[0]
        assert json.loads(raw)["deliveries"]==["outline"]


async def test_reference_keeps_focus_and_reuses_question_task(live,monkeypatch):
    app,c,chat,data,model,prev = await paused(live,monkeypatch)
    def answer(url,key,payload):
        if payload.get("response_format"):
            assert "Encoder" in payload["messages"][1]["content"]
            reply = proposed()
            reply.update(action="follow_up",target_task_id="Q1",goal="简单解释 Encoder",
                         focus_policy="keep",deliveries=["answer"],stages=reply["stages"][:1])
            return {"content":json.dumps(reply)}
        assert not payload.get("tools")
        return {"content":"Encoder [1]"}
    monkeypatch.setattr(provider,"post_message",answer)
    aside = await done(c,await send(c,chat,dict(data,request_id="aside",question="cedar Encoder 是什么")))
    follow = await done(c,await send(c,chat,dict(data,request_id="next",question="刚才的解释再简单一点，cedar")))
    assert follow["conversation_task_id"]==aside["conversation_task_id"]
    for reply in (aside, follow):
        assert [s["id"] for s in reply["plan"]["stages"]] == ["evidence", "answer"]
        assert reply["plan"]["version"] == 1
        assert all(s["status"] == "passed" for s in reply["plan"]["stages"])
    assert (await c.get(chat)).json()["focus_task"]["last_run_id"]==prev["run_id"]


async def test_stale_response_cannot_attach_to_other_focus(live, monkeypatch):
    app,c,chat,data,_,prev = await paused(live,monkeypatch)
    def stale(url,key,payload):
        with app.state.chat.store.db.connection(write=True) as db:
            db.execute("UPDATE sessions SET focus_revision=focus_revision+1")
        return {"content":json.dumps(proposed())}
    monkeypatch.setattr(provider,"post_message",stale)
    body = dict(data,request_id="stale",question="继续，但这次只交大纲")
    result = await done(c,await send(c,chat,body),"failed")
    assert result["error_code"]=="route_changed" and not result["conversation_task_id"]
    assert (await c.get(chat)).json()["focus_task"]["last_run_id"]==prev["run_id"]
    assert not await file_list(c,chat)
