"""验证工作记忆、页级修改约束、只读结果复用与重复调用干预。"""

import json
from types import SimpleNamespace

import pytest

from app.agents.tool_reads import Progress, ToolReads
from app.chat.working_memory import goals
from app.llm import provider
from app.presentation import presentation_service
from tests.agent_fixtures import tool
from tests.test_agent import anyio_backend, file_list, find, live, simulated_inspection
from tests.test_chat import done, events, send

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("paper_db")]


def test_repeat_batch_and_cache_bounds():
    progress = Progress()
    assert [progress.observe(batch) for batch in ["ab", "abc", "a", "b", "bd"]] == [0,0,1,2,0]
    assert progress.observe([None]) == 0
    cache = ToolReads(100, 1)
    cache.put("fail", {"warnings":["fallback"]})
    assert cache.get("fail") is None
    cache.put("a", {"results":[1]})
    cache.get("a")["results"].clear()
    assert cache.get("a")["results"] == [1]
    cache.put("b", {"results":[2]})
    assert cache.get("a") is None
    cache.put("c", {"text":"x"*100})
    assert cache.get("c") is None and cache.size <= 100
    row = SimpleNamespace(active_ingestion_id="batch", title="paper", embedding_model=None)
    key = lambda: cache.key("search_paper", {"question":"a"}, {"x":row}, SimpleNamespace(model="demo"))
    before = key()
    row.embedding_model = "demo"
    assert key() != before
    assert goals("不要改成 20 分钟") == {}
    assert goals("是否要改为20分钟？") == {}
    assert goals("面向本科生，改为20分钟") == {"时长分钟":20, "听众":"本科生"}


async def test_repeated_search_keeps_citations_and_stops(live, monkeypatch):
    app, c, uid, pid, chat, data, model = live
    attempts = []
    calls = []
    original = app.state.chat.rag.for_task

    async def counted(*args, **kw):
        if len(args) >= 3:
            calls.append(args[2])
        return await original(*args, **kw)

    def fake(url, key, payload):
        attempts.append(1)
        if len(attempts) > 1:
            previous = [json.loads(m["content"]) for m in payload["messages"] if m["role"] == "tool"]
            assert previous[-1]["results"][0]["number"] == 1
        return tool("search_paper", question="cedar", **({"top_k":5} if len(attempts)%2 else {}))

    monkeypatch.setattr(app.state.chat.rag, "for_task", counted)
    monkeypatch.setattr(provider, "post_message", fake)
    run = await send(c, chat, data)
    assert (await done(c, run, "failed"))["error_code"] == "agent_repeated"
    trace = events(await c.get(run+"/events"))
    assert [e["data"]["cache_hit"] for e in trace if e["event"]=="tool.completed"] == [False,True,True,True]
    assert calls == ["cedar"] and len(attempts) == 4


async def test_planner_can_reuse_main_evidence(live, monkeypatch):
    app, c, uid, pid, chat, data, model = live
    model.outline = True
    first = [True]

    def fake(url, key, payload):
        if first:
            first.pop()
            return tool("search_paper", question="cedar")
        return model(url, key, payload)

    monkeypatch.setattr(provider, "post_message", fake)
    run = await send(c, chat, dict(data, question="只要大纲"))
    result = await done(c, run)
    assert result["result"]["citations"]
    trace = events(await c.get(run+"/events"))
    hits = [e["data"] for e in trace if e["event"]=="tool.completed" and e["data"]["tool"]=="search_paper"]
    assert [(r["scope"],r["cache_hit"]) for r in hits] == [("main",False),("planner",True)]
    assert not any(e["event"]=="agent.repetition" for e in trace)


async def test_third_page_rejects_extra_edit_before_save(live, monkeypatch):
    app, c, uid, pid, chat, data, model = live
    monkeypatch.setattr(presentation_service, "_inspect", simulated_inspection)
    patches = []

    def four_pages(url, key, payload):
        response = model(url, key, payload)
        if not payload.get("response_format"):
            return response
        entry = json.loads(response["content"])
        if "slides" in entry:
            for ident in ("third", "fourth"):
                entry["slides"].append(dict(entry["slides"][1], slide_id=ident, title=ident))
        else:
            updates = [{"slide_id":"third", "title":"第三页实验对比"}]
            if not patches:
                updates.append({"slide_id":"fourth","title":"不应保留"})
            patches.append(updates)
            entry = {"updates":updates}
        return {"content":json.dumps(entry)}

    monkeypatch.setattr(provider, "post_message", four_pages)
    await done(c, await send(c, chat, dict(data, question="制作四页 HTML")))
    await done(c, await send(c, chat, dict(data, request_id="revise", question="只改第 3 页，突出实验对比")))
    rows = await file_list(c, chat)
    versions = []
    for number in (1,2):
        source = find(rows, "plan", number)
        versions.append((await c.get("/artifacts/"+source["artifact_id"])).json()["slides"])
        assert find(rows, "report", number)
    assert len(patches) == 2
    assert [i for i,(a,b) in enumerate(zip(*versions, strict=True), 1) if a != b] == [3]


async def test_single_page_and_memory(live, monkeypatch):
    app, c, uid, pid, chat, data, model = live
    monkeypatch.setattr(presentation_service, "_inspect", simulated_inspection)
    await done(c, await send(c, chat, data))
    original = find(await file_list(c, chat),"plan")
    old = (await c.get("/artifacts/"+original["artifact_id"])).json()
    await done(c, await send(c, chat, dict(data, request_id="v2", question="只改第二页，标题更具体")))
    second = find(await file_list(c, chat), "plan", 2)
    revised = (await c.get("/artifacts/"+second["artifact_id"])).json()
    assert revised["slides"][0] == old["slides"][0] and revised["slides"][1] != old["slides"][1]

    def wrong(url, key, payload):
        if payload.get("response_format"):
            return {"content":json.dumps({"updates":[{"slide_id":"cover","title":"误改封面"},
                                                      {"slide_id":"method","title":"修改方法"}]})}
        return model(url, key, payload)

    monkeypatch.setattr(provider, "post_message", wrong)
    rejected = await send(c, chat, dict(data, request_id="bad", question="只改第 2 页"))
    assert (await done(c, rejected, "failed"))["error_code"] == "agent_output"
    assert max(r["revision"] for r in await file_list(c, chat)) == 2

    def failed(url, key, payload):
        if payload.get("response_format"):
            raise provider.ProviderError("insufficient_balance")
        return model(url, key, payload)

    monkeypatch.setattr(provider, "post_message", failed)
    await done(c, await send(c, chat, dict(data, request_id="pending", question="把演示改为 20 分钟")), "failed")
    sent = []

    def reply(url, key, payload):
        sent.extend(m["content"] for m in payload["messages"] if "演示记录，仅供参考" in (m["content"] or ""))
        return {"content":"cedar [1]"}

    monkeypatch.setattr(provider, "post_message", reply)
    question = dict(data, mode="qa", request_id="duration", question="cedar 这版汇报时长是几分钟？")
    await done(c, await send(c, chat, question))
    record = json.loads(sent[-1].splitlines()[-1])
    assert record["用户要求"]["时长分钟"] == 20
    assert record["可用源稿"]["时长分钟"] == 15 and record["可用源稿"]["版本"] == 2
    await done(c, await send(c, chat, dict(data, request_id="clear", question="清空演示要求")))
    sent.clear()
    await done(c, await send(c, chat, dict(question, request_id="cleared")))
    assert json.loads(sent[-1].splitlines()[-1])["用户要求"] == {}
    with app.state.chat.store.db.connection(write=True) as db:
        db.execute("UPDATE artifacts SET status='trashed' WHERE artifact_id=?", (second["artifact_id"],))
    sent.clear()
    await done(c, await send(c, chat, dict(question, request_id="hidden")))
    assert not sent
