"""把 PDF 安全暂存后在进程内后台入库。读取与检索均限定账号、论文和当前有效批次。"""

import hashlib
import json
import re
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import asdict
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from time import monotonic
from uuid import UUID

import httpx
from fastapi import HTTPException
from sqlalchemy.exc import SQLAlchemyError
from starlette.datastructures import UploadFile

from app import observability as obs

from ..db.migrations import SchemaError
from ..files.resource_locks import ResourceLocks
from ..db.postgres import REVISION, inspect_retrieval, retrieval_engine
from .ingestion import IngestionPipeline
from .retrieval_store import RetrievalStore
from .processing import Processor
from .ranking import deduplicate_by_similarity, reciprocal_rank_fusion
from .settings import RagSettings
from .store import PaperStore, Scope, missing


class PaperService:
    def __init__(self, db_file: Path, storage: Path, settings: RagSettings):
        self.store = PaperStore(db_file, storage)
        self.settings = settings
        self.processor = Processor(settings)
        self.engine = self.index = None
        self.checked_until = 0
        self.engine_lock = Lock()
        self.upload_dir_lock = Lock()
        self.batch_locks = ResourceLocks(db_file.parent, "batch")
        self.busy = None
        self.flow = IngestionPipeline(self.store, self.processor, self.retrieval, self.on_ready, self.batch_lock)
        self.workers = ThreadPoolExecutor(max_workers=2, thread_name_prefix="paper-ingest")

    def retrieval(self) -> RetrievalStore:
        """首次使用时校验检索库，登录和查看历史不要求 PostgreSQL 在线。"""
        with self.engine_lock:
            if self.engine is None:
                self.engine = retrieval_engine()
                self.index = RetrievalStore(self.engine)
            engine = self.engine
        try:
            if monotonic() >= self.checked_until:
                # 并发首访只做一次完整结构检查。等待锁时不占用数据库连接。
                with self.engine_lock:
                    if monotonic() >= self.checked_until:
                        with engine.connect() as conn:
                            if inspect_retrieval(conn) != REVISION:
                                raise SchemaError("检索库尚未初始化")
                        self.checked_until = monotonic() + 30
                        return self.index
            with engine.connect() as conn:
                revision = conn.exec_driver_sql(
                    "SELECT version_num FROM paperlens_retrieval.alembic_version").scalar_one()
                if revision != REVISION:
                    raise SchemaError("检索库版本不匹配")
        except (SQLAlchemyError, SchemaError):
            self.checked_until = 0
            raise SchemaError("检索库不可用") from None
        return self.index

    def start(self, busy):
        self.busy = busy
        if not self.store.managed:
            self.flow.start()
        else:
            self.flow.jobs.recover()

    def close(self):
        self.workers.shutdown(wait=True)
        self.flow.close()
        if self.engine is not None:
            self.engine.dispose()
        self.processor.http.close()

    def batch_lock(self, owner, paper):
        return self.batch_locks.one(owner, paper)

    def batch_guard(self, owner, ids):
        return self.batch_locks.many(owner, ids)

    def retry(self, scope):
        try:
            self.flow.jobs.retry(scope, self.processor.model)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        self.flow.wake.set()
        return self.store.status(scope.user_id, scope.paper_id)

    def reconcile(self):
        """和等待队列一起核对候选，避免单个慢嵌入请求阻塞其他论文的切换。"""
        candidates = self.store.candidates()
        if candidates:
            self.retrieval()
        for scope in candidates:
            try:
                self.on_ready(scope)
            except HTTPException as exc:
                if exc.status_code not in (404, 409):
                    raise

    def on_ready(self, scope):
        """后台定期复查已具备切换条件的批次，避免中断已经接收的旧任务。"""
        owner, pid = scope.user_id, scope.paper_id
        with self.batch_lock(owner, pid):
            state = self.store.status(owner, pid)
            if state["pending_ingestion_id"] != scope.ingestion_id:
                return
            manual = state["switch_mode"] == "keyword"
            if state["retrieval_mode"] == "hybrid" and state["embedding_status"] != "ready" and not manual:
                return
            active = state["active_ingestion_id"]
            wait = self.busy(owner, pid, active)
            if not wait or not state["switch_mode"]:
                self.store.activate(scope, expected=active, allow_keyword=manual, wait=wait)

    def admission(self, owner, pid):
        """与登记任务共用论文锁。候选具备切换条件时，新任务只能绑定候选。"""
        current, _ = self.store.active(owner, pid)
        state = self.store.status(owner, pid)
        pending = state["pending_ingestion_id"]
        if pending:
            self.on_ready(Scope(owner, pid, pending))
            state = self.store.status(owner, pid)
            if state["switch_mode"]:
                return state["pending_ingestion_id"], True
            return state["active_ingestion_id"], False
        return current.ingestion_id, False

    def keep(self, scope, expected):
        with self.batch_lock(scope.user_id, scope.paper_id):
            self.store.keep(scope, expected)
            return self.store.status(scope.user_id, scope.paper_id)

    def activate(self, scope, expected):
        owner, pid = scope.user_id, scope.paper_id
        with self.batch_lock(owner, pid):
            state = self.store.status(owner, pid)
            if state["active_ingestion_id"] == scope.ingestion_id:
                return state
            if state["active_ingestion_id"] != expected or state["pending_ingestion_id"] != scope.ingestion_id:
                raise HTTPException(409, "版本已变化，请刷新。")
            if state["embedding_status"] not in ("disabled", "failed") or state["embedding_next_retry_at"]:
                raise HTTPException(409, "新版本仍在准备中，请稍后重试。")
            self.store.activate(scope, expected=expected, allow_keyword=True, wait=self.busy(owner, pid, expected))
            return self.store.status(owner, pid)

    def _incoming(self, owner: str) -> Path:
        """只串行创建和校验目录。PDF 读写、计算摘要和入库均在锁外完成。"""
        # Windows 上其他请求同时创建父目录时，对不存在的路径做非严格解析可能得到错误结果。
        # 逐层建立并严格检查，确认上一层真实归属后才能进入下一层。
        try:
            if str(UUID(owner)) != owner:
                raise missing()
        except ValueError:
            raise missing() from None
        with self.upload_dir_lock:
            directory = self.store.storage
            for component in (None, "users", owner, "temp", "uploads"):
                if component is not None:
                    directory = directory / component
                directory.mkdir(exist_ok=True)
                if directory.is_symlink() or directory.is_junction() or directory.resolve(strict=True) != directory:
                    raise HTTPException(503, "上传目录异常")
            return directory

    def upload(self, owner: str, upload: UploadFile):
        name = (upload.filename or "").replace("\\", "/").rsplit("/", 1)[-1]
        if not name.lower().endswith(".pdf") or upload.content_type != "application/pdf":
            raise HTTPException(415, "请选择 PDF 文件。")
        name = re.sub(r"[\x00-\x1f]+", " ", name[:-4]).strip()[:160] or "未命名论文"
        temp = self._incoming(owner)
        total = upload.file.seek(0, 2)
        upload.file.seek(0)
        if total > self.settings.max_bytes:
            raise HTTPException(413, "PDF 超出上传限制。")
        space = self.store.space
        try:
            with space.reserve(owner, total) if space else nullcontext():
                return self._save_pdf(owner, upload, temp, name)
        except HTTPException as exc:
            if exc.status_code != 507:
                raise
            upload.file.seek(0)
            digest = hashlib.file_digest(upload.file, "sha256").hexdigest()
            pid = self.store.duplicate(owner, digest)
            if pid is None:
                raise
            return {**self.store.status(owner, pid), "duplicate": True,
                    "position": self.store.position(owner, pid)}

    def _save_pdf(self, owner, upload, temp, name):
        digest = hashlib.sha256()
        length = 0
        with NamedTemporaryFile(dir=temp, prefix="pl-", suffix=".part", delete_on_close=False) as staged:
            while block := upload.file.read(1024 * 1024):
                if not length and not block.startswith(b"%PDF-"):
                    raise HTTPException(415, "文件没有有效的 PDF 标识。")
                length += len(block)
                if length > self.settings.max_bytes:
                    raise HTTPException(413, "PDF 超出上传限制。")
                digest.update(block)
                staged.write(block)
            if not length:
                raise HTTPException(422, "文件为空。")
            staged.close()
            paper_id, scope = self.store.begin(owner, self.processor.parser, self.processor.model,
                                                digest=digest.hexdigest(), title=name)
            if scope:
                try:
                    folder = self.store.paper_folder(scope)
                    folder.mkdir(parents=True, exist_ok=True)
                    Path(staged.name).replace(folder / "source.pdf")
                    if not self.store.managed:
                        self.workers.submit(self._process, scope)
                except Exception:
                    self.store.fail(scope, "论文暂存失败，请重新上传。")
                    raise HTTPException(503, "论文暂存失败，请重新上传。") from None
        return {**self.store.status(owner, paper_id), "duplicate": scope is None,
                "position": self.store.position(owner, paper_id)}

    def reindex(self, owner: str, paper: str):
        _, scope = self.store.begin(owner, self.processor.parser, self.processor.model, paper_id=paper)
        if not self.store.managed:
            self.workers.submit(self._process, scope)
        return self.store.status(owner, paper)

    def _process(self, scope: Scope):
        if not self.flow.process(scope):
            self.flow.deferred.put(scope)
            self.flow.wake.set()

    def _hydrate(self, scope, rows, index):
        """只回读选中的正文，校验其与目录中的章节和摘要一致。"""
        documents = index.contents(scope.user_id, [scope], [r["chunk_id"] for r in rows])
        for row, doc in zip(rows, documents, strict=True):
            if (doc["section_type"] != row["section_type"]
                    or hashlib.sha256(doc["text"].encode()).hexdigest() != row.pop("text_sha256")):
                raise HTTPException(503, "切片内容校验失败。")
            row["text"] = doc["text"]
        return rows

    def _sections(self, scope: Scope):
        data = json.loads((self.store.folder(scope) / "sections.json").read_text(encoding="utf-8"))
        if data["scope"] != asdict(scope):
            raise HTTPException(503, "原文批次校验失败。")
        return data["sections"]

    def inspect(self, owner: str, paper: str):
        scope, _ = self.store.active(owner, paper)
        sections = self._sections(scope)
        public = OrderedDict()
        abstract = ""
        for chunk in self.store.chunks(scope):
            sid = chunk["section_id"]
            if sid not in public:
                text = sections[sid]
                if chunk["section_type"] == "abstract":
                    abstract = text
                public[sid] = {"section_id": sid, "section_path": chunk["section_path"],
                               "section_type": chunk["section_type"], "chars": len(text), "chunk_ids": [],
                               "pages": [chunk["page_number"]] if chunk["page_number"] else []}
            public[sid]["chunk_ids"].append(chunk["chunk_id"])
        info = self.store.status(owner, paper)
        self.store.active(owner, paper, scope.ingestion_id)
        return {"paper": info, "ingestion_id": scope.ingestion_id, "sections": list(public.values()),
                "abstract": abstract[:5000], "abstract_truncated": len(abstract) > 5000,
                "source": info["parser"], "capabilities": {"section_reading": True, "original_figure_extraction": False}}

    def read(self, owner: str, paper: str, *, ingestion_id: str | None, section_id: str | None,
             chunk_id: str | None, offset: int, limit: int):
        scope, _ = self.store.active(owner, paper, ingestion_id)
        if bool(section_id) == bool(chunk_id):
            raise HTTPException(422, "请选择一个章节或切片。")
        selector = "chunk_id" if chunk_id else "section_id"
        target = chunk_id or section_id
        row = next((c for c in self.store.chunks(scope) if c[selector] == target), None)
        if row is None:
            raise missing()
        if chunk_id:
            self._hydrate(scope, [row], self.index)
        text = row["text"] if chunk_id else self._sections(scope)[section_id]
        if offset > len(text):
            raise HTTPException(422, "读取位置超过正文长度。")
        end = min(offset + limit, len(text))
        self.store.active(owner, paper, scope.ingestion_id)
        evidence = {"paper_id": paper, "ingestion_id": scope.ingestion_id, "chunk_id": chunk_id,
                    "section_path": row["section_path"], "section_id": row["section_id"],
                    "page_number": row["page_number"], "text": text[offset:end],
                    "source_id": f"{target}:{offset}:{end}"}
        return {"paper_id": paper, "ingestion_id": scope.ingestion_id, "offset": offset, "total_chars": len(text),
                "next_offset": end if end < len(text) else None, "results": [evidence]}

    def search(self, owner: str, paper: str, *, query: str, section_type: str | None,
               ingestion_id: str | None, top_k: int, query_vectors=None):
        with obs.observe("retrieval", "single", papers=1):
            result = self._search(owner, paper, query, section_type, ingestion_id, top_k, query_vectors)
            obs.mark(count=len(result["results"]), reranked=result["reranked"])
            return result

    def _search(self, owner, paper, query, section_type, ingestion_id, top_k, query_vectors):
        scope, model = self.store.active(owner, paper, ingestion_id)
        rows = {c["chunk_id"]: c for c in self.store.chunks(scope)
                if not section_type or c["section_type"] == section_type}
        result = {"paper_id": paper, "ingestion_id": scope.ingestion_id, "results": [],
                  "mode": "hybrid" if model else "bm25", "reranked": False, "warnings": []}
        if not rows:
            return result
        index = self.index
        sparse = index.sparse(owner, [scope], query, section=section_type)
        dense = []
        if model:
            try:
                if self.processor.model != model:
                    raise ValueError("嵌入模型不一致")
                cache = {} if query_vectors is None else query_vectors
                if model not in cache:
                    cache[model] = self.processor.embed([query])[0]
                vector = cache[model]
                dense = index.dense(owner, [scope], model, vector, section=section_type).hits
                if not dense:
                    raise ValueError("当前范围无匹配的向量或维度不符")
            except (ValueError, TypeError, KeyError, IndexError, httpx.HTTPError, ConnectionError, TimeoutError):
                result["mode"] = "bm25"
                result["warnings"].append("本次向量检索不可用，已使用关键词检索。")
        fused = reciprocal_rank_fusion([dense, sparse], limit=max(top_k, 20))
        candidates = []
        for hit in deduplicate_by_similarity(fused):
            cid = hit["chunk_id"]
            if cid not in rows:
                raise HTTPException(503, "检索结果不在当前目录。")
            candidates.append({**rows[cid], "score": hit["rrf_score"],
                               "matched_by": [name for name in ("bm25", "dense") if name + "_score" in hit]})
        obs.mark(candidates=len(candidates))
        self._hydrate(scope, candidates, index)
        if self.settings.reranker_url and candidates:
            try:
                candidates = self.processor.rerank(query, candidates, top_k)
                result["reranked"] = True
            except Exception:
                result["warnings"].append("重排服务不可用，按召回顺序显示。")
        self.store.active(owner, paper, scope.ingestion_id)
        result["results"] = candidates[:top_k]
        return result
