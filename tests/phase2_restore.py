"""用真实 PDF 在两个一次性检索库间演练备份恢复，问答使用本地固定回复。"""

import argparse
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from app import main
from app.db.migrations import prepare
from app.db.postgres import prepare_retrieval
from app.files.backup import create, restore, verify
from app.llm import provider
from tests.pg_fixture import _docker, temporary_postgres
from tests.test_chat import CONFIG, LOGIN, ROOT as CONFIG_URL, done, send
from tests.test_papers import browser, register, search, upload


def workspace(root, key, initialize=False):
    with patch.object(main, "ROOT", root):
        app = main.create_app(key_path=key)
    if initialize:
        for db in (app.state.auth.database, app.state.rag.service.store.db):
            prepare(db.engine, db.path, db.name)
    return app


async def check_source(client, path, hit):
    response = await client.get(path + "/read", params={"chunk_id": hit["chunk_id"]})
    assert response.status_code == 200, response.text
    assert response.json()["results"][0]["text"] == hit["text"]


async def exercise(folder, document, question):
    key = folder / "private" / "model-v1.key"
    root, snapshot, copy = folder / "original", folder / "snapshot", folder / "restored"
    with temporary_postgres(with_id=True) as (original, container):
        prepare_retrieval(original)
        app = workspace(root, key, initialize=True)
        async with app.router.lifespan_context(app), browser(app) as c, browser(app) as other:
            uid = await register(c)
            path, paper = await upload(c, document.read_bytes())
            hit = (await search(c, path, query=question))["results"][0]
            await check_source(c, path, hit)
            await register(other, "readerB")
            other_path, _ = await upload(other, document.read_bytes())
            assert other_path != path
            assert (await other.get(path + "/status")).status_code == 404
            assert (await other.get(path + "/read", params={"chunk_id": hit["chunk_id"]})).status_code == 404
            config = (await c.post(CONFIG_URL, json=CONFIG)).json()
            pid = paper["paper_id"]
            chat = "/sessions/" + (await c.post("/sessions", json={"paper_id": pid})).json()["session_id"]
            request = dict(request_id="first", question=question, mode="qa", context_epoch=1,
                           model_config_id=config["config_id"], model_config_revision=config["revision"])
            with patch.object(provider, "post_message", return_value={"content": "参考论文 [1]"}) as fake:
                run = await done(c, await send(c, chat, request))
                assert fake.called
            citation = run["result"]["citations"][0]
            assert citation["paper_id"] == pid and citation["chunk_id"] == hit["chunk_id"]
            history = (await c.get(chat + "/messages")).json()["messages"]
            assert len(history) == 2
            print("upload, isolation, citation OK", flush=True)
            # 仅暂停本次新建的容器，释放已有连接，避免复用半开的 TCP 连接。
            app.state.rag.service.engine.dispose()
            _docker("pause", container)
            try:
                assert (await c.get("/papers")).status_code == 503
                assert (await c.get(chat + "/messages")).json()["messages"] == history
                async with browser(app) as fresh:
                    assert (await fresh.post("/auth/login", json=LOGIN)).status_code == 200
            finally:
                _docker("unpause", container)
            await check_source(c, path, hit)
            print("database outage and live recovery OK", flush=True)
        assert create(root, snapshot, original, key) == verify(snapshot)
        with temporary_postgres() as target:
            restore(snapshot, copy, target, key)
            restored = workspace(copy, key)
            async with restored.router.lifespan_context(restored), browser(restored) as c2:
                c2.cookies.update(c.cookies)
                assert (await c2.get(chat + "/messages")).status_code == 401
                login = await c2.post("/auth/login", json=LOGIN)
                assert login.status_code == 200 and login.json()["user_id"] == uid
                assert (await c2.get(chat + "/messages")).json()["messages"] == history
                assert (await search(c2, path, query=question))["results"][0]["chunk_id"] == hit["chunk_id"]
                await check_source(c2, path, hit)
                print("restored login, messages, search and original text OK", flush=True)
        # 恢复副本演练后，原库仍可启动并读取同一条证据。
        original_app = workspace(root, key)
        async with original_app.router.lifespan_context(original_app), browser(original_app) as c3:
            assert (await c3.post("/auth/login", json=LOGIN)).status_code == 200
            await check_source(c3, path, hit)
            print("original workspace reopened OK")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("document", type=Path)
    parser.add_argument("--question", default="scaled dot product attention")
    options = parser.parse_args()
    with TemporaryDirectory() as temp:
        asyncio.run(exercise(Path(temp), options.document, options.question))
