"""恢复前检查资料完整性。永久清理只消费已取得清理资格的回收项，失败时保留状态供下一次扫描。"""

import asyncio
import hashlib
import json
import logging
import shutil
from uuid import UUID
from datetime import datetime, timedelta
from app.accounts.auth import stamp

from fastapi import HTTPException

from app.rag.store import Scope
from app.files import lifecycle

logger = logging.getLogger(__name__)


class Cleanup:
    def __init__(self, trash):
        self.trash = trash
        self.rag = trash.rag
        self.files = trash.files
        self.store = trash.store

    def _paper(self, owner, pid):
        """核对 RAG 归属和目录，清理时保留所有历史批次的向量定位信息直到最后一步。"""
        with self.rag.store.db.connection() as db:
            paper = db.execute("SELECT * FROM papers WHERE user_id=? AND paper_id=?", (owner, pid)).fetchone()
            if not paper:
                return None, [], None
            if paper["status"] != "trashed":
                raise ValueError("论文仍可用")
            batches = db.execute("SELECT * FROM ingestions WHERE paper_id=?", (pid,)).fetchall()
        if str(UUID(owner)) != owner or str(UUID(pid)) != pid:
            raise ValueError("无效的论文目录")
        parent = self.rag.store.storage / "users" / owner / "papers"
        folder = parent / pid
        if folder.resolve() != folder or folder.is_symlink() or folder.is_junction():
            raise ValueError("非预期的论文目录")
        return paper, batches, folder

    def verify(self, item):
        owner, kind, ident = item["user_id"], item["resource_type"], item["resource_id"]
        try:
            if kind == "artifact":
                with self.store.db.connection() as db:
                    meta = db.execute("""SELECT * FROM artifacts WHERE user_id=? AND artifact_id=?
                                      AND status='trashed'""", (owner, ident)).fetchone()
                path = self.files._path(owner, ident)
                with path.open("rb") as handle:
                    if not meta or hashlib.file_digest(handle, "sha256").hexdigest() != meta["sha256"]:
                        raise ValueError("文件已变化")
            elif kind == "paper":
                paper, batches, folder = self._paper(owner, ident)
                if not paper:
                    raise ValueError("源文件记录缺失")
                pdf = folder / "source.pdf"
                if pdf.resolve() != pdf:
                    raise ValueError("原件路径异常")
                with pdf.open("rb") as handle:
                    if hashlib.file_digest(handle, "sha256").hexdigest() != paper["file_sha256"]:
                        raise ValueError("原件已变化")
                if not paper["active_ingestion_id"]:
                    return  # 入库失败的论文恢复到失败状态，允许重新入库。
                index = self.rag.retrieval()
                for batch in batches:
                    if batch["ingestion_id"] not in (paper["active_ingestion_id"], paper["pending_ingestion_id"]):
                        continue
                    scope = Scope(owner, ident, batch["ingestion_id"])
                    self.rag._sections(scope)
                    chunks = self.rag.store.chunks(scope, candidate=True, trashed=True)
                    if batch["status"] != "ready" or len(chunks) != batch["chunk_count"]:
                        raise ValueError("切片或索引异常")
                    _, model, dim = index.batch_data(owner, scope, chunks, verify_index=True)
                    if (batch["embedding_status"] == "ready"
                            and (model, dim) != (batch["embedding_model"], batch["embedding_dim"])):
                        raise ValueError("向量批次异常")
        except Exception as exc:
            logger.warning("restore_check_failed item=%s type=%s", item["trash_id"], type(exc).__name__)
            raise HTTPException(409, "原文件或索引未通过校验，尚未恢复。请检查本地文件和检索库。") from None

    @staticmethod
    def restore(db, item, now):
        owner, kind, ident = item["user_id"], item["resource_type"], item["resource_id"]
        if kind == "paper":
            count = db.execute("""UPDATE library.papers SET status=CASE WHEN active_ingestion_id IS NULL
                               THEN 'failed' ELSE 'ready' END,updated_at=? WHERE user_id=? AND paper_id=?
                               AND status='trashed'""", (now, owner, ident)).rowcount
            db.execute("UPDATE sessions SET source_deleted_at=NULL WHERE user_id=? AND paper_id=?", (owner, ident))
        elif kind == "artifact":
            # 主动移入回收站的缓存恢复后重新给予查看时间，避免恢复瞬间又过期。
            expiry = stamp(datetime.fromisoformat(now) + timedelta(days=7))
            count = db.execute("""UPDATE artifacts SET status='available',
                               expires_at=CASE WHEN expires_at IS NOT NULL THEN ? END
                               WHERE user_id=? AND artifact_id=? AND status='trashed'""",
                               (expiry, owner, ident)).rowcount
        else:
            count = db.execute("SELECT count(*) FROM sessions WHERE user_id=? AND session_id=?", (owner, ident)).fetchone()[0]
        if count != 1:
            raise HTTPException(409, "来源已变化，未恢复所选项目。")
        db.execute("UPDATE trash_items SET status='restored',display_json='{}' WHERE trash_id=?", (item["trash_id"],))

    def remove_data(self, item):
        """外部清理可重复执行。只允许删除由数据库确定、且仍在本人存储目录内的目标。"""
        owner, kind, ident = item["user_id"], item["resource_type"], item["resource_id"]
        if kind == "session":
            # 仅处理已进入永久清理的本账号会话，普通移入回收站仍需支持恢复。
            with self.store.db.connection() as db:
                ids = [row[0] for row in db.execute("""SELECT r.run_id FROM runs r
                    JOIN sessions s ON s.session_id=r.session_id
                    JOIN trash_items t ON t.resource_id=s.session_id AND t.user_id=s.user_id
                    WHERE s.user_id=? AND s.session_id=? AND t.trash_id=? AND t.status='purging'
                    AND t.resource_type='session' AND EXISTS (SELECT 1 FROM task_outbox o
                    WHERE o.task_id=r.run_id AND o.user_id=s.user_id AND o.task_kind IN ('agent','qa'))""",
                    (owner,ident,item["trash_id"]))]
            if ids:
                from app.db.graph_checkpoints import purge_threads, run_async
                from app.db.postgres import retrieval_url
                run_async(purge_threads(retrieval_url(),ids))
        elif kind == "paper":
            paper, batches, folder = self._paper(owner, ident)
            if not paper:
                return  # RAG 侧已完成删除，继续结束 Agent 侧记录。
            index = self.rag.retrieval()
            for batch in batches:
                index.delete_batch(owner, Scope(owner, ident, batch["ingestion_id"]))
            if folder.exists():
                shutil.rmtree(folder)
            if folder.exists():
                raise OSError("论文目录尚未清空")
        elif kind == "artifact":
            with self.store.db.connection() as db:
                if not db.execute("""SELECT 1 FROM artifacts WHERE user_id=? AND artifact_id=? AND status='trashed'""",
                                  (owner, ident)).fetchone():
                    raise ValueError("文件状态不一致")
            path = self.files._path(owner, ident)
            path.unlink(missing_ok=True)
            if path.exists():
                raise OSError("文件尚未清理")

    @staticmethod
    def remove_records(db, item):
        owner, kind, ident = item["user_id"], item["resource_type"], item["resource_id"]
        if kind == "paper":
            row = db.execute("SELECT user_id,status FROM library.papers WHERE paper_id=?", (ident,)).fetchone()
            if row:
                if row["user_id"] != owner or row["status"] != "trashed":
                    raise ValueError("论文状态不一致")
                db.execute("UPDATE library.papers SET active_ingestion_id=NULL,pending_ingestion_id=NULL,switch_mode=NULL WHERE paper_id=?", (ident,))
                db.execute("""DELETE FROM library.task_outbox WHERE user_id=? AND task_id IN
                            (SELECT ingestion_id FROM library.ingestions WHERE paper_id=?)""", (owner,ident))
                db.execute("DELETE FROM library.chunks WHERE paper_id=?", (ident,))
                db.execute("DELETE FROM library.ingestions WHERE paper_id=?", (ident,))
                db.execute("DELETE FROM library.papers WHERE paper_id=?", (ident,))
            db.execute("""UPDATE sessions SET paper_id=NULL,source_deleted_at=COALESCE(source_deleted_at,?)
                          WHERE user_id=? AND paper_id=?""", (item["trashed_at"], owner, ident))
            db.execute("UPDATE artifacts SET paper_id=NULL WHERE user_id=? AND paper_id=?", (owner, ident))
        elif kind == "session":
            if not db.execute("SELECT 1 FROM sessions WHERE user_id=? AND session_id=?", (owner, ident)).fetchone():
                raise ValueError("对话状态不一致")
            # 也要保护仍在回收站、尚未到期的文件。
            db.execute("UPDATE artifacts SET session_id=NULL,run_id=NULL WHERE user_id=? AND session_id=?", (owner, ident))
            db.execute("DELETE FROM run_events WHERE run_id IN (SELECT run_id FROM runs WHERE session_id=?)", (ident,))
            db.execute("DELETE FROM messages WHERE session_id=?", (ident,))
            db.execute("""DELETE FROM model_calls WHERE run_id IN (SELECT run_id FROM runs WHERE session_id=?)
                       OR switch_id IN (SELECT switch_id FROM model_switches WHERE session_id=?)""", (ident,ident))
            db.execute("""DELETE FROM task_outbox WHERE user_id=? AND
                       ((task_kind IN ('qa','agent') AND task_id IN (SELECT run_id FROM runs WHERE session_id=?))
                       OR (task_kind='switch_summary' AND task_id IN
                           (SELECT switch_id FROM model_switches WHERE session_id=?)))""", (owner,ident,ident))
            db.execute("DELETE FROM model_switches WHERE session_id=?", (ident,))
            db.execute("DELETE FROM runs WHERE session_id=?", (ident,))
            db.execute("DELETE FROM sessions WHERE session_id=? AND user_id=?", (ident, owner))
        else:
            db.execute("UPDATE artifacts SET source_artifact_id=NULL WHERE user_id=? AND source_artifact_id=?", (owner, ident))
            db.execute("""UPDATE run_events SET payload_json=? WHERE event_type='artifact.created'
                       AND run_id IN (SELECT run_id FROM artifacts WHERE user_id=? AND artifact_id=?)
                       AND json_extract(payload_json,'$.artifact_id')=?""",
                       (json.dumps({"stage":"文件已彻底删除"}), owner, ident, ident))
            db.execute("DELETE FROM artifacts WHERE user_id=? AND artifact_id=? AND status='trashed'", (owner, ident))

    def purge(self, trash_id):
        with self.trash.lock:
            with self.store.db.connection() as db:
                item = db.execute("SELECT * FROM trash_items WHERE trash_id=? AND status='purging'", (trash_id,)).fetchone()
            if not item:
                return
            try:
                with self.files.space.lock(item["user_id"]):
                    self.remove_data(item)
                with self.trash.transaction(write=True) as db:
                    self.remove_records(db, item)
                    db.execute("""UPDATE trash_items SET status='purged',display_json='{}',updated_at=?,error=NULL
                               WHERE trash_id=?""", (self.store.now(), trash_id))
            except Exception as exc:
                logger.warning("purge_pending item=%s type=%s", trash_id, type(exc).__name__)
                with self.store.db.connection(write=True) as db:
                    db.execute("""UPDATE trash_items SET error='清理未完成，服务将重试。',updated_at=?
                               WHERE trash_id=? AND status='purging'""", (self.store.now(), trash_id))

    def recover(self, *, sweep=True):
        """两份库使用 WAL。启动时核对未结束的论文移入或恢复，防止异常退出造成两边可见性不一致。"""
        with self.trash.transaction(write=True) as db:
            papers = db.execute("""SELECT p.paper_id,p.user_id,p.status,t.status AS action,t.trash_id FROM library.papers p
                JOIN trash_items t ON t.rowid=(SELECT max(rowid) FROM trash_items
                WHERE user_id=p.user_id AND resource_type='paper' AND resource_id=p.paper_id)""").fetchall()
            for p in papers:
                if p["action"] == "purged":
                    # 清理记录已提交但 RAG 侧未完成时，重新接管同一批次，禁止作为新论文出现。
                    db.execute("UPDATE library.papers SET status='trashed' WHERE paper_id=?", (p["paper_id"],))
                    db.execute("UPDATE trash_items SET status='purging' WHERE trash_id=?", (p["trash_id"],))
                if p["action"] in ("trashed","purging") and p["status"] != "trashed":
                    db.execute("UPDATE library.papers SET status='trashed' WHERE paper_id=?", (p["paper_id"],))
                elif p["action"] == "restored" and p["status"] == "trashed":
                    db.execute("""UPDATE library.papers SET status=CASE WHEN active_ingestion_id IS NULL THEN 'failed'
                               ELSE 'ready' END WHERE paper_id=?""", (p["paper_id"],))
        if sweep:
            self.sweep()

    def sweep(self):
        with self.trash.lock, self.store.db.connection(write=True) as db:
            now = self.store.now()
            db.execute("""UPDATE trash_items SET status='purging',updated_at=?
                       WHERE status='trashed' AND purge_after<=?""", (now, now))
            pending = [r[0] for r in db.execute("SELECT trash_id FROM trash_items WHERE status='purging'")]
        for ident in pending:
            self.purge(ident)

    async def hourly(self, stop):
        while not stop.is_set():
            try:
                await asyncio.to_thread(self.sweep)
                await asyncio.to_thread(lifecycle.sweep, self.trash)
            except Exception as exc:
                logger.warning("trash_sweep_failed type=%s", type(exc).__name__)
            try:
                await asyncio.wait_for(stop.wait(), timeout=3600)
            except TimeoutError:
                continue
