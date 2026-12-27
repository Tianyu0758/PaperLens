"""真实 Redis 与临时 pgvector 联调。仅在显式开启时创建隔离容器，退出时只清理本次测试资源。"""

import asyncio
from contextlib import asynccontextmanager
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
from uuid import uuid4

import pytest

from app.tasks.streams import connect, STREAM, GROUP, QUARANTINE
from tests.app_fixture import initialized_app
from tests.pg_fixture import _docker
from tests.test_chat import LOGIN, done, send, setup
from tests.test_papers import browser

pytestmark = [pytest.mark.usefixtures("paper_db"),
              pytest.mark.skipif(os.getenv("PAPERLENS_TEST_REDIS") != "1", reason="需要临时 Redis 容器")]


@pytest.fixture
def queue_env(monkeypatch):
    project = "qa-test-" + uuid4().hex
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    monkeypatch.setenv("PAPERLENS_REDIS_PORT", str(port))
    monkeypatch.setenv("PAPERLENS_REDIS_PASSWORD", secrets.token_hex(24))
    cli = ("compose", "-p", project, "-f", str(Path(__file__).resolve().parents[1]/"compose.queue.yaml"))
    try:
        _docker(*cli, "up", "-d", "--wait", "--wait-timeout", "40", timeout=120)
        # 只向联调用例提供本次随机项目的 Compose 命令前缀。
        yield cli
    finally:
        _docker(*cli, "down", "-v", "--timeout", "3")


@asynccontextmanager
async def api(root):
    app = initialized_app(root/"agent.sqlite3", qa_queue=True)
    async with app.router.lifespan_context(app), browser(app) as client:
        yield app, client


@asynccontextmanager
async def worker(root, module="tests.qa_worker_fixture", *args):
    with (root/"worker.log").open("ab") as out:
        proc = subprocess.Popen([sys.executable, "-B", "-m", module, str(root), *args],
                                cwd=Path(__file__).resolve().parents[1], stdout=out, stderr=out,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            yield proc
        finally:
            if proc.poll() is None:
                proc.terminate()
            await asyncio.to_thread(proc.wait, timeout=10)


async def until(check, root):
    for _ in range(300):
        if await check():
            return
        await asyncio.sleep(.05)
    log = root/"worker.log"
    pytest.fail(log.read_text(encoding="utf-8", errors="replace")[-900:] if log.exists() else "队列等待超时")


def count(root):
    return (root/"calls").read_text().count("called") if (root/"calls").exists() else 0


def test_truncated_output_pauses_once(queue_env, tmp_path):
    async def scenario():
        (tmp_path/"truncated").touch()
        async with api(tmp_path) as (app, client), worker(tmp_path):
            _, _, path, data = await setup(client)
            run = await send(client, path, data)
            item = await done(client, run, "needs_confirmation")
            assert "输出上限" in item["error"] and item["error_code"] == "unknown_call"
            assert count(tmp_path) == 1
            with app.state.chat.store.db.connection() as db:
                assert tuple(db.execute("SELECT state,error_code FROM model_calls").fetchone()) == (
                    "unknown", "qa_answer.output_limit")
    asyncio.run(scenario())


def test_redis_replay_restart_and_charge(queue_env, tmp_path):
    async def scenario():
        async with connect() as redis:
            async with api(tmp_path) as (app, client):
                _, _, path, data = await setup(client)
                run = await send(client, path, data)
                assert await send(client, path, data) == run
                await until(lambda: redis.xlen(STREAM), tmp_path)
                fields = (await redis.xrange(STREAM))[0][1]
                assert set(fields) == {"v", "kind", "task_id", "dispatch_id"}
                assert count(tmp_path) == 0
            # 丢失已投递未领取的消息和组。只操作专用随机端口测试实例的一条流。
            await redis.delete(STREAM)
            async with api(tmp_path) as (_, client):
                await until(lambda: redis.xlen(STREAM), tmp_path)
                assert (await redis.xrange(STREAM))[0][1] == fields
                await redis.xadd(STREAM, fields)
                await redis.xadd(STREAM, {"bad":"ignored"})
                (tmp_path/"pause").touch()
                (tmp_path/"drop_ack").touch()
                async with worker(tmp_path):
                    async def called():
                        return count(tmp_path) == 1
                    await until(called, tmp_path)
                    # 模拟进程在提交前退出的情况单独测试，这里让请求正常提交但丢失 ACK。
                    (tmp_path/"pause").unlink()
                    assert (await client.post("/auth/login", json=LOGIN)).is_success
                    result = await done(client, run)
                    assert result["result"]["citations"] and count(tmp_path) == 1
                    async def lost():
                        return (tmp_path/"ack_lost").exists() and await redis.xlen(QUARANTINE)
                    await until(lost, tmp_path)
            for row in await redis.xpending_range(STREAM, GROUP, "-", "+", 10):
                await redis.xclaim(STREAM, GROUP, "old", 0, [row["message_id"]], idle=31000)
            async with api(tmp_path) as (app, client), worker(tmp_path):
                assert (await client.post("/auth/login", json=LOGIN)).is_success
                async def drained():
                    return (await redis.xpending(STREAM, GROUP))["pending"] == 0
                await until(drained, tmp_path)
                assert count(tmp_path) == 1
                assert (await client.get(run+"/events")).text.count("event: run.completed") == 1
                assert len((await client.get(path+"/messages")).json()["messages"]) == 2
                (tmp_path/"disconnect").touch()
                unknown = await send(client, path, dict(data, request_id="second"))
                await done(client, unknown, "needs_confirmation")
                with app.state.chat.store.db.connection() as db:
                    assert db.execute("SELECT error_code FROM model_calls WHERE state='unknown'").fetchone()[0] == "qa_answer.network_error"
                assert count(tmp_path) == 2
                assert (await client.post(unknown+"/resolve")).is_success
                (tmp_path/"disconnect").unlink()
                (tmp_path/"reject").touch()
                rejected = await send(client, path, dict(data, request_id="third"))
                assert (await done(client, rejected, "failed"))["error_code"] == "insufficient_balance"
                assert count(tmp_path) == 3
                with app.state.chat.store.db.connection() as db:
                    assert [r[0] for r in db.execute("SELECT state FROM model_calls ORDER BY rowid")] == [
                        "succeeded", "unknown", "failed"]
    asyncio.run(scenario())


def test_api_restart_during_model_call(queue_env, tmp_path):
    async def scenario():
        (tmp_path/"pause").touch()
        async with api(tmp_path) as (_, client):
            _, _, path, data = await setup(client)
            run = await send(client, path, data)
        async with worker(tmp_path):
            async with api(tmp_path):
                async def called():
                    return count(tmp_path) == 1
                await until(called, tmp_path)
            async with api(tmp_path) as (_, client):
                assert (await client.post("/auth/login", json=LOGIN)).is_success
                assert (await client.get(run)).json()["status"] == "running"
                (tmp_path/"pause").unlink()
                assert (await done(client, run))["result"]["answer"] == "cedar growth [1]"
                assert count(tmp_path) == 1
    asyncio.run(scenario())


def test_worker_exit_after_send(queue_env, tmp_path):
    async def scenario():
        (tmp_path/"pause").touch()
        async with api(tmp_path) as (app, client):
            _, _, path, data = await setup(client)
            async with worker(tmp_path):
                run = await send(client, path, data)
                async def called():
                    return count(tmp_path) == 1
                await until(called, tmp_path)
            # 子进程已终止，只在临时库推进到租约过期，不必实际等待一分钟。
            with app.state.chat.store.db.connection(write=True) as db:
                assert db.execute("SELECT state FROM model_calls").fetchone()[0] == "intent"
                db.execute("UPDATE task_outbox SET lease_until='2000-01-01T00:00:00Z' WHERE closed_at IS NULL")
            (tmp_path/"pause").unlink()
            await done(client, run, "needs_confirmation")
            async with connect() as redis:
                pending = await redis.xpending_range(STREAM, GROUP, "-", "+", 10)
                assert len(pending) == 1
                await redis.xclaim(STREAM, GROUP, "offline", 0, [pending[0]["message_id"]], idle=31000)
                async with worker(tmp_path):
                    async def drained():
                        return (await redis.xpending(STREAM, GROUP))["pending"] == 0
                    await until(drained, tmp_path)
                    assert count(tmp_path) == 1
                    assert (await client.post(run+"/resolve")).is_success
                    again = await send(client, path, dict(data, request_id="next", question="zyxwv123zz"))
                    assert (await done(client, again))["result"]["citations"]
                    with app.state.chat.store.db.connection() as db:
                        assert [tuple(r) for r in db.execute("SELECT step_key,state FROM model_calls ORDER BY rowid")] == [
                            ("answer","unknown"), ("keywords","succeeded"), ("answer","succeeded")]
    asyncio.run(scenario())


def test_shared_capacity_and_admission(tmp_path):
    """同一账号的本地研究助手与独立问答共享两个名额，查重先于积压限制。"""
    from fastapi import HTTPException
    from app.chat.chat_schema import Question
    from app.chat.chat_store import ChatStore
    from app.db.database import Database
    from app.db.migrate import main
    from tests.test_task_foundation import OWNER, Clock, dispatch, seed

    assert main(["upgrade", "--data-dir", str(tmp_path)]) == 0
    db = Database(tmp_path/"agent.sqlite3")
    store = ChatStore(db, Clock(), managed_modes={"qa"})
    with db.connection(write=True) as conn:
        seed(conn)
        for n in range(4):
            conn.execute("""INSERT INTO sessions(session_id,user_id,paper_id,title,created_at,updated_at)
                            VALUES(?,?,'p','chat','t','t')""", (str(n),OWNER))
    def accept(sid, mode="qa"):
        data = Question(question="cedar", request_id="fixed", mode=mode,
                        model_config_id="c", model_config_revision=1, context_epoch=1)
        return store.accept(OWNER,sid,data,None,data.question,mode,"p","batch")
    local, _ = accept("s", "agent")
    assert store.start(OWNER, local)
    one, two, three = (accept(str(n))[0] for n in range(3))
    assert accept("0") == (one, False)
    with pytest.raises(HTTPException) as exc:
        accept("3")
    assert exc.value.status_code == 429
    assert store.queue.reserve(dispatch(store, one))
    assert not store.queue.reserve(dispatch(store, two))
    store.finish(local, answer="done")
    assert store.queue.reserve(dispatch(store, two))
    assert not store.queue.reserve(dispatch(store, three))
    store.cancel(OWNER, one)
    assert store.queue.reserve(dispatch(store, three))
    db.close()
