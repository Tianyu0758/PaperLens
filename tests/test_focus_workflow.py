"""在临时论文库中用合成文章验证执行路径，只有外部聊天模型和浏览器检查用替身。"""

import pytest

from app.llm import provider
from app.presentation import presentation_service
from tests.test_agent import anyio_backend, live, file_list, simulated_inspection
from tests.test_chat import done, send

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("paper_db")]


async def test_automatic_entry_consult_then_create_and_confirm(live, monkeypatch):
    """同一会话连续发送，不传工作模式。咨询不能写文件，明确委托后才能制作。"""
    _, c, _, _, chat, data, model = live
    data.pop("mode")
    model.outline = True
    with monkeypatch.context() as patch:
        patch.setattr(provider, "post_message", lambda *a: {"content": "我可以根据论文准备汇报。"})
        await done(c, await send(c, chat, {**data,"question":"你能做 HTML 汇报吗？"}))
    assert not await file_list(c, chat)
    body = {**data,"request_id":"create","question":"能帮我把这篇论文做成一份组会汇报吗？"}
    path = await send(c, chat, body)
    assert (await done(c, path))["mode"] == "agent"
    assert {r["kind"] for r in await file_list(c, chat)} == {"outline","plan"}
    monkeypatch.setattr(presentation_service, "_inspect", simulated_inspection)
    result = await done(c, await send(c, chat, {**data,"request_id":"confirm","question":"继续"}))
    assert result["result"]["kind"] == "html"
    assert await send(c, chat, body) == path
    assert sum(r["kind"]=="plan" for r in await file_list(c, chat)) == 1


@pytest.mark.parametrize("aside_first", [True, False])
async def test_reopen_after_failed_outline_and_side_question(live, monkeypatch, aside_first):
    _, c, _, _, chat, data, model = live
    model.outline = True
    def respond(url, key, payload):
        if not payload.get("tools") and not payload.get("response_format"):
            return {"content":"Encoder 的回答 [1]"}
        return model(url, key, payload)
    monkeypatch.setattr(provider, "post_message", respond)
    async def aside():
        await done(c, await send(c, chat, {**data,"mode":"qa","request_id":"aside","question":"cedar Encoder 是什么"}))
    if aside_first:
        await aside()
    def fail(*args):
        raise provider.ProviderError("agent_limit")
    with monkeypatch.context() as block:
        block.setattr(provider, "post_message", fail)
        interrupted = await done(c, await send(c, chat, {**data,"question":"请做一份组会汇报"}), "failed")
        assert interrupted["error_code"] == "agent_limit"
    if not aside_first:
        await aside()
    assert not await file_list(c, chat)
    result = await done(c, await send(c, chat, {**data, "request_id":"resume","question":"继续"}))
    assert {r["kind"] for r in await file_list(c, chat)} == {"outline","plan"}
    assert result["continued_from_run_id"] == interrupted["run_id"]
    assert result["question"] == "继续"
    assert (await c.get(chat)).json()["focus_task"]["status"] == "waiting_input"
    monkeypatch.setattr(presentation_service, "_inspect", simulated_inspection)
    rendered = await done(c, await send(c, chat, {**data, "request_id":"render","question":"继续"}))
    assert rendered["conversation_task_id"] == result["conversation_task_id"]
    assert rendered["result"]["kind"] == "html"
    assert (await c.get(chat)).json()["focus_task"]["status"] == "completed"
    assert sum(f["kind"]=="plan" for f in await file_list(c, chat)) == 1
    assert (await c.post(chat + "/runs", json={**data,"request_id":"stop","question":"继续"})).status_code == 409


async def test_stale_tab_never_continues_another_report(live, monkeypatch):
    _, c, _, _, chat, data, _ = live
    def fail(*args):
        raise provider.ProviderError("agent_limit")
    monkeypatch.setattr(provider, "post_message", fail)
    old = await done(c, await send(c, chat, {**data, "question":"请做一份组会汇报"}), "failed")
    new = await done(c, await send(c, chat, {**data, "request_id":"new","question":"帮我做一份新的组会汇报"}), "failed")
    stale = await c.post(chat + "/runs", json={**data, "request_id":"stale", "question":"继续",
                                               "focus_run_id":old["run_id"]})
    assert stale.status_code == 409 and "刷新" in stale.json()["detail"]
    page = (await c.get(chat + "/messages")).json()
    assert page["focus_task"]["last_run_id"] == new["run_id"]
    assert len(page["messages"]) == 2


@pytest.mark.parametrize("change", ["file", "aside"])
async def test_only_bound_focus_can_cross_aside(live, monkeypatch, change):
    app, c, _, _, chat, data, model = live
    model.outline = True
    await done(c, await send(c, chat, {**data, "question":"请做一份组会汇报"}))
    assert (await c.get(chat + "/messages")).json()["focus_task"]["can_continue"]
    if change == "file":
        with app.state.chat.store.db.connection(write=True) as db:
            db.execute("UPDATE artifacts SET status='trashed' WHERE kind='plan'")
    else:
        monkeypatch.setattr(provider, "post_message", lambda *a: {"content":"Encoder 的回答 [1]"})
        await done(c, await send(c, chat, {**data,"mode":"qa","request_id":"aside","question":"cedar Encoder 是什么"}))
    focus = (await c.get(chat + "/messages")).json()["focus_task"]
    assert focus["can_continue"] == (change=="aside")
    stale = await c.post(chat + "/runs", json={**data, "request_id":"stale","question":"继续"})
    assert stale.status_code == 409
    assert not any(item["kind"] == "html" for item in await file_list(c, chat))
    if change=="aside":
        monkeypatch.setattr(presentation_service, "_inspect", simulated_inspection)
        body = dict(data,request_id="bound",question="继续",focus_run_id=focus["last_run_id"])
        result = await done(c, await send(c,chat,body))
        assert result["continued_from_run_id"] == focus["last_run_id"]
        assert result["result"]["kind"]=="html"
