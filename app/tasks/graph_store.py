"""正式 Run 的图存储。先保存控制快照，再在租约保护下登记可信位置。"""
import asyncio
import json
from contextlib import asynccontextmanager

from langgraph.checkpoint.base import ERROR
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg import Error as PostgresError

from app.db.graph_checkpoints import graph_checkpoints
from app import observability as obs
from app.db.migrations import SchemaError
from app.db.postgres import retrieval_url
from app.llm.provider import ProviderError
from app.tasks.lease import LostLease


class RunSaver(AsyncPostgresSaver):
    """仅允许本次租约对应的线程。未登记的孤立快照不能自动成为下一次执行的输入。"""

    def __init__(self, conn, store, lease):
        super().__init__(conn)
        self.store = store
        self.lease = lease

    def check_thread(self, config):
        if config["configurable"]["thread_id"] != self.lease.task_id:
            raise LostLease()

    def check_active(self):
        with self.store.db.connection() as db:
            self.store.queue.check(db, self.lease, self.store.now())

    def register(self, cursor):
        with self.store.db.connection(write=True) as db:
            task = self.store.queue.check(db, self.lease, self.store.now())
            checkpoint = json.loads(task["checkpoint_json"] or "{}")
            checkpoint["graph_cursor"] = cursor
            db.execute("UPDATE runs SET checkpoint_json=? WHERE run_id=?",
                       (json.dumps(checkpoint,ensure_ascii=False),self.lease.task_id))

    async def aput(self, config, checkpoint, metadata, new_versions):
        self.check_thread(config)
        saved = await super().aput(config, checkpoint, dict(metadata, run_epoch=self.lease.epoch), new_versions)
        # 子图作用域单独保存，不能覆盖外层定位。接管依据始终是业务库指向的外层快照。
        if not saved["configurable"].get("checkpoint_ns"):
            await asyncio.to_thread(self.register, {"id":saved["configurable"]["checkpoint_id"],
                                                    "epoch":self.lease.epoch})
        return saved

    async def aput_writes(self, config, writes, task_id, task_path=""):
        self.check_thread(config)
        # 异常原文可能带服务商响应或用户材料，不保存到错误通道。
        clean = [(k, "node_failed" if k == ERROR else value) for k,value in writes]
        await super().aput_writes(config, clean, task_id, task_path)

    async def aget_tuple(self, config):
        self.check_thread(config)
        if not config["configurable"].get("checkpoint_id"):
            return None
        return await super().aget_tuple(config)

    async def previous(self, cursor):
        if not cursor:
            return None
        if not (isinstance(cursor,dict) and isinstance(cursor.get("epoch"),int)
                and 0 < cursor["epoch"] < self.lease.epoch and cursor.get("id")):
            raise ProviderError("graph_conflict")
        snapshot = await self.aget_tuple({"configurable":{
            "thread_id":self.lease.task_id, "checkpoint_ns":"", "checkpoint_id":cursor["id"]}})
        if not snapshot or snapshot.metadata.get("run_epoch") != cursor["epoch"]:
            raise ProviderError("graph_conflict")
        values = snapshot.checkpoint["channel_values"]
        return {"version":values.get("version",0), "epoch":cursor["epoch"]}


@asynccontextmanager
async def run_saver(service, job):
    lease = job["lease"]
    def factory(conn):
        return RunSaver(conn, service.store, lease)

    try:
        async with graph_checkpoints(retrieval_url(), factory=factory) as saver:
            await saver.conn.execute("SELECT pg_advisory_lock_shared(hashtextextended(%s, 0))",
                                     ("paperlens-run:"+lease.task_id,))
            await asyncio.to_thread(saver.check_active)
            cursor = json.loads(job.get("checkpoint_json") or "{}").get("graph_cursor")
            if cursor:
                with obs.observe("recovery","checkpoint"):
                    previous = await saver.previous(cursor)
                    obs.mark(**previous)
                    await asyncio.to_thread(service._step,job,"已核对上次图进度，复核任务与成果",
                                            "graph.reconciled", **previous)
            yield saver
    except (PostgresError, SchemaError) as exc:
        raise ProviderError("graph_unavailable") from exc
