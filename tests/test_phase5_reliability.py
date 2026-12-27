"""5C 联调。只停本测试创建的 Redis，观察同一个 API 和 Worker 如何处理两个账号的请求。"""

import asyncio
from collections import Counter

from app.tasks.streams import GROUP, STREAM, connect
from tests.pg_fixture import _docker
from tests.test_chat import done, events, send, setup
from tests.test_papers import browser
from tests.test_qa_streams import api, count, pytestmark, queue_env, until, worker
from tests.test_scope import create


def test_redis_outage_while_api_and_worker_stay_up(queue_env, tmp_path):
    """离线时接单、查重、取消和超时。恢复后只有仍有效的任务能调用模型。"""
    async def scenario():
        async with api(tmp_path) as (app, a), browser(app) as b, worker(tmp_path) as proc:
            _, paper, chat_a, data_a = await setup(a)
            _, _, chat_b, data_b = await setup(b, username="readerB")
            extra = await create(a, {"paper_id": paper})
            store = app.state.chat.store
            warm = await send(a, chat_a, dict(data_a, request_id="warm"))
            await done(a, warm)
            assert count(tmp_path) == 1

            # 先等预热消息确认，再停临时队列，避免把预热时丢失 ACK 混入本场景。
            async def drained():
                return (await redis.xpending(STREAM, GROUP))["pending"] == 0

            async with connect() as redis:
                await until(drained, tmp_path)
            await asyncio.to_thread(_docker, *queue_env, "stop", "--timeout", "5", "queue")
            assert not await asyncio.to_thread(_docker, *queue_env, "ps", "--status", "running", "-q", "queue")

            # A 并发重发同一次请求，B 使用同一请求号。幂等范围不能跨会话或账号。
            first, duplicate, cancelled = await asyncio.gather(
                send(a, chat_a, data_a), send(a, chat_a, data_a), send(b, chat_b, data_b))
            assert first == duplicate and first != cancelled
            for _ in range(2):
                response = await b.post(cancelled + "/cancel")
                assert response.status_code == 200 and response.json()["status"] == "cancelled"
            second = await send(b, chat_b, dict(data_b, request_id="next"))
            expired = await send(a, extra, dict(data_a, request_id="expires"))

            # 只缩短临时库里这一个任务的排队期限。其余任务保留真实的预留、重试和超时时间。
            with store.db.connection(write=True) as db:
                changed = db.execute("""UPDATE task_outbox SET queue_deadline=created_at
                    WHERE task_id=? AND closed_at IS NULL AND claim_token IS NULL""", (expired.split("/")[-1],))
                assert changed.rowcount == 1
            async with asyncio.timeout(60):
                while (await a.get(expired)).json()["status"] == "queued":
                    await asyncio.sleep(.2)
                # 等待至少一条有效任务已经尝试投递，防止在调度器巡检前就恢复 Redis。
                while True:
                    with store.db.connection() as db:
                        attempted = db.execute("""SELECT 1 FROM task_outbox WHERE task_kind='qa'
                            AND delivery_state='publishing' AND closed_at IS NULL AND publish_attempts>0""").fetchone()
                    if attempted:
                        break
                    await asyncio.sleep(.2)
            assert (await done(a, expired, "interrupted"))["started_at"] is None
            assert (await a.get(first)).json()["status"] == "queued"
            assert (await b.get(second)).json()["status"] == "queued"
            assert count(tmp_path) == 1 and proc.poll() is None

            # 重启同一个临时 Redis，不重启 API 或 Worker，也不手工重发业务请求。
            await asyncio.to_thread(_docker, *queue_env, "up", "-d", "--wait", "--wait-timeout", "40",
                                    "queue", timeout=75)
            async with asyncio.timeout(75):
                for client, path in ((a, first), (b, second)):
                    while not (await client.get(path)).json()["finished_at"]:
                        assert proc.poll() is None
                        await asyncio.sleep(.25)
                    assert (await done(client, path))["result"]["citations"]
            async with connect() as redis:
                await until(drained, tmp_path)

            for client, path, status in ((a, first, "completed"), (b, second, "completed"),
                                         (b, cancelled, "cancelled"), (a, expired, "interrupted")):
                result = await done(client, path, status)
                trace = events(await client.get(path + "/events"))
                assert trace[-1]["event"] == "run." + status
                assert sum(row["event"] == "run." + status for row in trace) == 1
                if status != "completed":
                    assert result["started_at"] is None
            assert count(tmp_path) == 3 and proc.poll() is None
            with store.db.connection() as db:
                assert db.execute("SELECT count(*) FROM runs").fetchone()[0] == 5
                assert not db.execute("SELECT 1 FROM task_outbox WHERE closed_at IS NULL").fetchone()
                calls = Counter(tuple(r) for r in db.execute("SELECT run_id,state FROM model_calls"))
                assert calls == Counter((p.split("/")[-1], "succeeded") for p in (warm, first, second))

    asyncio.run(scenario())
