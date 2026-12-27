"""SQLite 中的向量任务状态机。一次领取只属于一个执行者，等待服务时不占用数据库事务。"""

from dataclasses import dataclass
from datetime import timedelta
from uuid import uuid4

import httpx
import sqlalchemy as sa
from sqlalchemy import and_, or_, select, update

from app.accounts.auth import stamp, utcnow
from app.tasks.lease import Lease, close, require
from ..db.models.catalog import CatalogDispatch, Ingestion as Batch, Paper
from ..db.migrations import SchemaError
from .store import PaperStore, Scope, missing

DELAYS = (30, 120, 300, 900, 1800)


@dataclass(frozen=True)
class Job:
    scope: Scope
    model: str
    token: str
    lease: Lease | None = None


def transient(error: Exception) -> bool:
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code in (408, 425, 429) or error.response.status_code >= 500
    return isinstance(error, (httpx.TransportError, TimeoutError, ConnectionError, sa.exc.OperationalError,
                              sa.exc.TimeoutError, SchemaError))


def _local():
    return ~select(CatalogDispatch.dispatch_id).where(
        CatalogDispatch.task_kind == "embed", CatalogDispatch.task_id == Batch.ingestion_id,
        CatalogDispatch.closed_at.is_(None)).exists()


def _eligible(managed=False):
    return and_(True if managed else _local(), Batch.paper_id == Paper.paper_id, Batch.status == "ready", Paper.status == "ready",
                or_(Paper.active_ingestion_id == Batch.ingestion_id, Paper.pending_ingestion_id == Batch.ingestion_id))


class EmbeddingJobs:
    def __init__(self, store: PaperStore, clock=utcnow):
        self.store, self.clock = store, clock

    def recover(self):
        """单进程启动时回收中断的领取。下一次执行先检查 PG 是否已经提交。"""
        with self.store.db.session(write=True) as db:
            db.execute(update(Batch).where(_local(), Batch.embedding_status == "processing").values(
                embedding_status="pending", embedding_claim=None, embedding_updated_at=stamp(self.clock())
            ))

    @staticmethod
    def _query(now):
        due = or_(Batch.embedding_status == "pending", and_(Batch.embedding_status == "failed",
                  Batch.embedding_next_retry_at <= now))
        return (select(Batch, Paper.user_id).join(Paper, _eligible()).where(due)
                 .order_by(Batch.embedding_updated_at, Batch.ingestion_id).limit(1))

    def due(self):
        with self.store.db.session() as db:
            return db.execute(self._query(stamp(self.clock()))).first() is not None

    def claim(self) -> Job | None:
        # 空闲轮询只读。真正领取前在 BEGIN IMMEDIATE 内再次检查。
        now = stamp(self.clock())
        query = self._query(now)
        with self.store.db.session(write=True) as db:
            result = db.execute(query).first()
            if not result:
                return None
            row, owner = result
            if row.embedding_status == "failed":
                row.embedding_retry_count += 1
            row.embedding_status, row.embedding_claim = "processing", str(uuid4())
            row.embedding_next_retry_at, row.embedding_updated_at = None, now
            row.embedding_error = None
            return Job(Scope(owner, row.paper_id, row.ingestion_id), row.target_embedding_model, row.embedding_claim)

    @staticmethod
    def _current(job):
        return (select(Batch).join(Paper, _eligible(job.lease is not None)).where(
            Paper.user_id == job.scope.user_id, Batch.paper_id == job.scope.paper_id,
            Batch.ingestion_id == job.scope.ingestion_id, Batch.target_embedding_model == job.model,
            Batch.embedding_claim == job.token, Batch.embedding_status == "processing"))

    def valid(self, job: Job) -> bool:
        with self.store.db.session() as db:
            if job.lease:
                self.store.guard(db, job.scope, job.lease, "embed")
            return db.scalar(self._current(job)) is not None

    def settle(self, job: Job, *, dimension: int | None = None, error: Exception | None = None) -> bool:
        if (dimension is None) == (error is None):
            raise ValueError("需要提供向量维度或失败原因")
        with self.store.db.session(write=True) as db:
            if job.lease:
                self.store.guard(db, job.scope, job.lease, "embed")
            row = db.scalar(self._current(job))
            if row is None:
                return False
            now = self.clock()
            row.embedding_claim = None
            row.embedding_updated_at = stamp(now)
            if error is None:
                row.embedding_status, row.embedding_model, row.embedding_dim = "ready", job.model, dimension
                row.embedding_error, row.embedding_next_retry_at = None, None
            else:
                row.embedding_status = "failed"
                temporary = transient(error)
                retry = temporary and row.embedding_retry_count < len(DELAYS)
                row.embedding_next_retry_at = (stamp(now + timedelta(seconds=DELAYS[row.embedding_retry_count]))
                                               if retry else None)
                if retry:
                    row.embedding_error = "向量服务暂时不可用，稍后自动重试。"
                elif temporary:
                    row.embedding_error = "自动重试已用尽，可手动重试。"
                else:
                    row.embedding_error = "向量补全失败，请检查模型配置、维度和切片完整性。"
            if job.lease:
                raw = self.store.raw(db)
                require(raw, job.lease, stamp(self.clock()))
                close(raw, job.lease.dispatch_id, stamp(now))
                if row.embedding_next_retry_at:
                    self.store.dispatch_embedding(raw, job.scope, row.embedding_next_retry_at)
            return True

    def retry(self, scope: Scope, model: str | None):
        with self.store.db.session(write=True) as db:
            row = db.scalar(select(Batch).join(Paper, _eligible(self.store.managed)).where(
                Paper.user_id == scope.user_id, Batch.paper_id == scope.paper_id,
                Batch.ingestion_id == scope.ingestion_id))
            if row is None:
                raise missing()
            if db.get(Paper, scope.paper_id).switch_mode == "keyword":
                raise ValueError("请等版本切换完成后再重试。")
            if not model or row.target_embedding_model not in (None, model):
                raise ValueError("请配置原嵌入模型，或重新入库。")
            if row.embedding_status in ("processing", "pending", "ready"):
                return
            row.target_embedding_model, row.embedding_status = model, "pending"
            row.embedding_error = row.embedding_next_retry_at = None
            row.embedding_retry_count, row.embedding_updated_at = 0, stamp(self.clock())
            if self.store.managed:
                raw = self.store.raw(db)
                self.store.dispatch_embedding(raw, scope)
                raw.execute("""UPDATE task_outbox SET available_at=? WHERE task_kind='embed'
                             AND task_id=? AND closed_at IS NULL""", (stamp(self.clock()), scope.ingestion_id))
