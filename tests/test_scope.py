"""以合成 PDF、真实临时检索库和模拟聊天模型验证多论文任务，隔离开发数据。"""

import asyncio
import json
from threading import Event

import pytest

from app.llm import provider
from tests.agent_fixtures import tool
from tests.test_chat import setup, send, done, await_switch
from tests.test_papers import browser, pdf, register, running, upload

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("paper_db")]


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def pair(tmp_path, monkeypatch):
    calls = []

    def model(_, key, payload):
        calls.append(payload)
        return {"content": "mixedmarker [1]" if "secondmarker" in json.dumps(payload) else "single [1]"}

    monkeypatch.setattr(provider, "post_message", model)
    async with running(tmp_path) as (app, client):
        uid, a, chat, data = await setup(client)
        _, b = await upload(client, pdf("cedar growth secondmarker five times"))
        yield app, client, uid, a, b["paper_id"], chat, data, calls


def chosen(*ids):
    return {"scope_mode": "selected", "selected_paper_ids": list(ids)}


async def create(c, selection):
    response = await c.post("/sessions", json=selection)
    assert response.status_code == 201, response.text
    return "/sessions/" + response.json()["session_id"]


async def test_select_change_replay_history_and_aliases(pair):
    app, c, uid, a, b, chat, data, calls = pair
    assert (await c.get(chat)).json()["selected_paper_ids"] == [a]
    first = await send(c, chat, data)
    await done(c, first)
    new = {**chosen(b, a), "scope_revision": 1}
    response = await c.put(chat+"/scope", json=new)
    assert response.status_code == 200, response.text
    assert (await c.get(chat)).json()["scope_revision"] == 2
    assert (await c.put(chat+"/scope", json=new)).status_code == 409
    assert (await c.post(chat+"/runs", json=dict(data, request_id="stale"))).status_code == 409
    compare = dict(data, request_id="two", scope_revision=2, strategy="compare")
    second = await send(c, chat, compare)
    output = await done(c, second)
    assert output["ingestion_id"] is None and output["paper_id"] is None
    assert {ref["paper_id"] for ref in output["result"]["citations"]} == {a,b}
    assert {t["paper_id"] for t in output["source_state"]["used"]} == {a,b}
    assert "secondmarker" in json.dumps(calls[-1])
    assert (await c.put(chat+"/scope", json={**chosen(a), "scope_revision":2})).status_code == 200
    assert await send(c, chat, compare) == second
    for change in (dict(scope_revision=3), dict(strategy="locate"), dict(target_paper_ids=[a])):
        assert (await c.post(chat+"/runs", json={**compare, **change})).status_code == 409
    third = await send(c, chat, dict(data, request_id="three", scope_revision=3))
    await done(c, third)
    sent = json.dumps(calls[-1])
    assert "mixedmarker" not in sent and "secondmarker" not in sent and "single" in sent
    assert (await c.get(second)).json()["scope_snapshot"] == output["scope_snapshot"]
    assert (await c.get(first)).json()["paper_id"] == a
    assert len(calls) == 3


async def test_library_and_access_controls(pair):
    app, c, uid, a, b, chat, data, calls = pair
    async with browser(app) as other:
        await register(other, "readerTwo")
        _, outsider = await upload(other, pdf("cedar growth foreignmarker"))
        foreign = outsider["paper_id"]
        assert (await c.post("/sessions", json=chosen(a, foreign))).status_code == 404
        assert (await c.put(chat+"/scope", json={**chosen(foreign), "scope_revision":1})).status_code == 404
        assert (await other.put(chat+"/scope", json={**chosen(foreign), "scope_revision":1})).status_code == 404
    for bad in (chosen(), chosen(a,a), dict(chosen(a),paper_id=b), {"scope_mode":"library","selected_paper_ids":[a]}):
        assert (await c.post("/sessions", json=bad)).status_code == 422
    assert (await c.post(chat+"/runs", json=dict(data, target_paper_ids=[b]))).status_code == 422
    auto = await create(c, {"focus_paper_id":a})
    one = await done(c, await send(c, auto, data))
    assert one["paper_id"] == a
    local = dict(data, request_id="focus", question="这篇论文对比了哪些 cedar 样本？")
    assert (await done(c, await send(c, auto, local)))["paper_id"] == a
    ambiguous = await create(c, chosen(a,b))
    assert (await c.post(ambiguous+"/runs", json=local)).status_code == 409
    assert (await c.post(auto+"/runs", json=dict(data, target_paper_ids=[]))).status_code == 422
    both = dict(data, request_id="compare", question="对比这篇论文和其他论文的 cedar 样本。")
    compared = await done(c, await send(c, auto, both))
    assert {r["paper_id"] for r in compared["result"]["citations"]} == {a,b}
    discover = await done(c, await send(c, auto, dict(data,request_id="discover",strategy="discover")))
    assert {r["paper_id"] for r in discover["result"]["citations"]} == {a,b}
    assert "foreignmarker" not in json.dumps(calls)
    assert foreign not in json.dumps(discover)
    assert (await c.post(auto+"/runs", json=dict(data,request_id="x",target_paper_ids=[foreign]))).status_code == 404


async def test_explore_skips_switch_but_comparison_waits(pair, monkeypatch):
    app, c, uid, a, b, chat, data, calls = pair
    started, release = Event(), Event()

    def model(_, key, payload):
        if "blockthis" in json.dumps(payload):
            started.set()
            assert release.wait(15)
        return {"content":"result [1]"}

    monkeypatch.setattr(provider, "post_message", model)
    try:
        old = await send(c, chat, dict(data,question="cedar blockthis"))
        assert await asyncio.to_thread(started.wait, 5)
        assert (await c.post(f"/papers/{a}/reindex")).status_code == 202
        state = await await_switch(c, a)
        library = await create(c, {"scope_mode":"library"})
        find = await send(c, library, dict(data, strategy="discover"))
        result = await done(c, find)
        assert result["scope_snapshot"]["skipped"] == [{"paper_id":a,"reason":"switching"}]
        assert result["result"]["citations"][0]["paper_id"] == b
        compare = await create(c, chosen(a,b))
        queued = await send(c, compare, dict(data, strategy="compare"))
        saved = (await c.get(queued)).json()
        assert saved["wait_for_batch"] and saved["status"] == "queued"
        assert (await c.put(compare+"/scope", json={**chosen(b),"scope_revision":1})).status_code == 200
    finally:
        release.set()
    await done(c, old)
    answer = await done(c, queued)
    assert answer["scope_snapshot"] == saved["scope_snapshot"]
    versions = {r["paper_id"]:r["ingestion_id"] for r in answer["result"]["citations"]}
    assert versions[a] == state["pending_ingestion_id"] and b in versions
    assert (await c.get(find)).json()["scope_snapshot"] == result["scope_snapshot"]


async def test_research_tools_deck_and_mixed_file_access(pair, monkeypatch):
    app, c, uid, a, b, chat, data, calls = pair
    sid = await create(c, chosen(a,b))
    seen = []
    def model(_, key, payload):
        messages = payload["messages"]
        outputs = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
        if payload.get("response_format"):
            evidence = json.loads(messages[1]["content"].split("可引用证据\n")[-1])
            refs = list({e["paper_ref"]:e["evidence_id"] for e in evidence}.values())
            assert len(refs)==2
            return {"content":json.dumps({"title":"两篇比较", "slides":[{"slide_id":"methods",
                "template":"comparison","title":"方法","left":["A"],"right":["B"],"evidence_ids":refs}]})}
        if len(payload["tools"]) == 5:
            if not outputs:
                return tool("search_paper",question="cedar",paper_ref=seen[0])
            return {"content":"两篇比较"}
        if not outputs:
            return tool("list_papers")
        if len(outputs)==1:
            seen.extend(r["paper_ref"] for r in outputs[0]["papers"])
            assert len(seen)==2
            return tool("search_library",question="cedar",strategy="compare")
        if len(outputs)==2:
            assert {h["paper_ref"] for h in outputs[-1]["results"]}==set(seen)
            return tool("plan_presentation",objective="比较两篇论文")
        if len(outputs)==3:
            return tool("render_presentation",plan_artifact_id=outputs[-1]["plan_artifact_id"])
        return {"content":"完成 [1] [2]"}

    from app.presentation import presentation_service
    monkeypatch.setattr(presentation_service,"_inspect",lambda raw: ({"status":"passed","passed":True,"issues":[],"pages":[]}, []))
    monkeypatch.setattr(provider, "post_message", model)
    result=await done(c,await send(c,sid,dict(data,mode="agent",strategy="compare",question="对比两篇论文，生成组会 HTML")))
    files=(await c.get(sid+"/artifacts")).json()["artifacts"]
    plan=next(f for f in files if f["kind"]=="plan")
    content=(await c.get("/artifacts/"+plan["artifact_id"])).json()
    assert content["schema_version"]=="academic-html/v2" and set(content["sources"])=={a,b}
    assert {t["paper_id"] for t in result["source_state"]["used"]}=={a,b}
    html=next(f for f in files if f["kind"]=="html")
    page=(await c.get("/artifacts/"+html["artifact_id"])).text
    assert "secondmarker" in page and "twice" in page
    preview=(await c.get("/papers/"+b+"/deletion-preview")).json()
    ids={item["resource_id"] for item in preview["related"]}
    assert {sid.split("/")[-1],html["artifact_id"],plan["artifact_id"]} <= ids
    assert (await c.put(sid+"/scope",json=dict(chosen(a),scope_revision=1))).status_code==200
    def restricted(_, key, payload):
        assert "secondmarker" not in json.dumps(payload)
        outputs = [json.loads(m["content"]) for m in payload["messages"] if m["role"] == "tool"]
        if not outputs:
            return tool("list_artifacts")
        assert outputs[0]["files"]==[]
        if len(outputs)==1:
            return tool("read_artifact",artifact_id=plan["artifact_id"])
        assert not outputs[1]["ok"]
        return {"content":"当前范围不可修改旧稿。"}
    monkeypatch.setattr(provider, "post_message", restricted)
    await done(c,await send(c,sid,dict(data,request_id="narrow",mode="agent",scope_revision=2)))
    assert (await c.get("/artifacts/"+html["artifact_id"])).text==page
