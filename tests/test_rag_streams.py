"""通过真实 Redis、临时 pgvector 与独立 RAG 进程验证跨库恢复、补向量和删除。"""

import asyncio
from contextlib import asynccontextmanager
import os

import pytest

from app.rag.settings import RagSettings
from app.tasks.streams import connect
from tests.app_fixture import initialized_app
from tests.test_chat import LOGIN
from tests.test_papers import browser, register, submit, pdf, wait
from tests.test_qa_streams import worker, queue_env, until
from tests.test_trash import move, change

pytestmark = [pytest.mark.usefixtures("paper_db", "queue_env"),
              pytest.mark.skipif(os.getenv("PAPERLENS_TEST_REDIS") != "1", reason="需要临时 Redis")]
MODULE = "tests.rag_worker_fixture"
STREAM = "paperlens:ingest:v1"


@asynccontextmanager
async def api(root, qa=False):
    settings = RagSettings(embedding_url="http://127.0.0.1:1", embedding_model="fixture")
    app = initialized_app(root/"agent.sqlite3", rag_queue=True, qa_queue=qa, rag_settings=settings)
    async with app.router.lifespan_context(app), browser(app) as client:
        yield app.state.rag.service, client


def test_resume_after_index_commit(tmp_path):
    async def scenario():
        (tmp_path/"crash").touch()
        async with connect() as redis:
            async with api(tmp_path) as (papers, c):
                await register(c)
                data = pdf()
                item = await submit(c, data)
                path = "/papers/"+item["paper_id"]
                assert (await submit(c, data))["duplicate"]
                await until(lambda: redis.xlen(STREAM), tmp_path)
                assert not (tmp_path/"parses").exists()
                fields = (await redis.xrange(STREAM))[0][1]
                await redis.xadd(STREAM, fields)
            async with api(tmp_path) as (papers, c):
                assert (await c.post("/auth/login",json=LOGIN)).is_success
                async with worker(tmp_path, MODULE) as proc:
                    assert await asyncio.to_thread(proc.wait, timeout=16) == 22
                with papers.store.db.connection(write=True) as db:
                    assert db.execute("SELECT stage FROM ingestions").fetchone()[0] == "indexed"
                    assert not db.execute("SELECT 1 FROM chunks").fetchone()
                    db.execute("UPDATE task_outbox SET lease_until='2000' WHERE closed_at IS NULL")
                (tmp_path/"crash").unlink()
                async with worker(tmp_path, MODULE):
                    state = await wait(c,path)
                    assert state["embedding_status"] == "ready"
                    assert (tmp_path/"parses").read_text().splitlines() == ["parsed"]
                    assert (tmp_path/"vectors").read_text().splitlines() == ["embedded"]
                    with papers.store.db.connection() as db:
                        assert db.execute("SELECT count(*) FROM ingestions").fetchone()[0] == 1
                        assert not db.execute("SELECT 1 FROM task_outbox WHERE closed_at IS NULL").fetchone()
                        count = db.execute("SELECT count(*) FROM chunks").fetchone()[0]
                    with papers.engine.connect() as pg:
                        assert pg.exec_driver_sql("""SELECT count(*) FROM paperlens_retrieval.chunk_contents
                            WHERE ingestion_id=%s AND embedding IS NOT NULL""",
                            (item["latest_ingestion_id"],)).scalar_one() == count > 0
                    first = state["active_ingestion_id"]
                    assert (await c.post(path+"/reindex")).status_code == 202
                    assert (await wait(c,path))["active_ingestion_id"] != first
    asyncio.run(scenario())


def test_delete_during_embedding(tmp_path):
    async def scenario():
        (tmp_path/"pause_embed").touch()
        async with api(tmp_path) as (papers,c), worker(tmp_path, MODULE):
            await register(c)
            item = await submit(c,pdf())
            path = "/papers/"+item["paper_id"]
            async def sending():
                return (tmp_path/"vectors").exists()
            await until(sending,tmp_path)
            deleted,_ = await move(c,path)
            (tmp_path/"pause_embed").unlink()
            await change(c,*deleted["items"],purge=True)
            with papers.store.db.connection() as db:
                assert not db.execute("SELECT 1 FROM task_outbox").fetchone()
                assert not db.execute("SELECT 1 FROM papers").fetchone()
            with papers.engine.connect() as pg:
                assert pg.exec_driver_sql("""SELECT count(*) FROM paperlens_retrieval.chunk_contents
                    WHERE ingestion_id=%s""",(item["latest_ingestion_id"],)).scalar_one() == 0
    asyncio.run(scenario())


def test_old_answer_blocks_new_batch(tmp_path):
    """两个独立 Worker 同时工作，旧问答结束之前新追问只能排队。"""
    from tests.test_chat import setup, send, done

    async def scenario():
        async with api(tmp_path, qa=True) as (_, c), worker(tmp_path, MODULE), worker(tmp_path):
            _, pid, chat, data = await setup(c)
            paper = "/papers/"+pid
            old = (await c.get(paper+"/status")).json()["active_ingestion_id"]
            (tmp_path/"pause").touch()
            first = await send(c, chat, data)

            async def started():
                return (tmp_path/"calls").exists()
            await until(started, tmp_path)
            assert (await c.post(paper+"/reindex")).status_code == 202

            async def switching():
                return (await c.get(paper+"/status")).json()["switch_mode"]
            await until(switching, tmp_path)
            state = (await c.get(paper+"/status")).json()
            assert state["active_ingestion_id"] == old
            target = state["pending_ingestion_id"]
            assert target and target != old
            second = await send(c, chat, dict(data, request_id="after"))
            queued = (await c.get(second)).json()
            assert queued["wait_for_batch"] and queued["ingestion_id"] == target
            (tmp_path/"pause").unlink()
            assert (await done(c, first))["result"]["citations"][0]["ingestion_id"] == old
            assert (await done(c, second))["result"]["citations"][0]["ingestion_id"] == target
    asyncio.run(scenario())
