"""在临时账号库中检验配置隔离、密文绑定、并发修改及测试结果。所有外部调用都使用替身。"""

import asyncio
import json
from contextlib import asynccontextmanager
from threading import Event

import httpx
import pytest

from app.llm import provider
from app.accounts.auth import AuthError
from app.main import DEFAULT_ORIGIN
from tests.app_fixture import initialized_app

ROOT = "/me/model-configs"
WRITE = {"Origin": DEFAULT_ORIGIN, "X-PaperLens-Request": "1"}
SECRET = "test-only-never-return-this"
INPUT = {"config_name": "日常研读", "model_name": "demo-1", "api_key": SECRET,
         "base_url": "https://API.EXAMPLE.COM:443/v1/"}
LOGIN = {"username": "reader", "password": "testing-12"}
pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@asynccontextmanager
async def client(app):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=DEFAULT_ORIGIN,
                                 headers=WRITE) as c:
        yield c


@pytest.fixture
async def env(tmp_path, monkeypatch):
    def forbidden(*args):
        raise AssertionError("不允许真实模型或 DNS 请求")

    monkeypatch.setattr(provider, "_request", forbidden)
    app = initialized_app(tmp_path / "test.sqlite3", key_path=tmp_path / "key" / "v1.key")
    async with app.router.lifespan_context(app), client(app) as c:
        assert (await c.post("/auth/register", json=LOGIN)).status_code == 201
        yield app, c


def version(row):
    return {k: row[k] for k in ("revision", "updated_at")}


def url(row):
    return ROOT + "/" + row["config_id"]


async def add(c, **kwargs):
    response = await c.post(ROOT, json={**INPUT, **kwargs})
    assert response.status_code == 201, response.text
    assert SECRET not in response.text
    return response.json()


def fake_api(host, port, path, key, body):
    assert (host, port, path, key) == ("api.example.com", 443, "/v1/chat/completions", SECRET)
    assert SECRET not in json.dumps(body)
    if "tools" in body:
        msg = {"tool_calls": [{"type": "function", "function": {
            "name": "paperlens_ping", "arguments": json.dumps({"value": "ok"})}}]}
    elif "response_format" in body:
        msg = {"content": json.dumps({"value": "ok"})}
    else:
        msg = {"content": "OK"}
    return 200, json.dumps({"choices": [{"message": msg}]}).encode()


async def test_offline_save_and_restart(tmp_path, monkeypatch):
    def forbidden(*args):
        raise AssertionError("不允许真实模型或 DNS 请求")

    monkeypatch.setattr(provider, "_request", forbidden)
    app = initialized_app(tmp_path / "test.sqlite3", key_path=tmp_path / "key" / "v1.key")
    store = app.state.configs
    async with app.router.lifespan_context(app), client(app) as c:
        assert (await c.post("/auth/register", json=LOGIN)).status_code == 201
        one, two = await check_saved_configs(c, store)
    # 模拟真正的重启。旧服务释放排他锁后，新服务才能打开相同的库。
    new_app = initialized_app(store.database.path, key_path=store.keys.path)
    async with new_app.router.lifespan_context(new_app), client(new_app) as device:
        await device.post("/auth/login", json=LOGIN)
        assert (await device.get(ROOT)).json() == [one, two]
        monkeypatch.setattr(provider, "_request", fake_api)
        r = await device.post(url(one) + "/test", json=version(one))
        assert r.status_code == 200 and SECRET not in r.text
        assert all(item["status"] == "passed" for item in r.json()["last_test_result"].values())


async def check_saved_configs(c, store):
    assert not store.keys.path.exists()
    one = await add(c)
    two = await add(c, config_name="组会汇报")
    assert one["base_url"] == "https://api.example.com/v1"
    assert one["is_default"] and not two["is_default"]
    assert one["key_configured"] and one["last_test_result"] is None
    assert "api_key" not in one and "api_key_ciphertext" not in one
    assert (await c.post(ROOT, json=INPUT)).status_code == 409
    with store.database.connection() as db:
        rows = [dict(r) for r in db.execute("SELECT * FROM user_model_configs")]
        assert rows[0]["api_key_ciphertext"] != rows[1]["api_key_ciphertext"]
        assert all(SECRET.encode() not in row["api_key_ciphertext"] for row in rows)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    for field in ["config_id", "user_id", "base_url"]:
        with pytest.raises(AuthError, match="密钥"):
            store.keys.unseal({**rows[0], field: rows[0][field] + "a"})
    return one, two


async def test_private_routes_and_isolation(env):
    app, c = env
    original = await add(c)
    second = await add(c, config_name="B")
    v = version(original)
    async with client(app) as stranger:
        assert (await stranger.get(ROOT)).status_code == 401
        assert (await stranger.post(ROOT, json=INPUT)).status_code == 401
        await stranger.post("/auth/register", json={**LOGIN, "username": "other"})
        assert (await stranger.get(ROOT)).json() == []
        their = await add(stranger)
        assert their["is_default"]
        for method, suffix, data in [
            ("PATCH", "", {**v, "config_name": "another"}),
            ("POST", "/default", v), ("POST", "/test", v), ("DELETE", "", v)
        ]:
            assert (await stranger.request(method, url(original) + suffix, json=data)).status_code == 404
        draft = {**v, "source_config_id": original["config_id"], "model_name": "test",
                 "base_url": INPUT["base_url"]}
        assert (await stranger.post(ROOT + "/test", json=draft)).status_code == 404
        response = await c.request("DELETE", url(original), json={**v, "replacement_config_id": their["config_id"]})
        assert response.status_code == 404
        assert (await c.get(ROOT)).json() == [original, second]
    assert (await c.post(ROOT, json=INPUT, headers={"Origin": "https://other.example"})).status_code == 403
    assert (await c.get(ROOT, headers={"X-PaperLens-Account": "stale"})).status_code == 401


async def test_input_and_secret_not_reflected(env):
    _, c = env
    for bad in [{"user_id": "other"}, {"is_default": True}, {"revision": 50}, {"api_key": ""},
                {"api_key": SECRET + "\n"}, {"api_key": None}, {"config_name": " "}, {"model_name": "x"*257}]:
        response = await c.post(ROOT, json={**INPUT, **bad})
        assert response.status_code == 422 and SECRET not in response.text
    assert (await c.get(ROOT)).json() == []


async def test_new_draft_is_ephemeral_and_rate_limited(env, monkeypatch):
    app, c = env
    monkeypatch.setattr(provider, "_request", fake_api)
    draft = {k: INPUT[k] for k in ("base_url", "model_name", "api_key")}
    for _ in range(6):
        r = await c.post(ROOT + "/test", json=draft)
        assert r.status_code == 200 and SECRET not in r.text
        assert all(result["status"] == "passed" for result in r.json().values())
    assert (await c.post(ROOT + "/test", json=draft)).status_code == 429
    assert (await c.get(ROOT)).json() == []
    assert not app.state.configs.keys.path.exists()


async def test_different_keys_stay_in_their_own_accounts(env, monkeypatch):
    app, c = env
    first = await add(c)
    observed = []

    def observe(host, port, path, key, body):
        observed.append((body["model"], key))
        return fake_api(host, port, path, SECRET, body)

    monkeypatch.setattr(provider, "_request", observe)
    async with client(app) as second:
        await second.post("/auth/register", json={**LOGIN, "username": "other"})
        their = await add(second, api_key="other-test-only", model_name="demo-2")
        responses = await asyncio.gather(c.post(url(first)+"/test", json=version(first)),
                                         second.post(url(their)+"/test", json=version(their)))
    assert all(r.status_code == 200 for r in responses)
    assert observed.count(("demo-1", SECRET)) == observed.count(("demo-2", "other-test-only")) == 3
    assert len(observed) == 6


async def test_changing_defaults_and_deletion(env):
    _, c = env
    one = await add(c)
    two = await add(c, config_name="汇报")
    assert (await c.request("DELETE", url(one), json=version(one))).status_code == 409
    assert (await c.post(url(two) + "/default", json=version(two))).status_code == 200
    assert (await c.request("DELETE", url(one), json=version(one))).status_code == 409
    now, other = (await c.get(ROOT)).json()
    assert now["config_id"] == two["config_id"] and not other["is_default"]
    data = {**version(now), "replacement_config_id": other["config_id"]}
    assert (await c.request("DELETE", url(now), json=data)).status_code == 204
    remaining, = (await c.get(ROOT)).json()
    assert remaining["is_default"] and remaining["revision"] == 1
    assert (await c.request("DELETE", url(remaining), json=version(remaining))).status_code == 204
    assert (await c.get(ROOT)).json() == []


async def test_concurrent_creates_and_default_switch(env):
    _, c = env
    rows = await asyncio.gather(*(add(c, config_name=str(i)) for i in range(3)))
    assert sum(r["is_default"] for r in rows) == 1
    results = await asyncio.gather(*(c.post(url(r)+"/default", json=version(r)) for r in rows if not r["is_default"]))
    assert all(r.status_code == 200 for r in results)
    assert sum(r["is_default"] for r in (await c.get(ROOT)).json()) == 1


async def test_drafts_and_version_changes(env, monkeypatch):
    _, c = env
    row = await add(c)
    draft = {**version(row), "source_config_id": row["config_id"], "base_url": INPUT["base_url"],
             "model_name": "other-model"}
    monkeypatch.setattr(provider, "_request", fake_api)
    assert (await c.post(ROOT+"/test", json=draft)).json()["json"]["status"] == "passed"
    assert (await c.get(ROOT)).json() == [row]
    r = await c.post(url(row)+"/test", json=version(row))
    assert r.json()["last_test_at"] and r.json()["updated_at"] == row["updated_at"]
    renamed = (await c.patch(url(row), json={**version(row), "config_name": "改名"})).json()
    assert renamed["last_test_result"] == r.json()["last_test_result"] and renamed["revision"] == 1
    assert (await c.patch(url(row), json={**version(row), "model_name": "stale"})).status_code == 409
    new_url = "https://api.example.com/v2"
    changed = {**version(renamed), "base_url": new_url}
    assert (await c.post(ROOT+"/test", json={**draft, **changed})).status_code == 422
    for extra in [{}, {"api_key": ""}, {"api_key": None}]:
        assert (await c.patch(url(row), json={**changed, **extra})).status_code == 422
    updated = (await c.patch(url(row), json={**changed, "api_key": "different-key"})).json()
    assert updated["revision"] == 2 and updated["last_test_at"] is None and updated["last_test_result"] is None
    for revision, patch in [(3, {"model_name": "new-model"}), (4, {"api_key": "replaced"})]:
        updated = (await c.patch(url(row), json={**version(updated), **patch})).json()
        assert updated["revision"] == revision


async def test_bad_master_key_cannot_overwrite(env):
    app, c = env
    row = await add(c)
    store = app.state.configs
    path = store.keys.path
    original_path = path.with_suffix(".temporary")
    path.rename(original_path)
    try:
        assert (await c.post(url(row)+"/test", json=version(row))).status_code == 503
        assert (await c.post(ROOT, json={**INPUT, "config_name": "other"})).status_code == 503
        assert not path.exists()
        r = await c.patch(url(row), json={**version(row), "api_key": "do-not-save"})
        assert r.status_code == 503 and (await c.get(ROOT)).json() == [row]
    finally:
        original_path.rename(path)


async def test_partial_and_error_responses_are_sanitized(env, monkeypatch, caplog):
    _, c = env
    row = await add(c)
    calls = []

    def partial(*args):
        calls.append(args[-1])
        if "response_format" in args[-1]:
            return 200, json.dumps({"choices": [{"message": {"content": SECRET}}]}).encode()
        return fake_api(*args)

    monkeypatch.setattr(provider, "_request", partial)
    r = await c.post(url(row)+"/test", json=version(row))
    report = r.json()["last_test_result"]
    assert [report[k]["status"] for k in ("chat", "tools", "json")] == ["passed", "passed", "failed"]
    assert len(calls) == 3 and SECRET not in r.text
    for code, reason in [(401, "unauthorized"), (402, "insufficient_balance"), (429, "rate_limited"),
                         (302, "redirect")]:
        calls.clear()

        def rejected(*args):
            calls.append(1)
            return code, SECRET.encode()

        monkeypatch.setattr(provider, "_request", rejected)
        r = await c.post(url(row)+"/test", json=version(row))
        report = r.json()["last_test_result"]
        assert report["chat"] == {"status": "unknown", "reason": reason}
        assert report["tools"]["status"] == report["json"]["status"] == "not_tested"
        assert len(calls) == 1 and SECRET not in r.text and SECRET not in caplog.text
        assert (await c.get("/auth/me")).status_code == 200


@pytest.mark.parametrize("action", ["change", "replace", "delete", "logout"])
async def test_conflict_during_network_io(env, monkeypatch, action):
    _, c = env
    row = await add(c)
    entered, release = Event(), Event()
    calls = []

    def delayed(*args):
        calls.append(1)
        entered.set()
        assert release.wait(6)
        return fake_api(*args)

    monkeypatch.setattr(provider, "_request", delayed)
    pending = asyncio.create_task(c.post(url(row)+"/test", json=version(row)))
    assert await asyncio.to_thread(entered.wait, 4)
    try:
        if action == "delete":
            assert (await c.request("DELETE", url(row), json=version(row))).status_code == 204
        elif action == "logout":
            await c.post("/auth/logout")
        else:
            patch = {"api_key": "replaced-during-test"} if action == "replace" else {"model_name": "new"}
            change = {**version(row), **patch}
            assert (await c.patch(url(row), json=change)).status_code == 200
    finally:
        release.set()
    assert (await pending).status_code == {"delete": 404, "logout": 401}.get(action, 409)
    assert len(calls) == 1
    if action == "logout":
        await c.post("/auth/login", json=LOGIN)
    rows = (await c.get(ROOT)).json()
    if action == "delete":
        assert rows == []
    else:
        assert rows[0]["last_test_result"] is None
