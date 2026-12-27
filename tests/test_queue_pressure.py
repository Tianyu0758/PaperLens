"""真实积压与恢复演练。仅操作测试夹具的临时 Redis、PostgreSQL 和本轮新建的账号目录。"""

import asyncio
from collections import Counter
from contextlib import AsyncExitStack
from datetime import timedelta
import json
import logging
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.accounts.auth import stamp, utcnow
from app.tasks.scheduler import Scheduler, trim_confirmed
from app.tasks.streams import connect, STREAM, GROUP, RESEARCH_STREAM, RESEARCH_GROUP
from tests.app_fixture import initialized_app
from tests.load_metrics import concurrency, duplicates, measures, p95, span
from tests.phase3_load import MODULE, SETTINGS, ask, collect, drain, init, session
from tests.test_papers import browser
from tests.test_qa_streams import queue_env, worker, until


def test_load_metrics():
    assert p95(range(1,21)) == 19 and p95([4,7,2]) == 7 and p95([]) is None

    def task(user, *starts):
        return dict(owner=user, vectors=[dict(key=1,begin=t,end=t+5) for t in starts])

    # 同任务两次、其他账号一次均不算跨任务复用。第 4 个查询与首个重叠，第 5 个已有完成结果。
    sample = [task("a",0,1), task("b",2), task("a",3), task("a",6)]
    assert duplicates(sample)==dict(queries=5,reusable=1,overlapping=1)


def test_queue_wait_alert(caplog):
    now = utcnow()
    scheduler = Scheduler.__new__(Scheduler)
    scheduler.store = SimpleNamespace(now=lambda:stamp(now))
    long_wait = dict(available_at=stamp(now-timedelta(seconds=61)), delivery_state="published")
    short = dict(available_at=stamp(now-timedelta(seconds=59)), delivery_state="pending")
    with caplog.at_level(logging.INFO, logger="app.tasks.scheduler"):
        scheduler.check_wait([short, dict(long_wait,delivery_state="blocked")])
        assert not caplog.records
        scheduler.check_wait([short, long_wait])
        scheduler.check_wait([long_wait])
        scheduler.check_wait([])
    assert caplog.messages == ["queue_wait kind=qa overdue=1 oldest_seconds=61", "queue_wait_cleared kind=qa"]


requires_queue = pytest.mark.skipif(os.getenv("PAPERLENS_TEST_REDIS")!="1", reason="需要临时 Redis")


@requires_queue
def test_keep_unconfirmed(queue_env):
    async def check():
        async with connect() as redis:
            stream = "test:pressure:trim"
            first, second = "one", "two"
            await redis.xgroup_create(stream,first,id="0-0",mkstream=True)
            await redis.xgroup_create(stream,second,id="0-0")
            for sid in ("1-0","2-0","3-0"):
                await redis.xadd(stream, {"v":"1"}, id=sid)
            for group in (first,second):
                await redis.xreadgroup(group,"reader",{stream:">"},count=2)
                await redis.xack(stream,group,"1-0")
            await redis.xack(stream,first,"2-0")
            # 第一条所有组已确认，第二条仅一组确认，第三条两个组都还没读。
            assert await trim_confirmed(redis,stream) == 1
            assert [sid for sid,_ in await redis.xrange(stream)] == ["2-0","3-0"]
            assert (await redis.xpending(stream,second))["pending"] == 1
            await redis.xack(stream,second,"2-0")
            assert await trim_confirmed(redis,stream) == 1
            assert [sid for sid,_ in await redis.xrange(stream)] == ["3-0"]
    asyncio.run(check())


async def burst(root):
    (root/"load-test").touch()
    app = initialized_app(root/"agent.sqlite3", qa_queue=True, rag_queue=True, rag_settings=SETTINGS)
    async with AsyncExitStack() as stack:
        await stack.enter_async_context(app.router.lifespan_context(app))
        await stack.enter_async_context(worker(root,MODULE,"rag"))
        accounts = [await init(await stack.enter_async_context(browser(app)),i) for i in range(6)]
        async with worker(root,MODULE,"chat"):
            await drain(app,root)
            await ask(accounts[0],await session(accounts[0]))
            before = await drain(app,root)

        # 对话进程完全停止，API 继续接单。先触发个人限额，再触发全局限额。
        labels = {}
        refused = Counter()
        for i,account in enumerate(accounts):
            for trace,limit in (("qa",3),("distinct",2)):
                for _ in range(limit if i<5 else 0):
                    rid = await ask(account,await session(account),trace)
                    labels[rid] = trace
                if i in (0,5):
                    status = 429 if i==0 else 503
                    assert await ask(account,await session(account),trace,expected=status) is None
                    refused[str(status)] += 1
        assert len(labels)==25
        with app.state.chat.store.db.connection() as db:
            assert db.execute("SELECT count(*) FROM runs WHERE status='queued'").fetchone()[0]==25
            assert db.execute("SELECT count(*) FROM model_calls").fetchone()[0]==1
        async with connect() as redis:
            # 专用测试实例中重建消费组，模拟丢失消费进度。初始消息会再次出现。
            for stream,group in ((STREAM,GROUP),(RESEARCH_STREAM,RESEARCH_GROUP)):
                assert await redis.xgroup_destroy(stream,group)
                await redis.xgroup_create(stream,group,id="0-0")
            async with worker(root,MODULE,"chat"):
                after = await drain(app,root)
                async def clean():
                    for stream,group in ((STREAM,GROUP),(RESEARCH_STREAM,RESEARCH_GROUP)):
                        if (await redis.xpending(stream,group))["pending"]:
                            return False
                    return True
                await until(clean,root)
        with app.state.chat.store.db.connection() as db:
            assert db.execute("SELECT count(*) FROM model_calls WHERE state='succeeded'").fetchone()[0]==46
            assert db.execute("SELECT count(*) FROM run_events WHERE event_type='run.completed'").fetchone()[0]==26
        batch = {k:v for k,v in after.items() if k not in before}
        assert set(labels)=={row["task_id"] for row in batch.values()}
        tasks = collect(root,app,batch,{},labels)
        assert len(tasks)==25
        wall = span(tasks)
        return dict(refused=refused, peak=concurrency(tasks), seconds=round(wall,3),
                    kinds={k:measures([t for t in tasks if t["kind"]==k],wall) for k in ("qa","agent")})


@requires_queue
def test_overload_and_rebuild(paper_db,queue_env,tmp_path):
    result = asyncio.run(burst(tmp_path))
    print(json.dumps(result), flush=True)
    output = os.getenv("PAPERLENS_LOAD_REPORT")
    if output:
        file = Path(output)/"recovery.json"
        file.parent.mkdir(parents=True,exist_ok=True)
        with file.open("x",encoding="utf-8") as out:
            json.dump(result,out,indent=2)
            out.write("\n")
