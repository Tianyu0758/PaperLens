"""验证账号隔离、重复请求、真实任务状态流转、SSE 断点恢复、模型版本和多轮历史边界。"""

import asyncio
import json
from threading import Event

import pytest

from app.chat import chat_service
from app.llm import provider
from app.chat.chat_schema import Question
from tests.test_papers import browser, pdf, register, running, upload

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("paper_db")]
ROOT = "/me/model-configs"
CONFIG = {"config_name": "日常", "model_name": "demo", "api_key": "only-a-test-key",
          "base_url": "https://api.example.com/v1"}
LOGIN = {"username": "readerA", "password": "sample-secret"}


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def calls(monkeypatch):
    sent = []

    def fake(url, key, payload):
        sent.append(payload)
        return {"content": "cedar 已测量两次 [1]"}

    monkeypatch.setattr(provider, "post_message", fake)
    return sent


async def setup(client, *, username="readerA"):
    owner = await register(client, username)
    _, paper = await upload(client, pdf())
    item = await client.post(ROOT, json=CONFIG)
    assert item.status_code == 201
    config = item.json()
    session = await client.post("/sessions", json={"paper_id": paper["paper_id"]})
    assert session.status_code == 201, session.text
    sid = session.json()["session_id"]
    data = {"request_id": "first", "question": "cedar growth", "mode": "qa", "context_epoch": 1,
            "model_config_id": config["config_id"], "model_config_revision": config["revision"]}
    return owner, paper["paper_id"], "/sessions/" + sid, data


@pytest.fixture
async def env(tmp_path):
    async with running(tmp_path) as (app, client):
        yield app, client, *(await setup(client))


async def send(client, path, data):
    response = await client.post(path + "/runs", json=data)
    assert response.status_code == 202, response.text
    return "/runs/" + response.json()["run_id"]


async def done(client, path, status="completed"):
    # 首次启动真实浏览器做页面检查时可能超过普通问答耗时。
    for _ in range(600):
        response = await client.get(path)
        assert response.status_code == 200
        item = response.json()
        if item["finished_at"]:
            assert item["status"] == status, item
            return item
        await asyncio.sleep(.025)
    pytest.fail("任务未结束")


def events(response):
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]


def attempt(data, request_id):
    return {k: v for k, v in dict(data, request_id=request_id).items() if k not in ("mode", "question")}


async def test_foreign_resources_and_input(env, calls):
    app, a, uid, paper, chat, data = env
    path = await send(a, chat, data)
    await done(a, path)
    async with browser(app) as b:
        assert (await b.get(path + "/events")).status_code == 401
        await register(b, "readerB")
        assert (await b.get("/sessions")).json()["sessions"] == []
        assert (await b.post("/sessions", json={"paper_id": paper})).status_code == 404
        for url in [chat, chat+"/runs", chat+"/messages", path, path+"/events?after=invalid"]:
            assert (await b.get(url)).status_code == 404
        assert (await b.patch(chat, json={"title": "改名"})).status_code == 404
        assert (await b.post(chat + "/runs", json=data)).status_code == 404
        assert (await b.post(path + "/retry", json=attempt(data, "retry"))).status_code == 404
        assert (await b.get("/sessions", headers={"X-PaperLens-Account": uid})).status_code == 401
        _, own = await upload(b, pdf())
        other = (await b.post("/sessions", json={"paper_id": own["paper_id"]})).json()
        assert (await b.post("/sessions/" + other["session_id"] + "/runs", json=data)).status_code == 404
    assert (await a.post(chat+"/runs", json={**data, "user_id": uid})).status_code == 422
    assert (await a.post(chat+"/runs", json={**data, "api_key": "forbidden"})).status_code == 422
    assert (await a.post("/sessions", json={"paper_id": paper, "user_id": uid})).status_code == 422
    assert len(calls) == 1


async def test_idempotence_and_single_active(env, monkeypatch):
    app, c, uid, paper, chat, data = env
    gate, entered = Event(), Event()
    count = []

    def pause(*args):
        count.append(1)
        entered.set()
        gate.wait(8)
        return {"content": "回答 [1]"}

    monkeypatch.setattr(provider, "post_message", pause)
    try:
        paths = await asyncio.gather(*(send(c, chat, data) for _ in range(4)))
        assert len(set(paths)) == 1
        assert await asyncio.to_thread(entered.wait, 3)
        assert (await c.post(chat + "/runs", json={**data, "request_id": "new"})).status_code == 409
        other = (await c.post("/sessions", json={"paper_id": paper})).json()
        second = await send(c, "/sessions/"+other["session_id"], data)
        assert second != paths[0]
    finally:
        gate.set()
    await done(c, paths[0])
    await done(c, second)
    for change in [{"mode": "agent"}, {"question": "other"}, {"model_config_revision": 2},
                   {"model_config_id": "foreign"}, {"context_epoch": 2}]:
        assert (await c.post(chat+"/runs", json={**data, **change})).status_code == 409
    assert await send(c, chat, data) == paths[0]
    assert len(count) == 2
    assert len((await c.get(chat+"/messages")).json()["messages"]) == 2
    assert len((await c.get(chat+"/runs")).json()["runs"]) == 1


async def test_sse_resume_and_no_raw_data(env, calls):
    app, c, owner, paper, chat, data = env
    path = await send(c, chat, data)
    stream = await c.get(path + "/events")
    rows = events(stream)
    result = await done(c, path)
    n = result["last_event_seq"]
    assert [row["seq"] for row in rows] == list(range(1, n+1))
    assert [row["event"] for row in rows[:2]] == ["run.queued", "run.started"]
    assert rows[-1]["event"] == "run.completed"
    assert "cedar" not in stream.text and CONFIG["api_key"] not in stream.text
    assert result["result"]["citations"][0]["paper_id"] == paper
    assert "cedar" in result["result"]["answer"]
    assert events(await c.get(path+"/events?after=3")) == rows[3:]
    assert events(await c.get(path+"/events?after=2", headers={"Last-Event-ID": "4"})) == rows[4:]
    assert (await c.get(path+f"/events?after={n}")).status_code == 204
    assert (await c.get(path+f"/events?after={n+1}")).status_code == 400
    assert (await c.get(path+"/events?after=-1")).status_code == 400
    assert len(calls) == 1
    with app.state.chat.store.db.connection() as db:
        for table in ["sessions", "runs", "messages", "run_events"]:
            assert CONFIG["api_key"] not in str([tuple(r) for r in db.execute(f"SELECT * FROM {table}")])


async def test_context_across_turns_and_pagination(env, calls):
    app, c, owner, paper, chat, data = env
    await c.patch(chat, json={"title": "我的标题"})
    await done(c, await send(c, chat, data))
    assert (await c.get(chat)).json()["title"] == "我的标题"
    await done(c, await send(c, chat, {**data, "question": "cedar again", "request_id": "second"}))
    sent = calls[-1]["messages"]
    assert sent[1]["content"] == data["question"] and sent[2]["role"] == "assistant"
    assert "cedar again" in sent[-1]["content"]
    latest = (await c.get(chat+"/messages?limit=1")).json()
    assert latest["next_before_turn"] == 2
    assert [m["role"] for m in latest["messages"]] == ["user", "assistant"]
    older = (await c.get(chat+"/messages?limit=1&before_turn=2")).json()
    assert older["next_before_turn"] is None and all(m["turn_index"] == 1 for m in older["messages"])
    other = (await c.post("/sessions", json={"paper_id": paper})).json()
    await done(c, await send(c, "/sessions/"+other["session_id"], data))
    assert len(calls[-1]["messages"]) == 2


async def test_failed_retry_and_no_late_completion(env, monkeypatch, calls):
    app, c, uid, _, chat, data = env
    with monkeypatch.context() as patch:
        def reject(*args):
            raise provider.ProviderError("insufficient_balance")
        patch.setattr(provider, "post_message", reject)
        path = await send(c, chat, data)
        failure = await done(c, path, "failed")
        assert failure["error_code"] == "insufficient_balance"
    assert await send(c, chat, data) == path
    assert not app.state.chat.store.finish(failure["run_id"], answer="过期的回答")
    retry = await c.post(path+"/retry", json=attempt(data, "try2"))
    assert retry.status_code == 202, retry.text
    target = "/runs/"+retry.json()["run_id"]
    result = await done(c, target)
    assert result["retry_of"] == failure["run_id"]
    assert (await c.post(path+"/retry", json=attempt(data, "try2"))).json()["run_id"] == result["run_id"]
    assert (await c.post(target+"/retry", json=attempt(data, "try3"))).status_code == 409
    await done(c, await send(c, chat, {**data, "request_id": "more", "question": "cedar later"}))
    assert len(calls[-1]["messages"]) == 4
    assert len((await c.get(chat+"/messages")).json()["messages"]) == 5


async def test_model_pin_and_key_confirmation(env, calls):
    app, c, _, _, chat, data = env
    await done(c, await send(c, chat, data))
    config = (await c.get(ROOT)).json()[0]
    url = ROOT + "/" + config["config_id"]
    change = await c.patch(url, json={"revision": 1, "updated_at": config["updated_at"], "api_key": "fresh-key"})
    assert change.status_code == 200
    assert (await c.get(chat)).json()["binding_status"] == "key_changed"
    different = {**data, "request_id": "r2", "model_config_revision": 2}
    assert (await c.post(chat+"/runs", json=different)).status_code == 409
    await done(c, await send(c, chat, {**different, "confirm_key_change": True}))
    assert len(calls[-1]["messages"]) == 4
    other = (await c.post(ROOT, json={**CONFIG, "config_name": "第二套"})).json()
    assert (await c.post(chat+"/runs", json={**data, "request_id": "r3", "model_config_id": other["config_id"]})).status_code == 409
    await c.patch(url, json={"revision": 2, "updated_at": change.json()["updated_at"], "model_name": "changed"})
    assert (await c.get(chat)).json()["binding_status"] == "unavailable"
    assert (await c.post(chat+"/runs", json={**different, "request_id": "r4", "model_config_revision": 3,
                                             "confirm_key_change": True})).status_code == 409
    assert len(calls) == 2


async def test_rolling_summary_failure_and_commit(env, monkeypatch, calls):
    app, c, uid, _, chat, data = env
    await done(c, await send(c, chat, data))
    monkeypatch.setattr(chat_service, "HISTORY_CHARS", 5)
    with monkeypatch.context() as patch:
        patch.setattr(provider, "post_message", lambda *args: {"content": "长"*3500})
        result = await done(c, await send(c, chat, {**data, "request_id":"fail"}), "failed")
        assert result["error_code"] == "summary_failed"
    with app.state.chat.store.db.connection() as db:
        assert tuple(db.execute("SELECT context_summary,summary_through_turn FROM sessions").fetchone()) == ("",0)
    await done(c, await send(c, chat, {**data, "request_id":"new"}))
    assert "较早问答" in calls[-1]["messages"][1]["content"]
    with app.state.chat.store.db.connection() as db:
        assert db.execute("SELECT summary_through_turn FROM sessions").fetchone()[0] == 1


async def test_restart_marks_only_unfinished_as_interrupted(tmp_path, calls):
    async with running(tmp_path) as (app, c):
        uid, pid, chat, data = await setup(c)
        good = await send(c, chat, data)
        await done(c, good)
        # 留下一次未执行的受理事务，模拟进程在调度前断电。
        pending = Question(**{**data,"request_id":"abandoned"})
        store = app.state.chat.store
        batch = await app.state.chat.paper(uid, pid)
        rid, _ = store.accept(uid, chat.split("/")[-1], pending, None, pending.question, pending.mode, pid, batch)
        # 正常关闭也会标记未完成任务。这里暂时关掉关闭钩子的补偿，让下次启动处理。
        store.interrupt_active = lambda: None
    async with running(tmp_path) as (_, c):
        assert (await c.post("/auth/login", json=LOGIN)).is_success
        assert (await done(c, good))["status"] == "completed"
        assert (await done(c, "/runs/"+rid, "interrupted"))["error_code"] == "interrupted"
        assert events(await c.get("/runs/"+rid+"/events"))[-1]["event"] == "run.interrupted"
        assert len(calls) == 1


async def test_live_stream_closes_on_logout_while_job_continues(env, monkeypatch):
    app, c, uid, pid, chat, data = env
    entered, release, polled = Event(), Event(), Event()
    store = app.state.chat.store
    original = store.events

    def slow(*args):
        entered.set()
        release.wait(8)
        return {"content": "完成 [1]"}

    def observed(*args):
        result = original(*args)
        if args[-1] > 0:
            polled.set()
        return result

    monkeypatch.setattr(provider, "post_message", slow)
    monkeypatch.setattr(store, "events", observed)
    path = await send(c, chat, data)
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        reader = asyncio.create_task(c.get(path + "/events"))
        assert await asyncio.to_thread(polled.wait, 3)
        assert (await c.post("/auth/logout")).status_code == 204
        assert (await c.get(path+"/events")).status_code == 401
    finally:
        release.set()
    partial = events(await asyncio.wait_for(reader, 5))
    assert partial and all(item["event"] != "run.completed" for item in partial)
    assert (await c.post("/auth/login", json=LOGIN)).status_code == 200
    assert (await done(c, path))["result"]["answer"] == "完成 [1]"
    rest = events(await c.get(path+"/events?after="+str(partial[-1]["seq"])))
    assert rest[-1]["event"] == "run.completed"


async def test_configuration_change_between_two_calls(env, monkeypatch):
    app, c, uid, pid, chat, data = env
    gate, entered = Event(), Event()
    requests = []

    def rewrite(*args):
        requests.append(1)
        entered.set()
        gate.wait(8)
        return {"content": "cedar"}

    monkeypatch.setattr(provider, "post_message", rewrite)
    path = await send(c, chat, {**data, "question": "这种树是什么"})
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        url = ROOT + "/" + data["model_config_id"]
        assert (await c.get(url+"/impact")).json() == {"sessions":1, "active_runs":1}
        async with browser(app) as b:
            await register(b, "otherUser")
            assert (await b.get(url+"/impact")).status_code == 404
        updated = (await c.get(ROOT)).json()[0]["updated_at"]
        assert (await c.patch(url, json={"revision":1, "updated_at":updated, "api_key":"updated-secret"})).is_success
    finally:
        gate.set()
    result = await done(c, path, "failed")
    assert result["error_code"] == "config_changed"
    assert len(requests) == 1
    assert (await c.get(url+"/impact")).json() == {"sessions":1, "active_runs":0}


async def test_empty_retrieval_and_service_unavailable(env, calls, monkeypatch):
    app, c, uid, pid, chat, data = env
    monkeypatch.setattr(provider, "post_message", lambda *args: {"content":"nevermatches"})
    path = await send(c, chat, {**data, "question":"unmatched"})
    result = await done(c, path)
    assert result["result"]["citations"] == []
    assert "没有检索到" in result["result"]["answer"]
    assert result["plan"]["version"] == 1
    assert result["plan"]["stages"][0]["gap"] == "两次检索均未找到可用证据"
    assert all(stage["status"] == "blocked" for stage in result["plan"]["stages"])
    assert (await c.post(chat+"/runs", json={**data,"request_id":"unknown","mode":"other"})).status_code == 422
    monkeypatch.setattr(app.state.rag.service.store, "status", lambda *args: 1/0)
    assert (await c.post("/sessions", json={"paper_id":pid})).status_code == 503
    assert (await c.post(chat+"/runs", json={**data,"request_id":"down"})).status_code == 503
    assert await send(c, chat, {**data, "question":"unmatched"}) == path
    assert len((await c.get(chat+"/runs")).json()["runs"]) == 1


async def test_disconnected_submit_still_runs_once(env, monkeypatch, calls):
    """请求在 SQLite 提交后断开，执行器仍应工作。稍后确认请求不能再调用一次模型。"""
    app, c, owner, _, chat, data = env
    service = app.state.chat
    original = service.store.accept
    committed, release = Event(), Event()

    def delayed(*args):
        receipt = original(*args)
        committed.set()
        release.wait(5)
        return receipt

    monkeypatch.setattr(service.store, "accept", delayed)
    client = asyncio.create_task(service.submit(owner, chat.split("/")[-1], Question(**data)))
    try:
        assert await asyncio.to_thread(committed.wait, 3)
        client.cancel()
        with pytest.raises(asyncio.CancelledError):
            await client
    finally:
        release.set()
    rid = (await c.get(chat + "/runs")).json()["runs"][0]["run_id"]
    result = await done(c, "/runs/" + rid)
    assert result["status"] == "completed"
    assert await send(c, chat, data) == "/runs/" + rid
    assert len(calls) == 1


async def await_switch(client, pid):
    for _ in range(200):
        status = (await client.get(f"/papers/{pid}/status")).json()
        if status["switch_mode"]:
            return status
        await asyncio.sleep(.025)
    pytest.fail("新版本未进入等待切换状态")


async def test_switch_waits_for_all_old_runs_then_orders_followups(env, monkeypatch):
    app, c, uid, pid, chat, data = env
    old = await app.state.chat.paper(uid, pid)
    second = "/sessions/" + (await c.post("/sessions", json={"paper_id": pid})).json()["session_id"]
    gates, starts, calls = [Event(), Event()], [Event(), Event()], []
    app.state.chat.slots = asyncio.Semaphore(1)

    def model(_, key, payload):
        i = len(calls)
        calls.append(payload)
        if i < 2:
            starts[i].set()
            assert gates[i].wait(15)
        return {"content": f"答复 {i} [1]"}

    monkeypatch.setattr(provider, "post_message", model)
    try:
        running_a = await send(c, chat, data)
        assert await asyncio.to_thread(starts[0].wait, 6)
        queued_a = await send(c, second, data)
        assert (await c.get(queued_a)).json()["status"] == "queued"
        assert (await c.post(f"/papers/{pid}/reindex")).status_code == 202
        state = await await_switch(c, pid)
        target = state["pending_ingestion_id"]
        assert state["active_ingestion_id"] == old != target
        first = {**data, "request_id": "new-1", "question": "cedar first"}
        later = {**data, "request_id": "new-2", "question": "cedar second"}
        b1 = await send(c, chat, first)
        assert await send(c, chat, first) == b1
        b2 = await send(c, chat, later)
        for url in (b1, b2):
            run = (await c.get(url)).json()
            assert run["status"] == "queued" and run["ingestion_id"] == target
            assert run["wait_for_batch"] and not run["started_at"]
        assert len(calls) == 1
        gates[0].set()
        assert await asyncio.to_thread(starts[1].wait, 6)
        assert (await done(c, running_a))["result"]["citations"][0]["ingestion_id"] == old
        assert await app.state.chat.paper(uid, pid) == old
        assert (await c.get(b1)).json()["wait_for_batch"]
        gates[1].set()
        assert (await done(c, queued_a))["result"]["citations"][0]["ingestion_id"] == old
        for url in (b1, b2):
            run = await done(c, url)
            assert run["result"]["citations"][0]["ingestion_id"] == target
            assert not run["wait_for_batch"]
            stream = events(await c.get(url + "/events"))
            assert stream[0]["data"]["stage"] == "等待论文版本切换"
            assert sum(e["event"] == "run.started" for e in stream) == 1
        assert await app.state.chat.paper(uid, pid) == target and len(calls) == 4
        assert "cedar first" in calls[2]["messages"][-1]["content"]
        assert "cedar second" in calls[3]["messages"][-1]["content"]
        assert "答复 2" in calls[3]["messages"][-2]["content"]
    finally:
        for gate in gates:
            gate.set()


@pytest.mark.parametrize("switched", [False, True])
async def test_restart_resumes_only_not_started_batch_waiters(tmp_path, calls, switched):
    async with running(tmp_path) as (app, client):
        uid, pid, chat, data = await setup(client)
        service = app.state.rag.service
        old = await app.state.chat.paper(uid, pid)
        # 暂停消费者，保留已经受理但尚未发给模型的请求。
        app.state.chat.store.waiters = lambda: []
        service.busy = lambda *_: True
        assert (await client.post(f"/papers/{pid}/reindex")).status_code == 202
        batch = (await await_switch(client, pid))["pending_ingestion_id"]
        path = await send(client, chat, data)
        if switched:
            from app.rag.store import Scope
            assert service.store.activate(Scope(uid, pid, batch), expected=old)
        assert not calls
    async with running(tmp_path) as (app, client):
        assert (await client.post("/auth/login", json=LOGIN)).is_success
        assert (await done(client, path))["ingestion_id"] == batch
        assert await send(client, chat, data) == path
        assert len(calls) == 1


async def test_cancel_waiter_is_scoped_and_keeps_other_papers_available(env, calls):
    app, client, owner, pid, chat, data = env
    async with browser(app) as other:
        await register(other, "other_user")
        service = app.state.rag.service
        original = service.busy
        service.busy = lambda user, paper, batch: paper == pid
        try:
            assert (await client.post(f"/papers/{pid}/reindex")).is_success
            await await_switch(client, pid)
            path = await send(client, chat, data)
            assert (await other.post(path + "/cancel-wait")).status_code == 404
            for _ in range(2):
                response = await client.post(path + "/cancel-wait")
                assert response.json()["error_code"] == "cancelled"
            assert (await done(client, path, "interrupted"))["started_at"] is None
            assert not calls
            _, row = await upload(client, pdf("cedar and oak"))
            sid = (await client.post("/sessions", json={"paper_id": row["paper_id"]})).json()["session_id"]
            result = await send(client, "/sessions/" + sid, data)
            assert (await done(client, result))["ingestion_id"] == row["active_ingestion_id"]
            assert (await client.post(result + "/cancel-wait")).status_code == 409
            assert len(calls) == 1
        finally:
            service.busy = original
            app.state.chat.queue_changed.set()


async def test_manual_downgrade_obeys_queue_and_cannot_be_reversed(tmp_path, monkeypatch, calls):
    from app.rag.settings import RagSettings
    from tests.test_papers import wait

    settings = RagSettings(embedding_url="http://127.0.0.1:8003")
    async with running(tmp_path, settings) as (app, c):
        service = app.state.rag.service
        monkeypatch.setattr(service.processor, "embed", lambda items: [[1., 0.] for _ in items])
        owner, pid, chat, data = await setup(c)
        path = "/papers/" + pid
        old = await app.state.chat.paper(owner, pid)
        entered, release = Event(), Event()

        def slow(*args):
            entered.set()
            assert release.wait(12)
            return {"content": "原版本的回答 [1]"}

        with monkeypatch.context() as patch:
            patch.setattr(provider, "post_message", slow)
            try:
                a = await send(c, chat, data)
                assert await asyncio.to_thread(entered.wait, 6)
                # 模拟配置更换后只剩下关键词版。
                patch.setattr(service.processor, "model", None)
                assert (await c.post(path + "/reindex")).is_success
                for _ in range(160):
                    status = (await c.get(path + "/status")).json()
                    if status["pending_ingestion_id"]:
                        break
                    await asyncio.sleep(.025)
                candidate = status["pending_ingestion_id"]
                assert candidate and status["switch_mode"] is None
                action = path + "/batches/" + candidate + "/"
                chosen = await c.post(action + "activate?expected=" + old)
                assert chosen.json()["switch_mode"] == "keyword"
                assert (await c.post(action + "keep?expected=" + old)).status_code == 409
                b = await send(c, chat, {**data, "request_id": "waiting"})
                assert (await c.get(b)).json()["wait_for_batch"]
                assert await app.state.chat.paper(owner, pid) == old
            finally:
                release.set()
        assert (await done(c, a))["ingestion_id"] == old
        assert (await done(c, b))["ingestion_id"] == candidate
        assert (await wait(c, path))["retrieval_mode"] == "bm25"
