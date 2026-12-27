"""独立 RAG 进程。两个解析槽和一个补向量槽共用现有校验、落盘和候选版本切换逻辑。"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

from app.files.offline import role_lock
from app.rag.embedding_jobs import Job
from app.rag.store import Scope
from .streams import connect, enabled
from .worker import Worker


class RagWorker(Worker):
    def __init__(self, chat, kind):
        self.kind = kind
        self.stream, self.group = f"paperlens:{kind}:v1", f"paperlens-{kind}"
        self.limit = 2 if kind == "ingest" else 1
        self.papers = chat.rag.service
        self.store = self.papers.store
        self.queue = self.store.queue
        self.client = connect()
        self.consumer = f"{kind}-{uuid4()}"
        self.jobs = set()
        self.cursor = "0-0"

    async def execute(self, lease):
        await asyncio.to_thread(self.process, lease)

    def process(self, lease):
        with self.store.db.connection() as db:
            row = self.queue.check(db, lease, self.store.now())
            scope = Scope(lease.owner, row["paper_id"], lease.task_id)
        flow = self.papers.flow
        if self.kind == "ingest":
            if row["parser"] != self.papers.processor.parser:
                self.store.fail(scope, "解析器与上传时配置不一致，请核对后重新入库。", lease=lease)
                return
            # 可能已写入 PostgreSQL。保留清单和未关闭调度，到期核验后再提交目录。
            flow.process(scope, lease=lease)
        else:
            job = Job(scope, row["target_embedding_model"], lease.token, lease)
            flow.complete_embedding(job, self.papers.retrieval())


async def serve(chat):
    papers = chat.rag.service
    with role_lock(chat.store.db.path, "rag"):
        chat.store.db.check_version()
        papers.store.db.check_version()
        papers.busy = chat.store.busy
        papers.store.managed = True
        with ThreadPoolExecutor(max_workers=10, thread_name_prefix="rag") as pool:
            asyncio.get_running_loop().set_default_executor(pool)
            try:
                print("PaperLens RAG Worker · ingest / embed", flush=True)
                async with asyncio.TaskGroup() as group:
                    for kind in ("ingest", "embed"):
                        group.create_task(RagWorker(chat, kind).run())
            finally:
                pool.shutdown(wait=True)
                papers.close()
                papers.store.db.close()
                chat.store.db.close()


if __name__ == "__main__":
    if not enabled("PAPERLENS_RAG_QUEUE"):
        raise SystemExit("请先设置 PAPERLENS_RAG_QUEUE=redis")
    from app.main import app
    try:
        asyncio.run(serve(app.state.chat))
    except KeyboardInterrupt:
        pass
