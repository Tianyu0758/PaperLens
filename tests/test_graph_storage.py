"""正式执行图的独立 SQLite 验证和带租约的临时 PostgreSQL 验证。"""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from app.db.graph_checkpoints import run_async
from app.llm.provider import ProviderError
from app.tasks import execution_graph as graph
from app.tasks.graph_runtime import invoke_graph
from app.tasks.graph_store import RunSaver, run_saver
from app.tasks.lease import LostLease
from tests.test_task_foundation import store, submit, take


def test_sqlite_reopen_independent(tmp_path, monkeypatch):
    path = str(tmp_path / "progress.sqlite3")
    monkeypatch.setattr(graph.plans,"start",lambda *args: None)
    service = SimpleNamespace(store=None, _step=lambda *args:None, context=AsyncMock(return_value=[]),
        retrieve_qa=AsyncMock(return_value=(["private evidence"],[])),
        compose_qa=AsyncMock(return_value=("private answer",[])))
    job = {"mode":"qa","run_id":"test-run","lease":SimpleNamespace(epoch=1),"question":"private question"}

    async def scenario():
        async with AsyncSqliteSaver.from_conn_string(path) as saver:
            await invoke_graph(graph.RUN_GRAPH, graph.RunFlow(service,job), "route", 12, saver=saver)
        async with AsyncSqliteSaver.from_conn_string(path) as reopened:
            config = {"configurable":{"thread_id":"test-run"}}
            snapshot = await reopened.aget_tuple(config)
            values = snapshot.checkpoint["channel_values"]
            assert values["next"]=="end" and values["epoch"]==1
            assert "private" not in str([item async for item in reopened.alist(config)])
            assert not await reopened.aget_tuple({"configurable":{"thread_id":"different"}})
    asyncio.run(scenario())


def test_unavailable_never_invokes_or_falls_back(monkeypatch):
    monkeypatch.delenv("PAPERLENS_PG_PASSWORD",raising=False)
    async def scenario():
        with pytest.raises(ProviderError,match="graph_unavailable"):
            async with run_saver(SimpleNamespace(),{"lease":object()}):
                pytest.fail("不能回退到本机数据库")
    asyncio.run(scenario())


def test_expired_writer_and_missing_snapshot(paper_db, store):
    rid,_ = submit(store)
    old = take(store,rid)
    service = SimpleNamespace(store=store,_step=lambda *args,**kw:None)

    async def scenario():
        async with run_saver(service,{"lease":old}) as saver:
            assert isinstance(saver, RunSaver)
            with pytest.raises(LostLease):
                await saver.aget_tuple({"configurable":{"thread_id":"wrong-run"}})
            saver.register({"epoch":1,"id":"missing"})
            store.clock.advance(60)
            assert store.queue.recover(old.dispatch_id,retry_safe=True)
            active = take(store,rid)
            with pytest.raises(LostLease):
                saver.register({"epoch":1,"id":"late"})
            with store.db.connection() as db:
                raw = db.execute("SELECT checkpoint_json FROM runs WHERE run_id=?",(rid,)).fetchone()[0]
            assert json.loads(raw)["graph_cursor"]["id"]=="missing"
            with pytest.raises(ProviderError,match="graph_conflict"):
                async with run_saver(service,{"lease":active,"checkpoint_json":raw}):
                    pytest.fail("缺失的检查点不能恢复")
    run_async(scenario())
