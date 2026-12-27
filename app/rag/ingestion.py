"""管理论文基础入库和后台向量补全。进程中断后从磁盘清单、SQLite 和 PostgreSQL 核对进度。"""

import hashlib
import json
import logging
from contextlib import nullcontext
from dataclasses import asdict
from pathlib import Path
from queue import SimpleQueue
from threading import Event, Thread
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy.exc import DBAPIError

from .embedding_jobs import EmbeddingJobs, transient
from app.tasks.lease import LostLease
from .processing import IngestionError
from .store import Scope

logger = logging.getLogger(__name__)


def _save(path: Path, data):
    """同目录写完再替换，避免重启时读到一半的 JSON。"""
    temporary = path.with_name(f"{uuid4()}.part")
    try:
        temporary.write_bytes(data)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _manifest(scope, chunks):
    return {"scope": asdict(scope), "chunks": [
        {**{k: v for k, v in c.items() if k != "text"},
         "text_sha256": hashlib.sha256(c["text"].encode()).hexdigest()} for c in chunks
    ]}


class IngestionPipeline:
    def __init__(self, store, processor, retrieval, on_ready, batch_lock=None):
        self.batch_lock = batch_lock or (lambda *_: nullcontext())
        self.store, self.processor = store, processor
        self.retrieval, self.on_ready = retrieval, on_ready
        self.jobs = EmbeddingJobs(store)
        self.stop, self.wake = Event(), Event()
        self.thread = Thread(target=self._loop, name="paper-embeddings", daemon=True)
        self.resume = set()
        self.deferred = SimpleQueue()

    def start(self):
        self.jobs.recover()
        self.resume = set(self.store.unfinished())
        self.thread.start()

    def close(self):
        self.stop.set()
        self.wake.set()
        if self.thread.is_alive():
            self.thread.join()

    def _draft(self, scope: Scope, folder: Path, lease=None):
        expected = self.store.expected_hash(scope)
        source = self.store.paper_folder(scope) / "source.pdf"
        if source.resolve() != source or not source.is_file():
            raise IngestionError("原始 PDF 缺失，请重新上传。")
        with source.open("rb") as handle:
            if hashlib.file_digest(handle, "sha256").hexdigest() != expected:
                raise IngestionError("原始文件校验失败，请重新上传。")
        self.store.check(scope, lease)
        folder.mkdir(parents=True, exist_ok=True)
        staged = folder / "draft.json"
        manifest = folder / "manifest.json"
        sections_file = folder / "sections.json"
        if staged.is_file() and manifest.is_file():
            data = json.loads(staged.read_text(encoding="utf-8"))
            if (data["scope"] != asdict(scope) or data["source"] != expected
                    or not sections_file.is_file()
                    or hashlib.sha256(sections_file.read_bytes()).hexdigest() != data["sections_sha256"]
                    or _manifest(scope, data["chunks"]) != json.loads(manifest.read_text(encoding="utf-8"))):
                raise IngestionError("入库清单校验失败，请重新入库。")
            return data["title"], data["chunks"]
        self.store.stage(scope, "file_saved", lease=lease)
        parsed = self.processor.extract(source, folder)
        self.store.stage(scope, "parsed", lease=lease)
        title, chunks, sections = self.processor.split(parsed, scope.ingestion_id)
        def encode(data):
            return json.dumps(data, ensure_ascii=False).encode()

        body = encode({"scope": asdict(scope), "sections": sections})
        payload = {sections_file: body, manifest: encode(_manifest(scope, chunks))}
        if parsed.tei:
            payload[folder / "source.tei.xml"] = parsed.tei
        payload[staged] = encode({"scope": asdict(scope), "source": expected, "title": title,
                                  "chunks": chunks, "sections_sha256": hashlib.sha256(body).hexdigest()})
        space = self.store.space
        amount = sum(map(len, payload.values()))
        try:
            with space.reserve(scope.user_id, amount) if space else nullcontext():
                self.store.check(scope, lease)
                for path, data in payload.items():
                    _save(path, data)
        except HTTPException as exc:
            if exc.status_code == 507:
                raise IngestionError(str(exc.detail)) from None
            raise
        self.store.stage(scope, "chunked", lease=lease)
        return title, chunks

    def process(self, scope: Scope, lease=None) -> bool:
        """返回 False 表示跨库提交待核实。保留临时切片以便同一批次安全重放。"""
        committing = False
        try:
            folder = self.store.folder(scope)
            title, chunks = self._draft(scope, folder, lease)
            committing = True
            options = {"guard": lambda: self.store.check(scope, lease)} if lease else {}
            self.retrieval().write_batch(scope.user_id, scope, chunks, **options)
            self.store.stage(scope, "indexed", lease=lease)
            # 任务登记与候选就绪共享同一把论文锁，耗时的 PostgreSQL 写入已在锁外结束。
            with self.batch_lock(scope.user_id, scope.paper_id):
                self.store.finish(scope, title, chunks, lease=lease)
        except LostLease:
            raise
        except Exception as exc:
            logger.warning("ingest_failed batch=%s type=%s", scope.ingestion_id, type(exc).__name__)
            if committing and (transient(exc) or isinstance(exc, DBAPIError) and exc.connection_invalidated):
                return False
            message = str(exc) if isinstance(exc, IngestionError) else "论文入库失败，请检查文件或服务后重试。"
            self.store.fail(scope, message, lease=lease)
            return True
        try:
            (folder / "draft.json").unlink(missing_ok=True)
        except OSError:
            logger.warning("draft_cleanup_pending batch=%s", scope.ingestion_id)
        self.wake.set()
        self._notify(scope)
        return True

    def _notify(self, scope):
        try:
            self.on_ready(scope)
        except Exception as exc:
            # 基础提交已成功。回收站或另一次操作可能已改变候选，下一轮扫描再核对。
            logger.warning("switch_recheck batch=%s type=%s", scope.ingestion_id, type(exc).__name__)

    def embed_one(self) -> bool:
        # 先检查检索库是否在线。停库期间不消耗向量服务的重试次数。
        if not self.jobs.due():
            return False
        index = self.retrieval()
        job = self.jobs.claim()
        if job is None:
            return False
        return self.complete_embedding(job, index)

    def complete_embedding(self, job, index):
        scope = job.scope
        try:
            directory = self.store.chunks(scope, candidate=True)
            texts, model, dimension = index.batch_data(scope.user_id, scope, directory)
            if model is not None and model != job.model:
                raise ValueError("已写入的模型不同")
            if dimension is None:
                if self.processor.model != job.model:
                    raise ValueError("当前嵌入服务与本批次配置不同")
                if not self.jobs.valid(job):
                    return True
                vectors = self.processor.embed(texts)
                if not self.jobs.valid(job):
                    return True
                options = {"guard": lambda: self.store.check(scope, job.lease)} if job.lease else {}
                dimension = index.fill_embeddings(scope.user_id, scope, directory, job.model, vectors, **options)
        except LostLease:
            raise
        except Exception as exc:
            logger.warning("embedding_failed batch=%s type=%s", scope.ingestion_id, type(exc).__name__)
            self.jobs.settle(job, error=exc)
        else:
            with self.batch_lock(scope.user_id, scope.paper_id):
                completed = self.jobs.settle(job, dimension=dimension)
            if completed:
                self._notify(scope)
        return True

    def _loop(self):
        while not self.stop.is_set():
            try:
                self.wake.clear()
                while not self.deferred.empty():
                    self.resume.add(self.deferred.get_nowait())
                for scope in list(self.resume):
                    if self.stop.is_set():
                        return
                    if self.process(scope):
                        self.resume.discard(scope)
                if self.embed_one():
                    continue
            except Exception as exc:
                logger.warning("ingestion_worker_error type=%s", type(exc).__name__)
            self.wake.wait(5)
