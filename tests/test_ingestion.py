"""2C-3A 真实数据库、模拟嵌入响应和可控时钟，验证两阶段入库、补偿和领取竞争。"""

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import uuid4

import httpx
import pytest
import sqlalchemy as sa

from app.db.migrations import prepare
from app.db.postgres import prepare_retrieval
from app.rag.embedding_jobs import DELAYS, EmbeddingJobs
from app.rag.ingestion import IngestionPipeline
from app.rag.processing import Processor
from app.rag.retrieval_store import RetrievalStore
from app.rag.settings import RagSettings
from app.rag.store import PaperStore
from tests.pg_fixture import temporary_postgres
from tests.test_db_migrations import chunk
from tests.test_papers import pdf


@pytest.fixture
def catalog(tmp_path):
    store = PaperStore(tmp_path / "rag.sqlite3", tmp_path / "storage")
    prepare(store.db.engine, store.db.path, "catalog")
    yield store
    store.db.close()


def test_claim_and_retry_schedule(catalog):
    owner = str(uuid4())
    pid, scope = catalog.begin(owner, "pypdf", "model", digest="first")
    catalog.finish(scope, None, [chunk()])
    now = datetime.now(UTC)
    jobs = EmbeddingJobs(catalog, lambda: now)
    for attempt, seconds in enumerate((*DELAYS, None)):
        with ThreadPoolExecutor(max_workers=4) as pool:
            claimed = [job for job in pool.map(lambda _: jobs.claim(), range(4)) if job]
        assert len(claimed) == 1
        job = claimed[0]
        assert jobs.settle(job, error=httpx.ConnectTimeout("private-diagnostic"))
        assert not jobs.settle(job, dimension=2)
        state = catalog.status(owner, pid)
        assert state["embedding_retry_count"] == attempt
        assert state["status"] == "ready" and state["retrieval_mode"] == "bm25"
        assert "private-diagnostic" not in str(state)
        if seconds:
            now += timedelta(seconds=seconds - 1)
            assert jobs.claim() is None
            now += timedelta(seconds=1)
    now += timedelta(days=1)
    assert jobs.claim() is None
    jobs.retry(scope, "model")
    claim = jobs.claim()
    assert jobs.settle(claim, error=ValueError("bad dimensions"))
    assert not catalog.status(owner, pid)["embedding_next_retry_at"]
    jobs.retry(scope, "model")
    assert jobs.settle(jobs.claim(), dimension=2)
    assert catalog.active(owner, pid) == (scope, "model")


def test_rebuild_preserves_hybrid_and_ignores_stale_claims(catalog):
    user = str(uuid4())
    pid, a = catalog.begin(user, "pypdf", "m", digest="original")
    catalog.finish(a, "A", [chunk()])
    jobs = EmbeddingJobs(catalog)
    assert jobs.settle(jobs.claim(), dimension=2)
    _, b = catalog.begin(user, "pypdf", "m", paper_id=pid)
    catalog.finish(b, "B", [chunk()])
    assert not catalog.activate(b, expected=a.ingestion_id)
    assert catalog.status(user, pid)["title"] == "A"
    job = jobs.claim()
    jobs.recover()
    assert not jobs.settle(job, dimension=2)
    assert jobs.settle(jobs.claim(), dimension=2)
    assert catalog.activate(b, expected=a.ingestion_id)
    assert catalog.active(user, pid) == (b, "m")
    assert catalog.status(user, pid)["title"] == "B"


@pytest.fixture(scope="module")
def index():
    if os.getenv("PAPERLENS_TEST_POSTGRES") != "1":
        pytest.skip("需要一次性 PostgreSQL 容器")
    with temporary_postgres() as engine:
        prepare_retrieval(engine)
        yield RetrievalStore(engine)
        assert engine.pool.checkedout() == 0


@pytest.fixture
def pipeline(catalog, index):
    processor = Processor(RagSettings(embedding_url="http://127.0.0.1:8003"))
    flow = IngestionPipeline(catalog, processor, lambda: index, lambda scope: None)
    user, data = str(uuid4()), pdf()
    pid, scope = catalog.begin(user, "pypdf", processor.model, digest=sha256(data).hexdigest())
    parent = catalog.paper_folder(scope)
    parent.mkdir(parents=True)
    (parent / "source.pdf").write_bytes(data)
    yield flow, user, pid, scope
    processor.http.close()


def test_body_first_then_fill_preserves_citations(pipeline, index, monkeypatch):
    flow, user, pid, scope = pipeline
    assert flow.process(scope)
    directory = flow.store.chunks(scope)
    assert all("text" not in row and "text_sha256" in row for row in directory)
    before = index.sparse(user, [scope], "cedar")
    assert before[0]["chunk_id"] == directory[0]["chunk_id"]
    assert not (flow.store.folder(scope) / "draft.json").exists()

    def timeout(texts):
        raise httpx.ReadTimeout("private diagnostic")

    monkeypatch.setattr(flow.processor, "embed", timeout)
    assert flow.embed_one()
    assert flow.store.status(user, pid)["embedding_status"] == "failed"
    assert index.sparse(user, [scope], "cedar") == before
    flow.jobs.retry(scope, flow.processor.model)
    monkeypatch.setattr(flow.processor, "embed", lambda texts: [[0.1, 0.9] for _ in texts])
    assert flow.embed_one()
    assert flow.store.active(user, pid) == (scope, flow.processor.model)
    assert index.sparse(user, [scope], "cedar") == before
    assert index.dense(user, [scope], flow.processor.model, [0, 1]).hits[0]["chunk_id"] == before[0]["chunk_id"]
    assert flow.store.chunks(scope) == directory


def test_resume_after_pg_commit_skips_parse_and_model(pipeline, index, monkeypatch):
    flow, user, pid, scope = pipeline
    with monkeypatch.context() as patch:
        def lost_ack(*args, **kwargs):
            raise ConnectionError("lost acknowledgement")

        patch.setattr(flow.store, "finish", lost_ack)
        assert flow.process(scope) is False
        assert flow.store.status(user, pid)["stage"] == "indexed"
    monkeypatch.setattr(flow.processor, "extract", lambda *_: pytest.fail("不应重复解析"))
    assert flow.process(scope)
    jobs = flow.jobs
    stale = jobs.claim()
    rows = flow.store.chunks(scope)
    assert index.fill_embeddings(user, scope, rows, flow.processor.model, [[0.1, 0.8]]) == 2
    jobs.recover()
    monkeypatch.setattr(flow.processor, "embed", lambda *_: pytest.fail("不应重复向量化"))
    assert flow.embed_one()
    assert not jobs.settle(stale, dimension=3)
    assert flow.store.status(user, pid)["retrieval_mode"] == "hybrid"


def test_batch_fill_idempotency_and_rollback(catalog, index):
    owner = str(uuid4())
    pid, s = catalog.begin(owner, "pypdf", "model", digest="q")
    rows = [chunk(i) for i in range(140)]
    index.write_batch(owner, s, rows)
    catalog.finish(s, None, rows)
    directory = catalog.chunks(s)
    vectors = [[.1, .7] for _ in rows]
    calls = []
    engine = index.sessions.kw["bind"]

    def interrupt(conn, cursor, sql, params, context, many):
        if sql.startswith("UPDATE paperlens_retrieval.chunk_contents"):
            calls.append(1)
            if len(calls) == 2:
                raise RuntimeError("模拟中断")

    sa.event.listen(engine, "before_cursor_execute", interrupt)
    try:
        with pytest.raises(RuntimeError, match="模拟中断"):
            index.fill_embeddings(owner, s, directory, "model", vectors)
    finally:
        sa.event.remove(engine, "before_cursor_execute", interrupt)
    assert index.batch_data(owner, s, directory)[1:] == (None, None)
    with pytest.raises(PermissionError):
        index.fill_embeddings(str(uuid4()), s, directory, "model", vectors)
    with pytest.raises(ValueError):
        index.fill_embeddings(owner, s, [dict(row, text_sha256="0"*64) for row in directory], "model", vectors)
    for _ in range(2):
        assert index.fill_embeddings(owner, s, directory, "model", vectors) == 2
    with pytest.raises(ValueError):
        index.fill_embeddings(owner, s, directory, "model", [[1, 0] for _ in rows])
    assert index.batch_data(owner, s, directory, verify_index=True)[1:] == ("model", 2)


def test_offline_db_preserves_retry_budget_and_recovery_checks_sections(pipeline, index, monkeypatch):
    from app.db.migrations import SchemaError

    flow, user, pid, scope = pipeline

    def offline():
        raise SchemaError("临时离线")

    with monkeypatch.context() as patch:
        patch.setattr(flow, "retrieval", offline)
        assert not flow.process(scope)
        assert flow.store.status(user, pid)["stage"] == "chunked"
    assert flow.process(scope)
    with monkeypatch.context() as patch:
        patch.setattr(flow, "retrieval", offline)
        with pytest.raises(SchemaError):
            flow.embed_one()
        state = flow.store.status(user, pid)
        assert state["embedding_status"] == "pending" and state["embedding_retry_count"] == 0
    _, candidate = flow.store.begin(user, "pypdf", None, paper_id=pid)
    with monkeypatch.context() as patch:
        patch.setattr(flow, "retrieval", offline)
        assert not flow.process(candidate)
    (flow.store.folder(candidate) / "sections.json").write_text("{}", encoding="utf8")
    assert flow.process(candidate)
    assert flow.store.status(user, pid)["ingestion_status"] == "failed"
    assert flow.store.active(user, pid)[0] == scope
    assert not index.sparse(user, [candidate], "cedar")
