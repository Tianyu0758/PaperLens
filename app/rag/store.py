"""独立 RAG 库。由用户和论文共同确定归属，只有完成入库的活动批次能够被检索。"""

import hashlib
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import and_, case, func, insert, literal_column, select, tuple_, update
from sqlalchemy.orm import Session, aliased

from app.accounts.auth import stamp, utcnow
from app.files.paths import private
from app.db.database import Database
from app.tasks.lease import LostLease, close, require
from app.tasks.outbox import Outbox
from ..db.models.catalog import CatalogDispatch, Chunk, Ingestion, Paper


def _visible(owner: str):
    return and_(Paper.user_id == owner, Paper.status != "trashed")


def _public(owner: str):
    # 重建时同时展示最新批次的进度和仍可检索的旧批次。沿用 SQLite rowid 确定写入顺序。
    latest = aliased(Ingestion)
    latest_id = (
        select(Ingestion.ingestion_id).where(Ingestion.paper_id == Paper.paper_id)
        .order_by(literal_column("rowid").desc()).limit(1).correlate(Paper).scalar_subquery()
    )
    return (
        select(
            Paper.paper_id, Paper.title, Paper.status, Paper.uploaded_at, Paper.updated_at,
            Paper.active_ingestion_id, Paper.pending_ingestion_id, Paper.switch_mode,
            latest.ingestion_id.label("latest_ingestion_id"),
            latest.status.label("ingestion_status"), latest.error_message,
            latest.stage, latest.embedding_status, latest.embedding_retry_count, latest.embedding_next_retry_at,
            latest.embedding_error, Ingestion.embedding_status.label("active_embedding_status"),
            func.coalesce(Ingestion.chunk_count, 0).label("chunk_count"),
            func.coalesce(Ingestion.parser, latest.parser).label("parser"),
            case((Ingestion.embedding_status == "ready", "hybrid"), else_="bm25").label("retrieval_mode"),
        )
        .select_from(Paper)
        .join(latest, latest.ingestion_id == latest_id)
        .outerjoin(Ingestion, and_(Ingestion.paper_id == Paper.paper_id,
                                   Ingestion.ingestion_id == Paper.active_ingestion_id))
        .where(_visible(owner))
    )


def missing():
    return HTTPException(404, "论文或原文位置不存在")


@dataclass(frozen=True)
class Scope:
    user_id: str
    paper_id: str
    ingestion_id: str

    def __post_init__(self):
        for value in (self.user_id, self.paper_id, self.ingestion_id):
            if str(UUID(value)) != value:
                raise ValueError("非法存储标识")


class PaperStore:
    def __init__(self, db_path: Path, storage: Path):
        self.db = Database(db_path, "catalog")
        self.storage = storage.resolve()
        self.space = None
        self.managed = False
        self.queue = Outbox(self.db)

    @staticmethod
    def now():
        return stamp(utcnow())

    @staticmethod
    def raw(session):
        """在当前 ORM 事务里操作同库发件箱，不另开连接或单独提交。"""
        session.flush()
        db = session.connection().connection.driver_connection
        db.row_factory = sqlite3.Row
        return db

    def guard(self, session, scope, lease, kind="ingest"):
        if lease:
            if (lease.owner, lease.task_id, lease.kind) != (scope.user_id, scope.ingestion_id, kind):
                raise LostLease()
            task = self.queue.check(self.raw(session), lease, stamp(utcnow()))
            if task["paper_id"] != scope.paper_id:
                raise LostLease()
        elif self.managed:
            raise LostLease()

    def check(self, scope, lease):
        if lease:
            with self.db.session() as session:
                self.guard(session, scope, lease, lease.kind)

    def dispatch_embedding(self, db, scope, due=None):
        previous = db.execute("""SELECT * FROM task_outbox WHERE task_id=? AND task_kind='embed'
                               ORDER BY attempt_no DESC LIMIT 1""", (scope.ingestion_id,)).fetchone()
        if previous and previous["closed_at"] is None:
            return
        attempt = previous["attempt_no"] + 1 if previous else 1
        self.queue._insert(db, "embed", scope.ingestion_id, scope.user_id, stamp(utcnow()), None,
                           attempt=attempt, epoch=attempt, available=due)

    def duplicate(self, owner, digest):
        """额度不足时也允许找回已保存的同一论文，不产生新的磁盘副本。"""
        with self.db.session() as db:
            return db.scalar(select(Paper.paper_id).where(_visible(owner),
                             Paper.file_sha256 == digest, Paper.status != "failed"))

    def unfinished(self) -> list[Scope]:
        with self.db.session() as db:
            return [Scope(*row) for row in db.execute(
                select(Paper.user_id, Paper.paper_id, Ingestion.ingestion_id)
                .join(Ingestion, Paper.paper_id == Ingestion.paper_id)
                .where(Ingestion.status == "processing", Paper.status != "trashed",
                       ~select(CatalogDispatch.dispatch_id).where(
                           CatalogDispatch.task_kind == "ingest", CatalogDispatch.task_id == Ingestion.ingestion_id,
                           CatalogDispatch.closed_at.is_(None)).exists())
            )]

    def candidates(self):
        with self.db.session() as db:
            return [Scope(*row) for row in db.execute(
                select(Paper.user_id, Paper.paper_id, Paper.pending_ingestion_id)
                .where(Paper.status == "ready", Paper.pending_ingestion_id.is_not(None))
            )]

    def available(self, owner, ids=None):
        """一次读取本人就绪论文与活动批次的配对。空列表和全库含义不同。"""
        query = (
            select(Paper.paper_id, Paper.title, Paper.active_ingestion_id, Paper.pending_ingestion_id,
                   Paper.switch_mode, Ingestion.embedding_model)
            .join(Ingestion, and_(Ingestion.paper_id == Paper.paper_id,
                                  Ingestion.ingestion_id == Paper.active_ingestion_id))
            .where(Paper.user_id == owner, Paper.status == "ready", Ingestion.status == "ready")
            .order_by(Paper.paper_id)
        )
        if ids is not None:
            query = query.where(Paper.paper_id.in_(list(ids)))
        with self.db.session() as db:
            return {row.paper_id: row for row in db.execute(query)}

    def stage(self, scope: Scope, stage: str, *, lease=None):
        with self.db.session(write=True) as db:
            self.guard(db, scope, lease)
            self._pending(db, scope)
            db.execute(update(Ingestion).where(Ingestion.ingestion_id == scope.ingestion_id).values(stage=stage))

    def paper_folder(self, scope: Scope):
        return private(self.storage, scope.user_id, "papers", scope.paper_id)

    def folder(self, scope: Scope) -> Path:
        legacy = private(self.storage, scope.user_id, "papers", scope.paper_id, scope.ingestion_id)
        if legacy.is_dir():
            return legacy
        return private(self.storage, scope.user_id, "papers", scope.paper_id, "ingestions", scope.ingestion_id)

    def list_for(self, owner: str, limit: int, offset: int) -> dict:
        with self.db.session() as db:
            count = db.scalar(select(func.count()).select_from(Paper).where(_visible(owner)))
            query = _public(owner).order_by(Paper.uploaded_at.desc(), Paper.paper_id).limit(limit).offset(offset)
            return {"total": count, "items": [dict(row) for row in db.execute(query).mappings()]}

    def status(self, owner: str, paper: str) -> dict:
        with self.db.session() as db:
            row = db.execute(_public(owner).where(Paper.paper_id == paper)).mappings().one_or_none()
        if row is None:
            raise missing()
        return dict(row)

    def position(self, owner: str, paper: str) -> int:
        """按本人列表顺序定位已有论文，跨页重复上传也能直接打开。"""
        rank = func.row_number().over(order_by=(Paper.uploaded_at.desc(), Paper.paper_id)) - 1
        ordered = select(Paper.paper_id, rank.label("position")).where(_visible(owner)).subquery()
        with self.db.session() as db:
            position = db.scalar(select(ordered.c.position).where(ordered.c.paper_id == paper))
        if position is None:
            raise missing()
        return position

    def begin(self, owner: str, parser: str, model: str | None, *, digest: str | None = None,
              title: str = "", paper_id: str | None = None) -> tuple[str, Scope | None]:
        """检查去重和登记批次使用同一个写事务。重复上传复用，显式重建保留旧批次直到成功。"""
        with self.db.session(write=True) as db:
            now = stamp(utcnow())
            if paper_id:
                paper = db.scalar(select(Paper).where(_visible(owner), Paper.paper_id == paper_id))
                if paper is None:
                    raise missing()
            else:
                paper = db.scalar(select(Paper).where(Paper.user_id == owner, Paper.file_sha256 == digest))
                if paper and paper.status == "trashed":
                    raise HTTPException(409, {"code": "paper_trashed", "paper_id": paper.paper_id,
                                              "message": "这篇论文在回收站，请先恢复。"})
                if paper and paper.status != "failed":
                    return paper.paper_id, None
            if paper:
                if paper.pending_ingestion_id:
                    raise HTTPException(409, "已有待启用的论文版本，请先处理新版本。")
                if db.scalar(select(Ingestion.ingestion_id).where(
                    Ingestion.paper_id == paper.paper_id, Ingestion.status == "processing"
                )):
                    raise HTTPException(409, "该论文正在入库")
                paper.updated_at = now
                if paper.active_ingestion_id is None:
                    paper.status = "processing"
            else:
                paper = Paper(paper_id=str(uuid4()), user_id=owner, file_sha256=digest, title=title,
                              uploaded_at=now, updated_at=now, status="processing")
                db.add(paper)
                db.flush()  # 两表互相引用，先写论文，再写第一个批次。
            scope = Scope(owner, paper.paper_id, str(uuid4()))
            db.add(Ingestion(ingestion_id=scope.ingestion_id, paper_id=paper.paper_id,
                             status="processing", parser=parser, target_embedding_model=model, started_at=now))
            if self.managed:
                raw = self.raw(db)
                counts = raw.execute("""SELECT count(DISTINCT task_id),
                    count(DISTINCT CASE WHEN user_id=? THEN task_id END)
                    FROM task_outbox WHERE closed_at IS NULL""", (owner,)).fetchone()
                if counts[0] >= 100 or counts[1] >= 20:
                    raise HTTPException(503 if counts[0] >= 100 else 429, "论文队列已满，请稍后重试。")
                self.queue.enqueue(raw, "ingest", scope.ingestion_id)
            return paper.paper_id, scope

    @staticmethod
    def _pending(db: Session, scope: Scope) -> str:
        digest = db.scalar(select(Paper.file_sha256).join(Ingestion, Paper.paper_id == Ingestion.paper_id).where(
            _visible(scope.user_id), Paper.paper_id == scope.paper_id,
            Ingestion.ingestion_id == scope.ingestion_id, Ingestion.status == "processing"
        ))
        if digest is None:
            raise missing()
        return digest

    def expected_hash(self, scope: Scope) -> str:
        with self.db.session() as db:
            return self._pending(db, scope)

    def finish(self, scope: Scope, title: str | None, chunks: list[dict], *, lease=None):
        if not chunks:
            raise ValueError("切片不能为空")
        # 目录不存正文。事务外计算摘要，避免长论文占用 SQLite 写锁。
        fields = ("chunk_id", "section_id", "section_type", "section_path", "page_number", "chunk_index")
        records = [dict({key: item[key] for key in fields}, paper_id=scope.paper_id, ingestion_id=scope.ingestion_id,
                        text_sha256=hashlib.sha256(item["text"].encode()).hexdigest()) for item in chunks]
        with self.db.session(write=True) as db:
            self.guard(db, scope, lease)
            self._pending(db, scope)
            db.execute(insert(Chunk.__table__), records)
            now = stamp(utcnow())
            batch = db.get(Ingestion, scope.ingestion_id)
            batch.status, batch.stage, batch.title = "ready", "completed", title
            batch.chunk_count, batch.finished_at = len(records), now
            batch.embedding_status = "pending" if batch.target_embedding_model else "disabled"
            batch.embedding_updated_at = now
            paper = db.get(Paper, scope.paper_id)
            paper.pending_ingestion_id = scope.ingestion_id
            paper.updated_at = now
            if not paper.active_ingestion_id:
                self._activate(paper, batch)
            if lease:
                raw = self.raw(db)
                require(raw, lease, stamp(utcnow()))
                close(raw, lease.dispatch_id, now)
                if batch.target_embedding_model:
                    self.dispatch_embedding(raw, scope)

    @staticmethod
    def _activate(paper: Paper, batch: Ingestion):
        paper.active_ingestion_id, paper.pending_ingestion_id, paper.switch_mode = batch.ingestion_id, None, None
        paper.status, paper.updated_at = "ready", stamp(utcnow())
        if batch.title:
            paper.title = batch.title

    def activate(self, scope: Scope, *, expected: str | None = None, allow_keyword: bool = False,
                 wait: bool = False) -> bool:
        """有旧任务时先记下切换意图。最终提交再次检查原批次、目标批次和检索能力。"""
        with self.db.session(write=True) as db:
            paper = db.scalar(select(Paper).where(_visible(scope.user_id), Paper.paper_id == scope.paper_id))
            if not paper:
                raise missing()
            if paper.active_ingestion_id == scope.ingestion_id:
                return True
            if (paper.pending_ingestion_id != scope.ingestion_id or paper.active_ingestion_id != expected):
                raise HTTPException(409, "论文版本已变化，请刷新。")
            batch = db.get(Ingestion, scope.ingestion_id)
            current = db.get(Ingestion, expected)
            if batch.status != "ready" or current.status != "ready":
                raise HTTPException(409, "批次状态已变化。")
            if current.embedding_status == "ready" and batch.embedding_status != "ready":
                if not allow_keyword:
                    return False
                if batch.embedding_status not in ("disabled", "failed") or batch.embedding_next_retry_at:
                    raise HTTPException(409, "向量状态已变化，请刷新。")
            if wait:
                paper.switch_mode = "keyword" if allow_keyword else "auto"
                return False
            # A 不再是活动版本。使 A 的迟到向量结果和调度一起失效。
            if self.managed:
                raw = self.raw(db)
                old = raw.execute("""SELECT dispatch_id FROM task_outbox WHERE task_kind='embed'
                                   AND task_id=? AND user_id=? AND closed_at IS NULL""",
                                  (expected, scope.user_id)).fetchone()
                if old:
                    close(raw, old[0], self.now(), cancelled=True)
                    current.embedding_claim = current.embedding_next_retry_at = None
                    current.embedding_status = "disabled"
            self._activate(paper, batch)
            return True

    def keep(self, scope: Scope, expected: str):
        """取消已停止重试的候选，保留批次记录以便将来彻底清理。"""
        with self.db.session(write=True) as db:
            paper = db.scalar(select(Paper).where(_visible(scope.user_id), Paper.paper_id == scope.paper_id))
            if not paper:
                raise missing()
            if paper.active_ingestion_id != expected or paper.pending_ingestion_id != scope.ingestion_id:
                raise HTTPException(409, "版本已变化，请刷新。")
            if paper.switch_mode == "keyword":
                raise HTTPException(409, "已确认切换，请等待原任务结束。")
            batch = db.get(Ingestion, scope.ingestion_id)
            if batch.embedding_status not in ("disabled", "failed") or batch.embedding_next_retry_at:
                raise HTTPException(409, "向量状态已变化，请刷新。")
            paper.pending_ingestion_id, paper.switch_mode, paper.updated_at = None, None, stamp(utcnow())

    def fail(self, scope: Scope, message: str, *, lease=None):
        with self.db.session(write=True) as db:
            now = stamp(utcnow())
            if lease:
                self.guard(db, scope, lease)
                close(self.raw(db), lease.dispatch_id, now)
            elif self.managed:
                raw = self.raw(db)
                row = raw.execute("""SELECT dispatch_id FROM task_outbox WHERE task_kind='ingest'
                      AND task_id=? AND user_id=? AND closed_at IS NULL AND delivery_state='blocked'""",
                      (scope.ingestion_id, scope.user_id)).fetchone()
                if not row:
                    raise LostLease()
                close(raw, row[0], now)
            owned = select(Paper.paper_id).where(Paper.paper_id == scope.paper_id, Paper.user_id == scope.user_id)
            changed = db.execute(update(Ingestion).where(
                Ingestion.status == "processing", Ingestion.ingestion_id == scope.ingestion_id,
                Ingestion.paper_id == scope.paper_id, owned.exists(),
            ).values(status="failed", finished_at=now, error_message=message))
            if changed.rowcount:
                db.execute(update(Paper).where(_visible(scope.user_id), Paper.paper_id == scope.paper_id).values(
                    updated_at=now, status=case((Paper.active_ingestion_id.is_(None), "failed"), else_=Paper.status)
                ))

    def active(self, owner: str, paper_id: str, requested: str | None = None) -> tuple[Scope, str | None]:
        with self.db.session() as db:
            row = db.execute(
                select(Paper.status, Paper.active_ingestion_id, Ingestion.embedding_model,
                       Ingestion.status.label("batch_status"))
                .outerjoin(Ingestion, and_(Ingestion.paper_id == Paper.paper_id,
                                           Ingestion.ingestion_id == Paper.active_ingestion_id))
                .where(_visible(owner), Paper.paper_id == paper_id)
            ).one_or_none()
            if not row:
                raise missing()
            if requested is not None and requested != row.active_ingestion_id:
                if db.scalar(select(Ingestion.ingestion_id).where(
                    Ingestion.paper_id == paper_id, Ingestion.ingestion_id == requested
                )):
                    raise HTTPException(409, "该批次已失效，请刷新论文。")
                raise missing()
            if row.status != "ready" or row.batch_status != "ready":
                raise HTTPException(409, "论文尚未就绪")
            return Scope(owner, paper_id, row.active_ingestion_id), row.embedding_model

    def matched_chunks(self, owner, scopes, chunk_ids):
        """跨篇召回只回查命中切片的目录，批次和论文必须成对匹配。"""
        if not chunk_ids:
            return {}
        pairs = [(s.paper_id, s.ingestion_id) for s in scopes]
        query = (select(Chunk.__table__, Paper.title.label("paper_title"))
                 .join(Paper, Paper.paper_id == Chunk.paper_id)
                 .where(Paper.user_id == owner, Paper.status == "ready",
                        Paper.active_ingestion_id == Chunk.ingestion_id,
                        tuple_(Chunk.paper_id, Chunk.ingestion_id).in_(pairs),
                        Chunk.chunk_id.in_(chunk_ids)))
        with self.db.session() as db:
            return {row["chunk_id"]: dict(row) for row in db.execute(query).mappings()}

    def chunks(self, scope: Scope, *, candidate=False, trashed=False) -> list[dict]:
        allowed = Chunk.ingestion_id == Paper.active_ingestion_id
        if candidate:
            allowed = allowed | (Chunk.ingestion_id == Paper.pending_ingestion_id)
        query = (
            select(Chunk.__table__).join(Paper, Chunk.paper_id == Paper.paper_id)
            .where(Paper.user_id == scope.user_id, Paper.status == ("trashed" if trashed else "ready"),
                   allowed,
                   Chunk.paper_id == scope.paper_id, Chunk.ingestion_id == scope.ingestion_id)
            .order_by(Chunk.chunk_index)
        )
        with self.db.session() as db:
            return [dict(item) for item in db.execute(query).mappings()]
