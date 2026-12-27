"""5B 接口联调。只在临时测试库中交叉使用两个登录账号的真实资源 ID，并回查所有者的数据。"""

import pytest

from tests.test_chat import events
from tests.test_papers import browser, pdf, register, upload
from tests.test_scope import create
from tests.test_trash import change, env, key, move, preview

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("paper_db")]


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def download(client, path):
    response = await client.get(path)
    assert response.status_code == 200 and response.content
    return response.content


async def test_run_replay_and_html_belong_to_owner(env):
    """用已完成、有事件且能下载的任务，避免因游标无效或文件尚未生成而误判。"""
    app, a, _, chat, files, run, _ = env
    rid = run.rsplit("/", 1)[1]
    artifact = "/artifacts/" + files["html"]
    original = await download(a, artifact)
    assert await download(a, artifact + "/preview") == original
    detail = (await a.get(run)).json()
    replay = run + "/events?after=0"
    history = events(await a.get(replay))
    assert history and len(history) == detail["last_event_seq"]
    result = (await a.get(chat + "/artifacts", params={"run_id": rid})).json()
    assert files["html"] in {item["artifact_id"] for item in result["artifacts"]}

    async with browser(app) as b:
        await register(b, "readerB")
        _, own = await upload(b, pdf())
        own_chat = await create(b, {"paper_id": own["paper_id"]})
        # 父会话属于 B，筛选用的任务却属于 A。
        assert (await b.get(own_chat + "/artifacts", params={"run_id": rid})).status_code == 404
        for path in (replay, run + "/events?after=" + str(detail["last_event_seq"]),
                     artifact, artifact + "/preview"):
            denied = await b.get(path)
            assert denied.status_code == 404, path
            assert denied.headers["content-type"].startswith("application/json")
            assert set(denied.json()) == {"detail"}
    assert events(await a.get(replay)) == history
    assert await download(a, artifact) == original


async def test_import_requires_both_session_and_file_ownership(env):
    """A、B 各上传相同 PDF，A 给自己的另一段对话授权，B 无权导入或代为撤销。"""
    app, a, paper, _, files, _, _ = env
    target = await create(a, {"paper_id": paper.rsplit("/", 1)[1]}) + "/imports"
    grant = {"artifact_id": files["plan"], "revision": 1, "context_epoch": 1,
             "scope_revision": 1, "allow": True}
    assert (await a.put(target, json=grant)).status_code == 200
    async with browser(app) as b:
        await register(b, "readerB")
        _, own = await upload(b, pdf())
        other = await create(b, {"paper_id": own["paper_id"]}) + "/imports"
        assert (await b.put(other, json=grant)).status_code == 404
        assert (await b.put(target, json=dict(grant, allow=False))).status_code == 404
        assert (await b.get(other)).json()["items"] == []
    choices = (await a.get(target)).json()["items"]
    assert [f["artifact_id"] for f in choices if f["authorized"]] == [files["plan"]]
    assert (await a.put(target, json=dict(grant, allow=False))).status_code == 200
    assert not any(f["authorized"] for f in (await a.get(target)).json()["items"])


async def test_mixed_deletion_is_rejected_as_a_whole(env):
    """B 删除自己的论文时混入 A 的成果，整个请求必须失败，不能先删除其中一部分。"""
    app, a, _, _, files, _, _ = env
    html = "/artifacts/" + files["html"]
    original = await download(a, html)
    async with browser(app) as b:
        await register(b, "readerB")
        paper, own = await upload(b, pdf())
        chat = await create(b, {"paper_id": own["paper_id"]})
        before = await preview(b, paper)
        selection = {"request_id": key(), "preview_version": before["preview_version"],
                     "session_ids": [chat.rsplit("/", 1)[1]], "artifact_ids": [files["html"]]}
        assert (await b.post(paper + "/deletions", json=selection)).status_code == 404
        assert (await b.get("/trash")).json()["items"] == []
        assert (await b.get(chat)).status_code == 200
        assert await preview(b, paper) == before
        # 不改预览版本，只去掉外来文件，验证本人这部分操作确实合法。
        response = await b.post(paper + "/deletions", json=dict(selection, artifact_ids=[]))
        assert response.status_code == 200
        items = response.json()["items"]
        assert {i["resource_type"] for i in items} == {"paper", "session"}
        await change(b, *items)
    assert (await a.get("/trash")).json()["items"] == []
    assert await download(a, html) == original


async def test_session_and_html_deletion_require_owner(env):
    """即使 B 带上当前有效的预览版本，也不能删除、恢复或清空 A 的对话和 HTML。"""
    app, a, _, chat, files, run, _ = env
    html = "/artifacts/" + files["html"]
    original = await download(a, html)
    messages = (await a.get(chat + "/messages")).json()["messages"]
    assert messages
    async with browser(app) as b:
        await register(b, "readerB")
        for path in (chat, html):
            version = (await preview(a, path))["preview_version"]
            body = {"request_id": key(), "preview_version": version,
                    "session_ids": [], "artifact_ids": []}
            assert (await b.get(path + "/deletion-preview")).status_code == 404
            assert (await b.post(path + "/deletions", json=body)).status_code == 404
            assert (await b.delete(path, headers={"Idempotency-Key": key()})).status_code == 404
            assert (await preview(a, path))["preview_version"] == version
        assert (await a.get("/trash")).json()["items"] == []
        assert (await a.get(chat + "/messages")).json()["messages"] == messages
        assert await download(a, html) == original

        # A 主动把两项放入临时回收站，再验证 B 无法操作，最后由 A 恢复。
        batch, _ = await move(a, chat, files=[files["html"]])
        items = batch["items"]
        assert {item["resource_type"] for item in items} == {"session", "artifact"}
        assert (await b.get("/trash")).json()["items"] == []
        for purge in (False, True):
            await change(b, *items, purge=purge, expected=404)
            remaining = (await a.get("/trash")).json()["items"]
            assert {i["trash_id"] for i in remaining} == {i["trash_id"] for i in items}
    await change(a, *items)
    assert (await a.get(run)).json()["status"] == "completed"
    assert (await a.get(chat + "/messages")).json()["messages"] == messages
    assert await download(a, html) == original
    assert (await a.get("/trash")).json()["items"] == []
