"""2C-2 真库测试。显式开启时创建临时容器，覆盖检索对照、事务、隔离和数据库离线。"""

import asyncio
import math
import os
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
import sqlalchemy as sa

from app.llm import provider
from app.db.migrate import main
from app.db.migrations import SchemaError
from app.db.models.retrieval import BM25Posting, ChunkContent, HNSW_INDEX, HNSW_MODEL
from app.db.postgres import REVISION, inspect_retrieval, prepare_retrieval
from tests.reference_bm25 import build_bm25, sparse_search
from app.rag.ranking import cosine_similarity
from app.rag.retrieval_store import RetrievalStore, _dense_query, _range
from app.rag.store import Scope
from tests.pg_fixture import temporary_postgres
from tests.test_chat import LOGIN, done, send, setup
from tests.test_papers import running

pytestmark = pytest.mark.skipif(os.getenv("PAPERLENS_TEST_POSTGRES") != "1", reason="需要一次性 pgvector 容器")


def uid():
    return str(uuid4())


def scope(owner):
    return Scope(owner, uid(), uid())


def chunk(text, section="body"):
    return {"chunk_id": uid(), "text": text, "section_type": section}


@pytest.fixture(scope="module")
def engine():
    with temporary_postgres() as pg:
        with pg.connect() as conn:
            assert inspect_retrieval(conn) == "empty"
        assert prepare_retrieval(pg) == REVISION
        yield pg
        assert pg.pool.checkedout() == 0


@pytest.fixture
def store(engine):
    return RetrievalStore(engine)


def test_migrations_and_cli(engine, capsys):
    with engine.connect() as conn:
        version = conn.exec_driver_sql("SELECT extversion FROM pg_extension WHERE extname='vector'").scalar()
        assert inspect_retrieval(conn) == REVISION
        assert set(sa.inspect(conn).get_table_names(schema="paperlens_retrieval")) == {
            "chunk_contents", "bm25_postings", "alembic_version"
        }
    assert main(["upgrade", "--database", "retrieval"]) == 0
    assert main(["status", "--database", "retrieval"]) == 0
    log = capsys.readouterr().out
    assert log.count(REVISION) == 2
    assert os.environ["PAPERLENS_PG_PASSWORD"] not in log
    print("PostgreSQL", engine.dialect.server_version_info, "pgvector", version)


def test_transactional_ddl_rollback():
    with temporary_postgres() as isolated:
        def interrupt(conn, cursor, sql, params, context, many):
            if "CREATE INDEX ix_posting_term" in sql:
                raise RuntimeError("建索引中断")

        sa.event.listen(isolated, "before_cursor_execute", interrupt)
        try:
            with pytest.raises(RuntimeError, match="建索引中断"):
                prepare_retrieval(isolated)
        finally:
            sa.event.remove(isolated, "before_cursor_execute", interrupt)
        with isolated.connect() as conn:
            assert not sa.inspect(conn).has_schema("paperlens_retrieval")
        assert prepare_retrieval(isolated) == REVISION


@pytest.mark.parametrize("change", [
    "DROP INDEX paperlens_retrieval.ix_content_qwen_1024_cosine",
    "UPDATE paperlens_retrieval.alembic_version SET version_num='unknown'",
    "ALTER TABLE paperlens_retrieval.bm25_postings DROP CONSTRAINT fk_posting_scope",
    "ALTER TABLE paperlens_retrieval.chunk_contents ALTER COLUMN text DROP NOT NULL",
])
def test_reject_schema_drift(engine, change):
    with engine.connect() as conn:
        conn.exec_driver_sql(change)
        with pytest.raises(SchemaError):
            inspect_retrieval(conn)
        conn.rollback()
        assert inspect_retrieval(conn) == REVISION


def test_concurrent_retry_and_conflict(store, engine):
    user = uid()
    s = scope(user)
    rows = [chunk("cedar cedar"), chunk("growth")]
    vectors = [[0.1, 0.2], [0.3, 0.4]]

    def submit(_):
        return store.write_batch(user, s, rows, model="demo", vectors=vectors)

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sorted(pool.map(submit, range(4))) == [False, False, False, True]
    with pytest.raises(ValueError):
        store.write_batch(user, s, [dict(rows[0], text="替换"), rows[1]], model="demo", vectors=vectors)
    with pytest.raises(ValueError):
        store.write_batch(user, s, rows, model="demo", vectors=vectors[::-1])
    with pytest.raises(ValueError):
        store.write_batch(user, s, rows[:1], model="demo", vectors=vectors[:1])
    assert store.contents(user, [s], [rows[0]["chunk_id"]])[0]["text"] == "cedar cedar"
    with engine.connect() as conn:
        assert conn.scalar(sa.select(BM25Posting.tf).where(
            BM25Posting.user_id == user, BM25Posting.term == "cedar"
        )) == 2


def test_rollback_after_body_and_first_postings(store, engine):
    user = uid()
    s = scope(user)
    rows = [chunk(" ".join(f"word{n}" for n in range(3010)))]
    inserts = []

    def interrupt(conn, cursor, sql, params, context, many):
        if sql.startswith("INSERT INTO paperlens_retrieval.bm25_postings"):
            inserts.append(True)
            if len(inserts) == 2:
                raise RuntimeError("第二批写入中断")

    sa.event.listen(engine, "before_cursor_execute", interrupt)
    try:
        with pytest.raises(RuntimeError, match="中断"):
            store.write_batch(user, s, rows)
    finally:
        sa.event.remove(engine, "before_cursor_execute", interrupt)
    with engine.connect() as conn:
        for table in (ChunkContent, BM25Posting):
            assert conn.scalar(sa.select(sa.func.count()).select_from(table).where(table.user_id == user)) == 0
    assert store.write_batch(user, s, rows)
    assert store.sparse(user, [s], "word3009")


def test_scope_isolation_cascade_and_database_constraints(store, engine):
    alice, bob = uid(), uid()
    s = scope(alice)
    other = scope(bob)
    new = Scope(alice, s.paper_id, uid())
    rows = [chunk("cedar " + label) for label in ("old", "new", "other")]
    for batch, item in zip([s, new, other], rows, strict=True):
        store.write_batch(batch.user_id, batch, [item], model="demo", vectors=[[1.0, 0.0]])
    with pytest.raises(PermissionError):
        store.sparse(alice, [s, other], "cedar")
    with pytest.raises(PermissionError):
        store.write_batch(alice, other, rows)
    with pytest.raises(PermissionError):
        store.delete_batch(alice, other)
    with pytest.raises(ValueError):
        store.dense(alice, [s, new], "demo", [1, 0])
    forged = Scope(alice, other.paper_id, other.ingestion_id)
    assert store.sparse(alice, [forged], "cedar") == []
    assert store.dense(alice, [forged], "demo", [1, 0]).hits == []
    assert store.delete_batch(alice, forged) == 0
    assert store.sparse(alice, [Scope(alice, new.paper_id, other.ingestion_id)], "cedar") == []
    with pytest.raises(LookupError):
        store.contents(alice, [new], [rows[1]["chunk_id"], rows[2]["chunk_id"]])
    with pytest.raises(LookupError):
        store.contents(alice, [new], [rows[0]["chunk_id"]])
    with pytest.raises(sa.exc.IntegrityError), engine.begin() as conn:
        conn.execute(sa.insert(BM25Posting).values(user_id=bob, paper_id=s.paper_id,
                     ingestion_id=s.ingestion_id, chunk_id=rows[0]["chunk_id"], term="bad", tf=1))
    for update in (dict(embedding_dim=3), dict(embedding_model=None), dict(embedding=[0.0, 0.0])):
        with pytest.raises(sa.exc.IntegrityError), engine.begin() as conn:
            conn.execute(sa.update(ChunkContent).where(ChunkContent.user_id == alice).values(**update))
    assert store.delete_batch(alice, s) == 1
    assert store.delete_batch(alice, s) == 0
    assert store.sparse(alice, [new], "cedar")[0]["chunk_id"] == rows[1]["chunk_id"]
    assert store.sparse(bob, [other], "cedar")[0]["chunk_id"] == rows[2]["chunk_id"]
    with engine.connect() as conn:
        assert not conn.scalar(sa.select(BM25Posting.term).where(BM25Posting.ingestion_id == s.ingestion_id))


def test_compare_original_bm25(store, tmp_path):
    user = uid()
    a, b = scope(user), scope(user)
    left = [chunk("Qwen-3 time time 条件互信息 0.25", "method"), chunk("time 研究结果"),
            chunk("与查询无关的句子"), chunk("..."), chunk("time 研究结果")]
    right = [chunk("Time shift 条件互信息", "method"), chunk("RESULT 0.25"), chunk("其它")]
    store.write_batch(user, a, left)
    store.write_batch(user, b, right)
    assert store.sparse(user, [], "time") == []
    zero = scope(user)
    store.write_batch(user, zero, [chunk("...")])
    assert store.sparse(user, [zero], "time") == []
    assert store.sparse(user, [a], "!!!") == []
    for batches, rows in [([a], left), ([a, b], left + right)]:
        build_bm25(tmp_path, a, rows)
        for section in (None, "body", "method"):
            ids = {r["chunk_id"] for r in rows if section is None or r["section_type"] == section}
            for question in ["time TIME 0.25", "条件互信息", "Qwen-3 研究结果", "zero-match"]:
                ref = sparse_search(tmp_path, a, question, ids)
                hits = store.sparse(user, batches, question, section=section)
                assert [r["chunk_id"] for r in hits] == [r["chunk_id"] for r in ref]
                assert [r["bm25_score"] for r in hits] == pytest.approx(
                    [r["bm25_score"] for r in ref], rel=1e-12, abs=1e-12
                )
    order = [right[0]["chunk_id"], left[-1]["chunk_id"]]
    assert [row["chunk_id"] for row in store.contents(user, [a, b], order)] == order


def test_vector_validation_and_exact_reference(store):
    owner = uid()
    a, b, c = scope(owner), scope(owner), scope(owner)
    rows = [chunk("first"), chunk("second", "method"), chunk("third")]
    for bad in ([[1, 2]], [[1, 0], [2, 1], [0, 0]], [[1, 0], [1, 2], [1, 2, 3]],
                [[1, math.nan]] * 3, [[math.inf, 1]] * 3, [[0, 1e-100]] * 3):
        with pytest.raises(ValueError):
            store.write_batch(owner, a, rows, model="demo", vectors=bad)
    vectors = [[1.0, 0.0], [0.0, 0.5], [-0.8, 0.4]]
    store.write_batch(owner, a, rows, model="demo", vectors=vectors)
    store.write_batch(owner, b, [chunk("other model")], model="other", vectors=[[1.0, 0.0]])
    store.write_batch(owner, c, [chunk("other dimension")], model="demo", vectors=[[1.0, 0.0, 0.0]])
    probe = [0.4, 0.9]
    with pytest.raises(ValueError):
        store.dense(owner, [a], "demo", [0.0, 0.0])
    exact = store.dense(owner, [a, b, c], "demo", probe, library=True)
    assert exact.strategy == "exact" and exact.fallback == "no_matching_index"
    baseline = sorted([(cosine_similarity(v, probe), row["chunk_id"])
                       for v, row in zip(vectors, rows, strict=True)], reverse=True)
    assert [item["chunk_id"] for item in exact.hits] == [cid for _, cid in baseline]
    assert [item["dense_score"] for item in exact.hits] == pytest.approx([score for score, _ in baseline], abs=1e-6)
    assert len(store.dense(owner, [a], "demo", probe, section="method").hits) == 1


def _plan(conn, query):
    # 仅对测试自产参数执行 EXPLAIN，不接收外部 SQL。
    compiled = query.compile(conn, compile_kwargs={"literal_binds": True})
    root = conn.exec_driver_sql("EXPLAIN (ANALYZE, FORMAT JSON) " + str(compiled)).scalar()[0]["Plan"]

    def flatten(node):
        yield node.get("Index Name", node["Node Type"])
        for child in node.get("Plans", []):
            yield from flatten(child)

    return list(flatten(root))


def test_real_hnsw_plan_and_exact_plan(engine, store):
    user = uid()
    a, b = scope(user), scope(user)
    # 生成 3000 个分散在单位圆上的 1024 维合成向量，避免把检索计划验收误作模型效果测试。
    with engine.begin() as conn:
        for i, s in enumerate([a, b]):
            conn.execute(sa.text("""
                INSERT INTO paperlens_retrieval.chunk_contents
                    (chunk_id,user_id,paper_id,ingestion_id,section_type,text,token_count,
                     embedding_model,embedding_dim,embedding)
                SELECT gen_random_uuid(), :owner, :paper, :batch, 'body', '...', 0, :model, 1024,
                       (ARRAY[cos(n/500.0),sin(n/500.0)] || array_fill(0.0::float8, ARRAY[1022]))::vector
                FROM generate_series(:first, :last, 2) AS n
            """), dict(owner=user, paper=s.paper_id, batch=s.ingestion_id, model=HNSW_MODEL, first=i, last=i+2998))
        conn.exec_driver_sql("ANALYZE paperlens_retrieval.chunk_contents")
    vector = [1.0, 0.00245] + [0.0]*1022
    with engine.begin() as conn:
        conn.exec_driver_sql("SET LOCAL hnsw.ef_search = 100")
        conn.exec_driver_sql("SET LOCAL hnsw.iterative_scan = strict_order")
        exact = _plan(conn, _dense_query(_range(user, [a]), HNSW_MODEL, vector, 10, False))
        approx = _plan(conn, _dense_query(_range(user, [a, b]), HNSW_MODEL, vector, 10, True))
        print("单篇计划", exact, "全库计划", approx)
        assert HNSW_INDEX not in exact
        assert HNSW_INDEX in approx
    first = store.dense(user, [a], HNSW_MODEL, vector, library=True, limit=10)
    assert first.strategy == "exact"
    both = store.dense(user, [a, b], HNSW_MODEL, vector, library=True, limit=10)
    assert both.strategy == "hnsw_preferred"
    assert len(both.hits) == 10
    assert len(store.contents(user, [a, b], [x["chunk_id"] for x in both.hits])) == 10


def test_candidate_shortage_falls_back_with_original_scope(store, monkeypatch):
    # 主动模拟近似候选只有 1 条，验证补足时仍限制账号、章节和指定论文。
    from app.rag import retrieval_store

    user = uid()
    a, b, out = scope(user), scope(user), scope(user)
    vector = [1.0] + [0.0]*1023
    for s in (a, b, out):
        store.write_batch(user, s, [chunk("visible"), chunk("hidden", "method")],
                          model=HNSW_MODEL, vectors=[vector, vector])

    def short(where, model, probe, limit, approximate):
        return _dense_query(where, model, probe, 1 if approximate else limit, approximate)

    monkeypatch.setattr(retrieval_store, "_dense_query", short)
    result = store.dense(user, [a, b], HNSW_MODEL, vector, library=True, section="body")
    assert result.strategy == "exact" and result.fallback == "insufficient_candidates"
    found = store.contents(user, [a, b], [hit["chunk_id"] for hit in result.hits])
    assert {item["paper_id"] for item in found} == {a.paper_id, b.paper_id}
    assert [item["text"] for item in found] == ["visible", "visible"]


def test_stop_postgres_then_login_and_read_history(tmp_path, monkeypatch):
    monkeypatch.setattr(provider, "post_message", lambda *_: {"content": "cedar 示例答案 [1]"})

    async def scenario():
        with temporary_postgres() as pg:
            assert prepare_retrieval(pg) == REVISION
            async with running(tmp_path) as (_, client):
                _, _, path, data = await setup(client)
                await done(client, await send(client, path, data))
                assert (await client.post("/auth/logout")).status_code == 204
            port = os.environ["PAPERLENS_PG_PORT"]
        # 确认数据库已经停掉，再以同一工作台数据重新登录、打开历史。
        monkeypatch.setenv("PAPERLENS_PG_PORT", port)
        monkeypatch.setenv("PAPERLENS_PG_PASSWORD", "only-offline-test")
        with pytest.raises(sa.exc.OperationalError):
            with pg.connect():
                pytest.fail("测试数据库应已离线")
        pg.dispose()
        async with running(tmp_path) as (_, client):
            assert (await client.post("/auth/login", json=LOGIN)).status_code == 200
            papers = await client.get("/papers")
            assert papers.status_code == 503 and papers.json()["detail"]["code"] == "paper_store_unavailable"
            task = await client.post(path + "/runs", json={**data, "request_id": "offline"})
            assert task.status_code == 503 and task.json()["detail"]["code"] == "paper_store_unavailable"
            history = await client.get(path + "/messages")
            assert history.status_code == 200
            assert "cedar 示例答案" in history.text

    asyncio.run(scenario())
