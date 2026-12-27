"""6F PostgreSQL 联调。只用一次性容器和随机密码，复跑独立版的同一组恢复用例。"""

import asyncio
import sys
import unittest
from uuid import uuid4

from sqlalchemy import inspect

from app.db.graph_checkpoints import SCHEMA, TABLES, graph_checkpoints, prepare_graph_checkpoints
from app.db.migrations import SchemaError
from app.db.postgres import REVISION, inspect_retrieval, prepare_retrieval
from tests import phase6_langgraph
from tests.pg_fixture import temporary_postgres


async def initialize(url):
    try:
        async with graph_checkpoints(url):
            raise AssertionError("未初始化时不应创建或使用其他 schema")
    except SchemaError:
        pass
    # 模拟两个启动者，连接级互斥应保证 setup 只应用一次迁移。
    await asyncio.gather(prepare_graph_checkpoints(url), prepare_graph_checkpoints(url))


class PostgresRecoveryTests(phase6_langgraph.GraphRecoveryTests):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.engine = cls.enterClassContext(temporary_postgres())
        prepare_retrieval(cls.engine)
        cls.public_before = set(inspect(cls.engine).get_table_names(schema="public"))

        asyncio.run(initialize(cls.engine.url))

    def setUp(self):
        super().setUp()
        self.prefix = uuid4().hex

    def checkpointer(self):
        return graph_checkpoints(self.engine.url)

    def thread_id(self, rid):
        # 所有测试共用一套临时数据库，模拟每个 Run 有独立的服务端 ID。
        return f"{self.prefix}-{rid}"

    async def test_graph_schema_separate_from_retrieval(self):
        def verify():
            inspector = inspect(self.engine)
            self.assertEqual(set(inspector.get_table_names(schema=SCHEMA)), TABLES)
            self.assertEqual(set(inspector.get_table_names(schema="public")), self.public_before)
            self.assertFalse(TABLES.intersection(inspector.get_table_names(schema="paperlens_retrieval")))
            with self.engine.connect() as conn:
                self.assertEqual(inspect_retrieval(conn), REVISION)

        await asyncio.to_thread(verify)

    async def test_parallel_runs_and_thread_cleanup(self):
        await asyncio.gather(self.invoke("a", {"task": "qa"}), self.invoke("b", {"task": "presentation"}))
        a, b = ({"configurable": {"thread_id": self.thread_id(key)}} for key in ("a", "b"))
        async with self.checkpointer() as saver:
            self.assertEqual((await saver.aget(a))["channel_values"]["result"], "answer-1")
            self.assertEqual((await saver.aget(b))["channel_values"]["result"], "outline-1")
            await saver.adelete_thread(self.thread_id("a"))
        async with self.checkpointer() as saver:
            self.assertIsNone(await saver.aget(a))
            self.assertEqual((await saver.aget(b))["channel_values"]["result"], "outline-1")


if __name__ == "__main__":
    # 只在本独立测试进程里给 psycopg 选择 Windows 兼容事件循环。
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    unittest.main(verbosity=2)
