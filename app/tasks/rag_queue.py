"""论文目录的两条独立流。原件落盘后才释放入库任务，恢复论文时补回尚未完成的向量任务。"""

from app.rag.store import Scope
from .scheduler import Scheduler
from .streams import connect


class RagScheduler(Scheduler):
    def __init__(self, chat, kind):
        self.kind = kind
        self.stream, self.group = f"paperlens:{kind}:v1", f"paperlens-{kind}"
        self.papers = chat.rag.service
        self.store = self.papers.store
        self.queue = self.store.queue
        self.last_owner = None
        self.client = connect()

    def reconcile_directory(self):
        # 接手旧本地任务、补回从回收站恢复的批次。正常入库时已在目录事务中登记。
        if self.kind == "ingest":
            for scope in self.store.unfinished():
                with self.store.db.connection(write=True) as db:
                    self.queue.enqueue(db, "ingest", scope.ingestion_id)
            return
        missing = """SELECT p.user_id,i.paper_id,i.ingestion_id,i.embedding_next_retry_at
            FROM ingestions i JOIN papers p USING(paper_id)
            WHERE p.status='ready' AND i.status='ready' AND
            i.ingestion_id IN (p.active_ingestion_id,p.pending_ingestion_id)
            AND (i.embedding_status='pending' OR (i.embedding_status='failed'
                 AND i.embedding_next_retry_at IS NOT NULL))
            AND NOT EXISTS (SELECT 1 FROM task_outbox o WHERE o.task_id=i.ingestion_id
                 AND o.task_kind='embed' AND o.closed_at IS NULL) LIMIT 100"""
        with self.store.db.connection() as db:
            if not db.execute(missing).fetchone():
                return
        with self.store.db.connection(write=True) as db:
            for owner, paper, batch, due in db.execute(missing).fetchall():
                self.store.dispatch_embedding(db, Scope(owner, paper, batch), due)

    def release(self, row):
        # 上传和发布原件持有同一账号锁。进程中断后不把半份文件交给解析器。
        scope = Scope(row["user_id"], row["paper_id"], row["task_id"])
        with self.store.space.lock(scope.user_id):
            path = self.store.paper_folder(scope) / "source.pdf"
            if not path.is_file() or path.resolve() != path:
                self.store.fail(scope, "原始 PDF 未保存，请重新上传。")
                return False
            with self.store.db.connection(write=True) as db:
                db.execute("""UPDATE ingestions SET stage='file_saved' WHERE ingestion_id=?
                              AND status='processing' AND stage='registered'""", (scope.ingestion_id,))
                return self.queue.unblock(db, row["dispatch_id"])

    def candidates(self):
        self.reconcile_directory()
        now = self.store.now()
        with self.store.db.connection() as db:
            rows = db.execute("""SELECT o.*,i.paper_id FROM task_outbox o
                    JOIN ingestions i ON i.ingestion_id=o.task_id JOIN papers p USING(paper_id)
                    WHERE o.task_kind=? AND o.closed_at IS NULL AND p.status<>'trashed'
                    ORDER BY o.available_at,o.rowid""", (self.kind,)).fetchall()
        owners = {}
        for row in rows:
            if row["lease_until"] and row["lease_until"] <= now:
                self.queue.recover(row["dispatch_id"], retry_safe=True)
                continue
            if row["claim_token"] or row["available_at"] > now:
                continue
            if row["delivery_state"] == "blocked" and not self.release(row):
                continue
            owners.setdefault(row["user_id"], []).append(row)
        if owners:
            self.papers.retrieval()  # 检索库离线时等待，不消耗模型重试次数。
        return self.ordered(owners)
