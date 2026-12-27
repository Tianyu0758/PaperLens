"""LangGraph 的正式检查点适配器。显式初始化专用 schema，运行时只打开 PostgreSQL。

使用检索引擎的 URL 另开异步连接，不修改检索池的 search_path，也不读写业务 SQLite。
"""

import asyncio
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from sqlalchemy.engine import URL

from .migrations import SchemaError

if TYPE_CHECKING:
    from psycopg import AsyncConnection

SCHEMA = "paperlens_graph"
TABLES = frozenset({"checkpoint_migrations", "checkpoints", "checkpoint_blobs", "checkpoint_writes"})


def run_async(coro):
    """只为 PostgreSQL 异步入口选用兼容 psycopg 的循环，不修改全局策略。"""
    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        return runner.run(coro)


async def _connect(url: URL) -> "AsyncConnection":
    from psycopg import AsyncConnection
    from psycopg.rows import dict_row

    if url.get_backend_name() != "postgresql" or not (url.host and url.database and url.username):
        raise SchemaError("图检查点需要完整的项目 PostgreSQL 连接配置。")
    return await AsyncConnection.connect(
        host=url.host, port=url.port, dbname=url.database, user=url.username, password=url.password,
        application_name="paperlens-graph", connect_timeout=4, autocommit=True, row_factory=dict_row,
        options=f"-c search_path={SCHEMA} -c lock_timeout=5000 -c statement_timeout=60000",
    )


async def _check_schema(conn, saver, *, initializing=False):
    row = await (await conn.execute("SELECT current_schema() AS name")).fetchone()
    if row["name"] != SCHEMA:
        raise SchemaError("未找到可用的 paperlens_graph，请先初始化图检查点。")
    tables = await (await conn.execute(
        "SELECT tablename FROM pg_catalog.pg_tables WHERE schemaname = %s", (SCHEMA,)
    )).fetchall()
    names = {row["tablename"] for row in tables}
    if initializing and not names:
        return
    if "checkpoint_migrations" not in names or not names <= TABLES:
        raise SchemaError("图检查点表结构无法识别，已停止自动接管。")
    versions = await (await conn.execute("SELECT v FROM checkpoint_migrations ORDER BY v")).fetchall()
    if [row["v"] for row in versions] != list(range(len(versions))) or len(versions) > len(saver.MIGRATIONS):
        raise SchemaError("图检查点迁移记录不兼容。")
    if not initializing and (names != TABLES or len(versions) != len(saver.MIGRATIONS)):
        raise SchemaError("图检查点未完成初始化，请检查迁移记录。")


async def _acquire_setup_lock(conn) -> None:
    # 阻塞式排队会持有事务快照，可能与 setup 内的并发建索引互相等待。
    # 在 autocommit 下每次尝试都结束事务，等待期间只占用连接。
    deadline = asyncio.get_running_loop().time() + 60
    while True:
        cursor = await conn.execute(
            "SELECT pg_try_advisory_lock(hashtextextended('paperlens-graph-ddl', 0)) AS locked"
        )
        if (await cursor.fetchone())["locked"]:
            return
        if asyncio.get_running_loop().time() >= deadline:
            raise SchemaError("等待其他进程初始化图检查点超时。")
        await asyncio.sleep(0.1)


async def prepare_graph_checkpoints(url: URL) -> None:
    """仅部署时调用。setup 包含并发建索引，使用会话级锁，断开专用连接即释放。"""
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

    async with await _connect(url) as conn:
        await _acquire_setup_lock(conn)
        await conn.execute("CREATE SCHEMA IF NOT EXISTS paperlens_graph")
        saver = AsyncPostgresSaver(conn)
        await _check_schema(conn, saver, initializing=True)
        await saver.setup()
        await _check_schema(conn, saver)


@asynccontextmanager
async def graph_checkpoints(url: URL, *, factory=None):
    """每个执行上下文独立连接。缺表或断库时上抛，避免不同环境各自保存同一 Run。"""
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

    async with await _connect(url) as conn:
        saver = (factory or AsyncPostgresSaver)(conn)
        await _check_schema(conn, saver)
        yield saver


async def purge_threads(url: URL, run_ids):
    """永久清理已核对归属的会话。等待该线程的写入连接退出，失败留给回收站重试。"""
    async with graph_checkpoints(url) as saver:
        for rid in run_ids:
            async with saver.conn.transaction():
                await saver.conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ("paperlens-run:"+rid,))
                await saver.adelete_thread(rid)
