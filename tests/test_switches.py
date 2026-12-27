"""用两个独立模型替身记录每次外发的消息，核对跨模型信息边界、文件版本和并发切换。"""

import asyncio
import json
from copy import deepcopy
from datetime import timedelta
from threading import Event

import pytest

from app.chat import model_switches
from app.llm import provider
from tests.agent_fixtures import DemoModel, tool
from tests.test_chat import CONFIG, ROOT, attempt, done, send, setup
from tests.test_papers import browser, register, running, wait

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("paper_db")]


@pytest.fixture
def anyio_backend():
    return "asyncio"


class Models:
    def __init__(self):
        self.calls = []
        self.summary = "已确认的摘要甲"
        self.error = None
        self.wait_for = None
        self.started = Event()
        self.agent = DemoModel(outline=True)

    def __call__(self, url, key, payload):
        name = payload["model"]
        assert (name, key) in (("demo", CONFIG["api_key"]), ("demo-b", "test-key-b"))
        switching = "交接摘要" in payload["messages"][0]["content"]
        self.calls.append((name, switching, deepcopy(payload)))
        if self.wait_for is not None:
            self.started.set()
            self.wait_for.wait(6)
        if self.error:
            raise provider.ProviderError(self.error)
        if switching:
            assert "tools" not in payload and "response_format" not in payload
            return {"content": self.summary}
        if "tools" in payload or "response_format" in payload:
            return self.agent(url, key, payload)
        return {"content": ("原文回答甲" if name == "demo" else "新回答乙") + " [1]"}

    def summaries(self):
        return [name for name, is_summary, _ in self.calls if is_summary]


@pytest.fixture
async def env(tmp_path, monkeypatch):
    models = Models()
    monkeypatch.setattr(provider, "post_message", models)
    async with running(tmp_path) as (app, c):
        uid, pid, chat, data = await setup(c)
        result = await c.post(ROOT, json={**CONFIG, "config_name": "第二套", "model_name": "demo-b",
                              "api_key": "test-key-b", "base_url": "https://other.example.com/v1"})
        assert result.status_code == 201
        request = {"request_id": "swap", "context_epoch": 1, "source_revision": 1,
                   "target_config_id": result.json()["config_id"], "target_revision": 1}
        yield app, c, chat, data, request, models


async def begin(c, chat, request, status="ready"):
    path = chat + "/model-switches"
    resp = await c.post(path, json=request)
    assert resp.status_code == 202, resp.text
    url = path + "/" + resp.json()["switch_id"]
    for _ in range(160):
        current = (await c.get(url)).json()
        if current["status"] != "generating" or status == "generating":
            assert current["status"] == status, current
            return url, current
        await asyncio.sleep(.02)
    pytest.fail("切换超时")


async def confirm(c, url, *files, expected=200):
    grants = [{"artifact_id": f["artifact_id"], "revision": f["revision"]} for f in files]
    result = await c.post(url+"/confirm", json={"authorized_artifacts": grants})
    assert result.status_code == expected, result.text
    return result.json()


def next_data(data, request, rid):
    return {**data, "context_epoch": request["context_epoch"]+1, "request_id": rid,
            "model_config_id": request["target_config_id"], "question": "cedar 新提问"}


async def test_switch_multiple_sources_and_confirm(env):
    from tests.test_papers import pdf, upload
    app, c, chat, data, req, models = env
    p1 = (await c.get(chat)).json()["paper_id"]
    _, p2 = await upload(c, pdf("cedar secondpaper"))
    ids = [p1, p2["paper_id"]]
    updated = await c.put(chat + "/scope", json={"scope_mode":"selected", "selected_paper_ids":ids,
                                                 "scope_revision":1})
    assert updated.status_code == 200
    data["scope_revision"] = req["scope_revision"] = 2
    await done(c, await send(c, chat, dict(data, strategy="compare")))
    url, state = await begin(c, chat, req)
    await confirm(c, url)
    with app.state.chat.store.db.connection() as db:
        saved = db.execute("SELECT ingestion_id,sources_json FROM model_switches").fetchone()
        assert saved[0] is None and {t["paper_id"] for t in json.loads(saved[1])} == set(ids)
    await done(c, await send(c, chat, next_data(data,req,"b-after")))
    assert state["summary"] in json.dumps(models.calls[-1][2], ensure_ascii=False)


async def test_one_summary_then_round_trip(env):
    app, c, chat, data, req, models = env
    for i in range(10):
        await done(c, await send(c, chat, {**data, "request_id": str(i), "question": f"cedar 旧问题第{i}次"}))
    models.error = "insufficient_balance"
    bad = await send(c, chat, {**data, "request_id": "bad", "question": "cedar 失败问题"})
    await done(c, bad, "failed")
    models.error = None
    (url, state), (other, _) = await asyncio.gather(begin(c, chat, req), begin(c, chat, req))
    assert url == other and state["through_turn"] == 10 and state["last_turn"] == 11
    assert models.summaries() == ["demo"] and len(models.calls) == 12
    sent = models.calls[-1][2]["messages"][1]["content"]
    assert "失败问题" not in sent and sent.count("旧问题第") == 10 and sent.count("原文回答甲") == 10
    assert (await c.get(url)).json()["summary"] == models.summary
    assert (await c.post(url+"/confirm", json={"summary": "替换", "authorized_artifacts": []})).status_code == 422
    assert (await c.post(chat+"/runs", json={**data, "request_id":"pending"})).status_code == 409
    assert (await c.post(chat+"/model-switches", json={**req, "request_id":"again"})).status_code == 409
    await asyncio.gather(confirm(c, url), confirm(c, url))
    assert (await c.get(chat)).json()["context_epoch"] == 2
    assert len(models.calls) == 12
    assert (await c.post(chat+"/runs", json={**data, "request_id":"stale"})).status_code == 409
    new = next_data(data, req, "new")
    assert (await c.post(bad+"/retry", json=attempt(new, "bad-retry"))).status_code == 409
    models.error = "unauthorized"
    failed = await send(c, chat, new)
    await done(c, failed, "failed")
    models.error = None
    retry = await c.post(failed+"/retry", json=attempt(new, "retry-b"))
    await done(c, "/runs/"+retry.json()["run_id"])
    assert models.summaries() == ["demo"]
    for name, _, payload in models.calls[-2:]:
        sent = json.dumps(payload, ensure_ascii=False)
        assert name == "demo-b" and models.summary in sent and "原文回答甲" not in sent and "旧问题第" not in sent
    models.summary = "再次交接的摘要乙"
    back = {**req, "request_id": "back", "context_epoch": 2, "target_config_id": data["model_config_id"]}
    url, _ = await begin(c, chat, back)
    sent = json.dumps(models.calls[-1][2], ensure_ascii=False)
    assert "已确认的摘要甲" in sent and "新回答乙" in sent and "旧问题第" not in sent
    await confirm(c, url)
    await done(c, await send(c, chat, next_data(data, back, "back-to-a")))
    sent = json.dumps(models.calls[-1][2], ensure_ascii=False)
    assert models.summary in sent and "新回答乙" not in sent and "旧问题第" not in sent
    assert models.summaries() == ["demo", "demo-b"]
    assert len((await c.get(chat+"/messages")).json()["messages"]) == 26
    assert len((await c.get(chat+"/model-switches")).json()["history"]) == 2
    assert (await c.get(ROOT)).json()[0]["config_id"] == data["model_config_id"]


async def test_cross_account_switch_never_starts_summary(env):
    """不能替他人发起切换，也不能把自己的对话交给另一个账号的配置。"""
    app, owner, chat, data, request, models = env
    await done(owner, await send(owner, chat, data))
    route = chat + "/model-switches"
    before = (await owner.get(route)).json()
    async with browser(app) as peer:
        await register(peer, "readerB")
        response = await peer.post(ROOT, json={**CONFIG, "api_key": "other-test-key"})
        assert response.status_code == 201
        foreign = dict(request, target_config_id=response.json()["config_id"])
        assert (await peer.post(route, json=request)).status_code == 404
        # 对本人对话中的不可用模型，沿用配置已变化的通用提示。
        assert (await owner.post(route, json=foreign)).status_code == 409
    assert (await owner.get(route)).json() == before
    assert not models.summaries()
    # 两次拒绝都不能占用请求号，合法切换仍能提交且只生成一次摘要。
    await begin(owner, chat, request)
    assert models.summaries() == ["demo"]


async def test_scope_and_revocation(env, monkeypatch):
    app, c, chat, data, req, models = env
    for i in range(2):
        await done(c, await send(c, chat, {**data, "mode":"agent", "request_id":str(i),
                          "question":"修改第2页，只要大纲" if i else "只要大纲"}))
    files = (await c.get(chat+"/model-switches/options")).json()["artifacts"]
    v2, v1 = [r for r in files if r["kind"]=="plan"]
    assert v2["revision"] == 2 and v1["revision"] == 1
    url, _ = await begin(c, chat, req)
    summary_message = json.dumps(models.calls[-1][2], ensure_ascii=False)
    assert "list_artifacts" not in summary_message and v2["artifact_id"] not in summary_message
    async with browser(app) as second:
        await register(second, "aSecondUser")
        for p in (url, chat+"/model-switches", chat+"/model-switches/options"):
            assert (await second.get(p)).status_code == 404
        await confirm(second, url, v2, expected=404)
        assert (await second.post(url+"/cancel")).status_code == 404
    await confirm(c, url, {**v2, "revision":1}, expected=409)
    await confirm(c, url, v2, v2, expected=422)
    await confirm(c, url, v2)
    await confirm(c, url, v1, expected=409)
    new = next_data({**data,"mode":"agent"}, req, "b")
    recorded = []

    def agent(url, key, payload):
        msgs = payload["messages"]
        recorded.append(deepcopy(msgs))
        i = len(recorded)
        if i == 1:
            return tool("list_artifacts")
        if i in (2,3):
            return tool("read_artifact", artifact_id=(v1 if i == 2 else v2)["artifact_id"])
        if i == 4:
            return tool("render_presentation", plan_artifact_id=v1["artifact_id"])
        return {"content": "检查结束"}

    with monkeypatch.context() as patch:
        patch.setattr(provider, "post_message", agent)
        await done(c, await send(c, chat, new))
    assert v2["artifact_id"] in recorded[0][0]["content"] and v1["artifact_id"] not in str(recorded[0])
    assert [f["artifact_id"] for f in json.loads(recorded[1][-1]["content"])["files"]] == [v2["artifact_id"]]
    assert not json.loads(recorded[2][-1]["content"])["ok"]
    assert "研究方法与关键步骤" in recorded[3][-1]["content"] and v1["artifact_id"] not in recorded[3][-1]["content"]
    assert not json.loads(recorded[4][-1]["content"])["ok"]
    back = {**req, "context_epoch":2, "target_config_id":data["model_config_id"], "request_id":"back"}
    url, _ = await begin(c, chat, back)
    await confirm(c, url)
    recorded.clear()
    monkeypatch.setattr(provider, "post_message", agent)
    await done(c, await send(c, chat, next_data(new, back, "a")))
    assert json.loads(recorded[1][-1]["content"])["files"] == []
    assert not json.loads(recorded[3][-1]["content"])["ok"]
    assert (await c.get("/artifacts/"+v2["artifact_id"])).status_code == 200


@pytest.mark.parametrize("error,summary,status,code", [
    ("insufficient_balance", "ok", "failed", "insufficient_balance"),
    ("timeout", "ok", "unknown", "timeout"),
    (None, " ", "failed", "summary_failed"),
    (None, "文"*3001, "failed", "summary_failed"),
])
async def test_no_fallback(env, error, summary, status, code):
    app, c, chat, data, req, models = env
    await done(c, await send(c, chat, data))
    models.error, models.summary = error, summary
    url, state = await begin(c, chat, req, status)
    assert state["error_code"] == code and not state["summary"]
    assert (await begin(c, chat, req, status))[0] == url and models.summaries() == ["demo"]
    assert (await c.get(chat)).json()["context_epoch"] == 1
    await confirm(c, url, expected=409)


async def test_cancel_late_reply_and_busy_run(env):
    app, c, chat, data, req, models = env
    models.wait_for = Event()
    path = await send(c, chat, data)
    try:
        assert await asyncio.to_thread(models.started.wait, 3)
        assert (await c.post(chat+"/model-switches", json=req)).status_code == 409
    finally:
        models.wait_for.set()
    await done(c, path)
    models.wait_for, models.started = Event(), Event()
    url, _ = await begin(c, chat, req, "generating")
    try:
        assert await asyncio.to_thread(models.started.wait, 3)
        assert (await c.post(url+"/cancel")).json()["status"] == "cancelled"
    finally:
        models.wait_for.set()
    await asyncio.gather(*list(app.state.chat.tasks))
    assert not (await c.get(url)).json()["summary"]
    assert (await c.get(chat)).json()["context_epoch"] == 1
    await done(c, await send(c, chat, {**data,"request_id":"continued"}))
    assert models.summaries() == ["demo"]


async def test_budget_expiry_and_config_revision(env, monkeypatch):
    app, c, chat, data, req, models = env
    await done(c, await send(c, chat, data))
    with monkeypatch.context() as patch:
        patch.setattr(model_switches, "MAX_INPUT_BYTES", 8)
        _, state = await begin(c, chat, req, "failed")
        assert state["error_code"] == "too_long" and not models.summaries()
    url, _ = await begin(c, chat, {**req, "request_id":"expires"})
    store = app.state.chat.store
    later = store.clock() + timedelta(minutes=16)
    monkeypatch.setattr(store, "clock", lambda: later)
    assert (await c.get(url)).json()["status"] == "expired"
    await confirm(c, url, expected=409)
    url, _ = await begin(c, chat, {**req, "request_id":"stale"})
    target = next(r for r in (await c.get(ROOT)).json() if r["config_id"] == req["target_config_id"])
    assert (await c.patch(ROOT+"/"+target["config_id"], json={"revision":1,"updated_at":target["updated_at"],
                                                           "api_key":"new-key-b"})).is_success
    await confirm(c, url, expected=409)
    assert (await c.post(url+"/cancel")).json()["summary"] == ""
    assert (await c.get(chat)).json()["context_epoch"] == 1


async def test_reindex_after_preview(env):
    app, c, chat, data, req, models = env
    await done(c, await send(c, chat, data))
    url, _ = await begin(c, chat, req)
    paper = "/papers/" + (await c.get(chat)).json()["paper_id"]
    assert (await c.post(paper+"/reindex")).status_code == 202
    await wait(c, paper)
    await confirm(c, url, expected=409)
    assert (await c.get(chat)).json()["context_epoch"] == 1


async def test_restart_does_not_restart_paid_requests(env):
    app, c, chat, data, req, models = env
    await done(c, await send(c, chat, data))
    switches = app.state.switches.store
    paper = (await c.get(chat)).json()["paper_id"]
    batch = await app.state.chat.paper((await c.get("/auth/me")).json()["user_id"], paper)
    owner = (await c.get("/auth/me")).json()["user_id"]
    start = model_switches.StartSwitch(**req)
    # 模拟请求已落库，但来不及写入外部响应时进程被终止。
    ident, accepted = switches.reserve(owner, chat.rsplit("/",1)[1], start, paper, batch)
    assert accepted
    switches.recover()
    url, item = await begin(c, chat, req, "unknown")
    assert item["switch_id"] == ident and not models.summaries()
    url, item = await begin(c, chat, {**req, "request_id":"new-attempt"})
    switches.recover()
    assert (await c.get(url)).json()["summary"] == models.summary
    await confirm(c, url)
    assert models.summaries() == ["demo"]


async def test_only_uncovered_turns_and_summary_are_passed(env):
    app, c, chat, data, req, models = env
    await done(c, await send(c, chat, {**data, "question":"cedar 已压缩内容"}))
    await done(c, await send(c, chat, {**data, "question":"cedar 保留部分", "request_id":"r2"}))
    with app.state.chat.store.db.connection(write=True) as db:
        db.execute("UPDATE sessions SET context_summary='早期进展',summary_through_turn=1")
    url, _ = await begin(c, chat, req)
    sent = models.calls[-1][2]["messages"][1]["content"]
    assert "早期进展" in sent and "保留部分" in sent and "已压缩内容" not in sent
    assert json.loads(sent)["成功问答"][0][0] == 2
    await confirm(c, url)
    with app.state.chat.store.db.connection() as db:
        row = db.execute("SELECT context_summary,summary_through_turn FROM sessions").fetchone()
        assert tuple(row) == (models.summary, 2)
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


async def test_old_version_can_be_revised_only_with_explicit_grant(env):
    app, c, chat, data, req, models = env
    data.update(mode="agent", question="只要大纲")
    await done(c, await send(c, chat, data))
    files = (await c.get(chat+"/model-switches/options")).json()["artifacts"]
    plan = next(f for f in files if f["kind"] == "plan")
    url, _ = await begin(c, chat, req)
    await confirm(c, url, plan)
    await done(c, await send(c, chat, dict(next_data(data, req, "revise"), question="修改第2页，只要大纲")))
    rows = (await c.get(chat+"/artifacts")).json()["artifacts"]
    v2 = next(f for f in rows if f["kind"] == "plan" and f["revision"] == 2)
    assert v2["deck_id"] == plan["deck_id"]
    draft = (await c.get("/artifacts/"+v2["artifact_id"])).json()
    assert draft["parent_artifact_id"] == plan["artifact_id"]
    assert draft["slides"][1]["title"] == "研究方法与关键步骤"


async def test_disappearing_file_and_other_session_never_authorized(env):
    app, c, chat, data, req, models = env
    paper = (await c.get(chat)).json()["paper_id"]
    other = "/sessions/" + (await c.post("/sessions", json={"paper_id":paper})).json()["session_id"]
    for path in (chat, other):
        await done(c, await send(c, path, {**data, "mode":"agent", "question":"只要大纲"}))
    owner_file = (await c.get(chat+"/artifacts")).json()["artifacts"][0]
    other_file = (await c.get(other+"/artifacts")).json()["artifacts"][0]
    url, _ = await begin(c, chat, req)
    await confirm(c, url, other_file, expected=409)
    with app.state.chat.store.db.connection(write=True) as db:
        db.execute("UPDATE artifacts SET status='trashed' WHERE artifact_id=?", (owner_file["artifact_id"],))
    await confirm(c, url, owner_file, expected=409)
    assert (await c.get(url)).json()["status"] == "ready"
    await confirm(c, url)
    assert models.summaries() == ["demo"]
