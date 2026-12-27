"""独立对话执行进程。只读指定队列，回到 Agent 库领取执行权，提交后再确认消息。"""

import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from time import monotonic
from uuid import UUID, uuid4

from app.files.offline import role_lock
from .lease import LostLease, require
from .streams import GROUP, STREAM, RESEARCH_GROUP, RESEARCH_STREAM, QUARANTINE, connect, enabled, ensure_group, envelope

logger = logging.getLogger(__name__)


def valid(data, kind="qa"):
    try:
        task, dispatch = data["task_id"], data["dispatch_id"]
        return (str(UUID(task)) == task and str(UUID(dispatch)) == dispatch
                and data == envelope(dispatch, task, kind))
    except (ValueError, KeyError, AttributeError, TypeError):
        return False


class Worker:
    kind, stream, group, limit = "qa", STREAM, GROUP, 3

    def __init__(self, chat):
        self.chat = chat
        self.store = chat.store
        self.queue = self.store.queue
        self.client = connect()
        self.consumer = self.kind + "-" + str(uuid4())
        self.jobs = set()
        self.cursor = "0-0"

    def closed(self, data):
        with self.store.db.connection() as db:
            return not db.execute("""SELECT 1 FROM task_outbox WHERE task_kind=?
                 AND dispatch_id=? AND task_id=? AND closed_at IS NULL""",
                 (data["kind"], data["dispatch_id"], data["task_id"])).fetchone()

    def remaining(self, lease):
        with self.store.db.connection() as db:
            row = require(db, lease, self.store.now())
            return (datetime.fromisoformat(row["execution_deadline"]) - self.store.clock()).total_seconds()

    async def heartbeat(self, lease):
        while True:
            await asyncio.sleep(15)
            if not await asyncio.to_thread(self.queue.renew, lease):
                return

    async def execute(self, lease):
        seconds = await asyncio.to_thread(self.remaining, lease)
        await self.chat.execute(lease.owner, lease.task_id, lease=lease, remaining=seconds)

    async def handle(self, message_id, data):
        kind = data.get("kind")
        allowed = (self.kind, "switch_summary") if self.kind == "agent" else (self.kind,)
        if kind not in allowed or not valid(data, kind):
            # 隔离记录只留原因和流序号，禁止把未知报文复制到日志或其他队列。
            await self.client.xadd(QUARANTINE if self.kind == "qa" else self.stream+":invalid", {"id":message_id, "reason":"format"}, maxlen=1000)
            await self.client.xack(self.stream, self.group, message_id)
            return
        lease = await asyncio.to_thread(self.queue.claim, data["dispatch_id"], kind, data["task_id"])
        if lease:
            pulse = asyncio.create_task(self.heartbeat(lease))
            try:
                await self.execute(lease)
            except LostLease:
                # 过期时由调度器核实，旧执行者不能替接管者确认消息。
                return
            finally:
                pulse.cancel()
                await asyncio.gather(pulse, return_exceptions=True)
        if await asyncio.to_thread(self.closed, data):
            await self.client.xack(self.stream, self.group, message_id)

    async def guarded(self, ident, data):
        try:
            await self.handle(ident, data)
        except Exception as exc:
            logger.warning("message_pending kind=%s type=%s", self.kind, type(exc).__name__)

    async def pending(self, limit):
        reply = await self.client.xautoclaim(self.stream, self.group, self.consumer, min_idle_time=30000,
                                             start_id=self.cursor, count=limit)
        self.cursor = reply[0]
        return reply[1]

    async def run(self):
        ready = False
        next_check = 0
        try:
            while True:
                if len(self.jobs) >= self.limit:
                    await asyncio.wait(tuple(self.jobs), return_when=asyncio.FIRST_COMPLETED)
                    continue
                try:
                    if not ready:
                        await ensure_group(self.client, self.stream, self.group)
                        ready = True
                        next_check = 0
                    free = self.limit - len(self.jobs)
                    batch = []
                    if monotonic() >= next_check:
                        batch = await self.pending(free)
                        next_check = monotonic() + (30 if self.cursor == "0-0" else 0)
                    if not batch:
                        messages = await self.client.xreadgroup(self.group, self.consumer, {self.stream:">"},
                                                                count=free, block=1000)
                        batch = messages[0][1] if messages else []
                    for ident, data in batch:
                        task = asyncio.create_task(self.guarded(ident, data))
                        self.jobs.add(task)
                        task.add_done_callback(self.jobs.discard)
                except Exception as exc:
                    logger.warning("worker_retry kind=%s type=%s", self.kind, type(exc).__name__)
                    ready = False
                    await asyncio.sleep(2)
        finally:
            for task in self.jobs:
                task.cancel()
            await asyncio.gather(*self.jobs, return_exceptions=True)
            await self.client.aclose()


class ResearchWorker(Worker):
    """研究任务与模型切换共享两个执行名额，旧模型摘要不进入主助手循环。"""
    kind, stream, group, limit = "agent", RESEARCH_STREAM, RESEARCH_GROUP, 2

    async def execute(self, lease):
        if lease.kind == "switch_summary":
            from app.chat.model_switches import SwitchService
            await SwitchService(self.chat).execute(lease)
        else:
            await super().execute(lease)


async def serve(chat):
    # Worker 不运行 FastAPI 的启动恢复逻辑。
    with role_lock(chat.store.db.path, "agent"):
        catalog = chat.rag.service.store.db
        chat.store.db.check_version()
        catalog.check_version()
        with ThreadPoolExecutor(max_workers=10, thread_name_prefix="chat") as pool:
            asyncio.get_running_loop().set_default_executor(pool)
            try:
                print("PaperLens QA + Research Worker · Redis Streams", flush=True)
                async with asyncio.TaskGroup() as group:
                    group.create_task(Worker(chat).run())
                    group.create_task(ResearchWorker(chat).run())
            finally:
                pool.shutdown(wait=True)
                chat.rag.service.close()
                catalog.close()
                chat.store.db.close()


if __name__ == "__main__":
    if not enabled():
        raise SystemExit("请先设置 PAPERLENS_QA_QUEUE=redis")
    from app.main import app
    try:
        from app.db.graph_checkpoints import run_async
        run_async(serve(app.state.chat))
    except KeyboardInterrupt:
        pass
