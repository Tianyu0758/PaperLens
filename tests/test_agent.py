"""研究助手的工具边界、文件归属、交互演示、局部修订和失败路径测试。不使用真实模型凭证。"""

import asyncio
import base64
import json
import os
import sqlite3
from threading import Event
from types import SimpleNamespace

import pytest

from app.llm import provider
from app.presentation import presentation_service
from app.agents import sandbox
from app.agents.agent_tools import definitions
from tests.agent_fixtures import DemoModel, tool
from tests.test_chat import setup, done, send, events
from tests.test_papers import browser, register, running, wait

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("paper_db")]


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def live(tmp_path, monkeypatch):
    model = DemoModel()
    monkeypatch.setattr(provider, "post_message", model)
    async with running(tmp_path) as (app, c):
        uid, pid, chat, data = await setup(c)
        yield app, c, uid, pid, chat, {**data,"mode":"agent","question":"做两页组会演示，生成 HTML"}, model


def simulated_inspection(raw):
    assert b"PaperLensPresentation" in raw
    return {"status":"passed","passed":True,"issues":[],"pages":[]}, []


async def file_list(c, chat):
    res = await c.get(chat+"/artifacts")
    assert res.status_code == 200, res.text
    return res.json()["artifacts"]


def find(rows, kind, version=1):
    return next(r for r in rows if r["kind"] == kind and r["revision"] == version)


async def test_html_and_revision(live, monkeypatch):
    app, c, uid, pid, chat, data, model = live
    if not os.getenv("PAPERLENS_TEST_BROWSER"):
        monkeypatch.setattr(presentation_service,"_inspect",simulated_inspection)
    path = await send(c, chat, data)
    result = await done(c, path)
    assert result["mode"] == "agent" and result["result"]["citations"]
    assert [s["id"] for s in result["plan"]["stages"]] == ["draft", "render", "preview"]
    assert all(s["status"] == "passed" for s in result["plan"]["stages"])
    rows = await file_list(c, chat)
    assert {row["artifact_id"] for row in rows} == set(result["result"]["artifact_ids"])
    deck = find(rows,"html")
    html_url = "/artifacts/" + deck["artifact_id"]
    download = await c.get(html_url)
    assert download.status_code == 200 and "attachment" in download.headers["content-disposition"]
    assert "PaperLensPresentation" in download.text and "cedar" in download.text
    preview = await c.get(html_url+"/preview")
    assert preview.content == download.content and preview.headers["cache-control"] == "no-store"
    assert "sandbox allow-scripts" in preview.headers["content-security-policy"]
    assert "allow-same-origin" not in preview.headers["content-security-policy"]
    assert (await c.get("/artifacts/"+find(rows,"outline")["artifact_id"]+"/preview")).status_code == 404
    report = (await c.get("/artifacts/"+find(rows,"report")["artifact_id"])).json()
    assert report["passed"], report
    if os.getenv("PAPERLENS_TEST_BROWSER"):
        assert len(report["pages"]) == 2 and len([r for r in rows if r["kind"]=="screenshot"]) == 2
    old = (await c.get("/artifacts/"+find(rows,"plan")["artifact_id"])).json()
    assert await send(c,chat,data)==path
    assert len(await file_list(c,chat))==len(rows)
    model.skip_preview = True
    model.calls.clear()
    v2 = await send(c, chat, {**data, "request_id":"revision", "question":"修改第 2 页"})
    await done(c, v2)
    recent = json.loads(model.calls[0]["messages"][0]["content"].splitlines()[-1])
    assert [r["tool"] for r in recent] == ["list_artifacts", "plan_presentation",
                                          "render_presentation", "preview_presentation"]
    assert recent[1]["revision"] == 1 and recent[1]["slide_count"] == 2
    assert all("artifact_id" not in r and "text" not in r for r in recent)
    updated = await file_list(c, chat)
    new = (await c.get("/artifacts/"+find(updated,"plan",2)["artifact_id"])).json()
    assert old["slides"][0]==new["slides"][0]
    assert new["slides"][1]["title"]=="研究方法与关键步骤"
    assert new["parent_artifact_id"]==find(rows,"plan")["artifact_id"]
    assert (await c.get(html_url)).content == download.content
    assert find(updated,"report",2)["run_status"] == "completed"
    trace = events(await c.get(path+"/events"))
    assert any(e["event"]=="artifact.created" for e in trace)
    finished = [e["data"] for e in trace if e["event"] == "tool.completed"]
    parent = next(e["call_id"] for e in finished if e["tool"] == "plan_presentation")
    assert any(e.get("parent_call_id") == parent and e["scope"] == "planner" for e in finished)
    assert all(e["duration_ms"] >= 0 for e in finished)
    assert "cedar" not in json.dumps(trace)
    assert len((await c.get(chat+"/messages")).json()["messages"])==4
    with app.state.chat.store.db.connection() as db:
        hidden = db.execute("SELECT * FROM messages WHERE visible=0 ORDER BY run_id,sequence_index").fetchall()
        assert any(r["parent_call_id"] for r in hidden)
        assert [r["role"] for r in hidden] == ["ai","tool"] * (len(hidden)//2)
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


async def test_outline_and_two_accounts(live):
    app, a, uid, pid, chat, data, model = live
    data["question"] = "做两页组会演示，只要大纲"
    model.outline=True
    result = await done(a, await send(a,chat,data))
    rows = await file_list(a,chat)
    assert {r["kind"] for r in rows} == {"plan","outline"}
    assert len((await a.get("/artifacts")).json()["artifacts"])==2
    async with browser(app) as b:
        await register(b,"readerB")
        assert (await b.get("/artifacts")).json()["artifacts"]==[]
        assert (await b.get(chat+"/artifacts")).status_code==404
        for row in rows:
            path="/artifacts/"+row["artifact_id"]
            assert (await b.get(path)).status_code==404
            assert (await b.get(path+"/preview")).status_code==404
    ident = rows[0]["artifact_id"]
    db = app.state.chat.store.db
    with pytest.raises(sqlite3.IntegrityError), db.connection(write=True) as conn:
        conn.execute("UPDATE artifacts SET user_id='wrong'")
    with db.connection(write=True) as conn:
        conn.execute("UPDATE artifacts SET status='trashed' WHERE artifact_id=?",(ident,))
    assert (await a.get("/artifacts/"+ident)).status_code==404
    assert ident not in (await a.get("/runs/"+result["run_id"])).json()["result"]["artifact_ids"]


async def test_same_owner_different_session_blocked(live, monkeypatch):
    app, c, uid, pid, chat, data, model = live
    data["question"] = "只要大纲"
    model.outline=True
    await done(c,await send(c,chat,data))
    plan = find(await file_list(c,chat),"plan")
    other = (await c.post("/sessions",json={"paper_id":pid})).json()
    captured=[]
    def fake(url,key,payload):
        if len(captured)==0:
            captured.append("list")
            return tool("list_artifacts")
        last=json.loads(payload["messages"][-1]["content"])
        captured.append(last)
        if len(captured)==2:
            return tool("read_artifact",artifact_id=plan["artifact_id"])
        if len(captured)==3:
            return tool("render_presentation",plan_artifact_id=plan["artifact_id"])
        return {"content":"无法读取该成果。"}
    monkeypatch.setattr(provider,"post_message",fake)
    second = "/sessions/"+other["session_id"]
    await done(c,await send(c,second,dict(data, question="检查我的文件是否可读")))
    assert not captured[1]["files"]
    assert all(not r["ok"] and "text" not in r for r in captured[2:])
    assert await file_list(c,second)==[]


async def test_reject_invalid_source(live):
    app, c, uid, pid, chat, data, model = live
    model.bad_evidence=True
    path = await send(c,chat,data)
    result=await done(c,path,"failed")
    assert result["error_code"]=="agent_output"
    trace = events(await c.get(path+"/events"))
    assert any(e["event"] == "tool.failed" and e["data"]["tool"] == "plan_presentation" for e in trace)
    assert len([p for p in model.calls if "response_format" in p])==2
    assert await file_list(c,chat)==[]


async def test_tool_schemas_and_provider_identity(live,monkeypatch):
    app,c,uid,pid,chat,data,model=live
    data["question"] = "计算并检索 cedar 的证据"
    assert len(definitions())==11 and len(definitions(True))==5
    for entry in definitions():
        spec=entry["function"]["parameters"]
        assert spec["additionalProperties"] is False
        assert not {"user_id","paper_id","base_url","api_key","session_id","path"}.intersection(spec["properties"])
    attempts=[]
    def fake(url,key,payload):
        assert key=="only-a-test-key"
        attempts.append(payload)
        if len(attempts)==1:
            return tool("search_paper",question="cedar",user_id=uid)
        if len(attempts)==2:
            return tool("execute_python",code="print(2*3)")
        if len(attempts)==3:
            return tool("search_paper",question="cedar")
        return {"content":"证据 [1]"}
    async def unavailable(code):
        raise sandbox.SandboxUnavailable
    monkeypatch.setattr(provider,"post_message",fake)
    monkeypatch.setattr(sandbox,"execute",unavailable)
    result=await done(c,await send(c,chat,data))
    assert result["result"]["citations"][0]["paper_id"]==pid
    assert json.loads(attempts[1]["messages"][3]["content"])["ok"] is False
    assert "Docker" in attempts[2]["messages"][5]["content"]


async def test_invalid_model_call_does_not_run(live, monkeypatch):
    app,c,uid,pid,chat,data,model=live
    monkeypatch.setattr(provider,"post_message",lambda *args:tool("unknown_tool",question="test"))
    result=await done(c,await send(c,chat,data),"failed")
    assert result["error_code"]=="invalid_response"
    assert await file_list(c,chat)==[]


async def test_tool_blocked_if_key_changed_during_model_request(live, monkeypatch):
    app, c, uid, pid, chat, data, model = live
    entered, resume = Event(), Event()
    executed = []

    def respond(*args):
        entered.set()
        resume.wait(8)
        return tool("execute_python", code="print(2 + 3)")

    async def compute(code):
        executed.append(code)
        return {"ok": True}, []

    monkeypatch.setattr(provider, "post_message", respond)
    monkeypatch.setattr(sandbox, "execute", compute)
    path = await send(c, chat, data)
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        config = (await c.get("/me/model-configs")).json()[0]
        assert (await c.patch("/me/model-configs/" + data["model_config_id"], json={
            "revision": 1, "updated_at": config["updated_at"], "api_key": "replacement-key"})).is_success
    finally:
        resume.set()
    assert (await done(c, path, "failed"))["error_code"] == "config_changed"
    assert executed == []


async def test_calculation_with_no_docker(live, monkeypatch):
    app, c, uid, pid, chat, data, model = live
    data["question"] = "计算 2+3"
    replies = iter([tool("execute_python", code="print(2 + 3)"), {"content": "计算完成。"}])
    monkeypatch.setattr(provider, "post_message", lambda *args: next(replies))
    attempts = []

    def missing(cmd, **kwargs):
        attempts.append(cmd[0])
        raise FileNotFoundError

    monkeypatch.setattr(sandbox.subprocess, "run", missing)
    result = await done(c, await send(c, chat, data), "failed")
    assert result["error_code"] == "sandbox_unavailable"
    assert attempts == ["docker"]
    assert await file_list(c, chat) == []


async def test_calculation_outputs_and_integrity(live, monkeypatch):
    app, c, uid, pid, chat, data, model = live
    data["question"] = "计算 2+3 并导出结果"
    script = "print(2 + 3)"
    raw = b"result\n5\n"
    replies = iter([tool("execute_python", code=script), {"content": "结果表已生成。"}])
    monkeypatch.setattr(provider, "post_message", lambda *args: next(replies))

    def container(cmd, **kwargs):
        assert cmd[:2] == ["docker", "run"] and kwargs["input"] == script.encode()
        assert {"--pull=never", "--network=none", "--read-only", "--cap-drop=ALL"}.issubset(cmd)
        assert not {"-v", "--mount", "--volume"}.intersection(cmd)
        payload = {"ok": True, "stdout": "5", "files": [[".csv", base64.b64encode(raw).decode()]]}
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload).encode())

    monkeypatch.setattr(sandbox.subprocess, "run", container)
    reply = await done(c, await send(c, chat, data))
    assert reply["plan"]["version"] == 2
    assert [s["id"] for s in reply["plan"]["stages"]] == ["compute", "research"]
    assert all(s["status"] == "passed" for s in reply["plan"]["stages"])
    ident = find(await file_list(c, chat), "csv")["artifact_id"]
    url = "/artifacts/" + ident
    assert (await c.get(url)).content == raw
    app.state.artifacts._path(uid, ident).write_bytes(raw.replace(b"5", b"7"))
    assert (await c.get(url)).status_code == 404


async def test_inspector_unavailable_keeps_html(live, monkeypatch):
    app, c, uid, pid, chat, data, model = live
    def unavailable(raw):
        return {"status": "unavailable", "passed": False, "issues": [], "pages": []}, []
    monkeypatch.setattr(presentation_service, "_inspect", unavailable)
    result = await done(c, await send(c, chat, data))
    assert "浏览器检查未完成" in result["result"]["answer"]
    assert result["plan"]["stages"][-1]["gap"] == "浏览器检查未完成"
    assert result["plan"]["stages"][-1]["status"] == "blocked"
    rows = await file_list(c, chat)
    assert (await c.get("/artifacts/" + find(rows, "html")["artifact_id"])).status_code == 200
    assert not any(r["kind"] == "screenshot" for r in rows)


async def test_reindexed_paper_keeps_download_but_starts_a_fresh_deck(live):
    app, c, uid, pid, chat, data, model = live
    data["question"] = "只要大纲"
    model.outline = True
    await done(c, await send(c, chat, data))
    first = find(await file_list(c, chat), "plan")
    paper = "/papers/" + pid
    assert (await c.post(paper + "/reindex")).status_code == 202
    await wait(c, paper)
    model.calls.clear()
    await done(c, await send(c, chat, {**data, "request_id": "after-reindex"}))
    assert "已结束轮次的工具记录" not in model.calls[0]["messages"][0]["content"]
    assert not json.loads(model.calls[1]["messages"][-1]["content"])["files"]
    assert (await c.get("/artifacts/" + first["artifact_id"])).status_code == 200
    plans = [r for r in await file_list(c, chat) if r["kind"] == "plan"]
    assert len({r["deck_id"] for r in plans}) == 2
    assert [r["revision"] for r in plans] == [1, 1]
