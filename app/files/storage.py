"""同机多进程串行提交同账号的文件，按实际占用预留空间，崩溃后核对未完成写入。"""

import hashlib
import json
import logging
import os
import shutil
from contextlib import contextmanager
from uuid import uuid4

from fastapi import HTTPException

from app.files.resource_locks import ResourceLocks
from app.files.paths import artifact, checked, files_under, private

DEFAULT_QUOTA = 2 * 1024**3
logger = logging.getLogger(__name__)


class Storage:
    def __init__(self, store, root):
        self.store, self.root = store, root.resolve()
        self.locks = ResourceLocks(store.db.path.parent, "account")

    def lock(self, owner):
        return self.locks.one(owner)

    def usage(self, owner):
        """磁盘为占用的事实来源。改名、复用、恢复和删除不会导致累计计数漂移。"""
        with self.lock(owner):
            base = private(self.root, owner)
            with self.store.db.connection() as db:
                user = db.execute("SELECT quota_bytes FROM users WHERE user_id=?", (owner,)).fetchone()
                if not user:
                    raise HTTPException(404, "账号不存在。")
                trash = {r[0] for r in db.execute("""SELECT resource_id FROM trash_items
                    WHERE user_id=? AND status IN ('trashed','restoring','purging')""", (owner,))}
                cached = {r[0] for r in db.execute("""SELECT artifact_id FROM artifacts
                    WHERE user_id=? AND expires_at IS NOT NULL AND status='available'""", (owner,))}
            amounts = dict(papers=0, artifacts=0, cache=0, temp=0, trash=0)
            count = 0
            for path in files_under(base):
                parts = path.relative_to(base).parts
                ident = path.name.split('.')[0]
                category = parts[0]
                if ident in trash or (category == "papers" and len(parts)>1 and parts[1] in trash):
                    category = "trash"
                elif category == "cache" and ident in cached:
                    count += 1
                elif category not in ("papers", "artifacts") or path.suffix == ".part" or path.name == "draft.json":
                    category = "temp"
                try:
                    amounts[category] += path.stat().st_size
                except FileNotFoundError:
                    # 批次成功后允许后台释放入库草稿。
                    if path.name != "draft.json":
                        raise
            used = sum(amounts.values())
            return dict(quota_bytes=user[0], used_bytes=used, free_bytes=max(0,user[0]-used),
                        categories=amounts, cache_count=count)

    def check(self, owner, size):
        state = self.usage(owner)
        if size > state["free_bytes"]:
            raise HTTPException(507, f"此操作需要 {size:,} 字节，剩余 {state['free_bytes']:,} 字节。请在存储管理中清理空间。")
        self.root.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(self.root).free < size:
            raise HTTPException(507, "本机磁盘可用空间不足。")

    @contextmanager
    def reserve(self, owner, size, entries=(), publish=None):
        """每个账号至多一笔短期文件写入。网络、模型调用、等待检索库均放在锁外。"""
        with self.lock(owner):
            self.check(owner, size)
            journal = json.dumps(dict(op=str(uuid4()), size=size, entries=entries, publish=publish))
            with self.store.db.connection(write=True) as db:
                changed = db.execute("""UPDATE users SET storage_pending=?
                    WHERE user_id=? AND storage_pending IS NULL""", (journal, owner))
                if not changed.rowcount:
                    raise HTTPException(409, "上次文件写入待核对，请稍后重试。")
            try:
                yield journal
            except BaseException:
                self.reconcile(owner, journal)
                raise
            else:
                if not entries:
                    self.reconcile(owner, journal)

    @staticmethod
    def finish(db, owner, journal):
        changed = db.execute("UPDATE users SET storage_pending=NULL WHERE user_id=? AND storage_pending=?",
                             (owner, journal))
        if not changed.rowcount:
            raise HTTPException(409, "文件操作已变更，请重新核对。")

    def reconcile(self, owner, expected=None):
        """成果登记和清空日志同事务。未登记的精确匹配文件可回滚，未知内容留待人工核对。"""
        with self.lock(owner):
            with self.store.db.connection() as db:
                row = db.execute("SELECT storage_pending FROM users WHERE user_id=?", (owner,)).fetchone()
                if not row or not row[0] or (expected is not None and expected != row[0]):
                    return
                for ident, kind, digest in json.loads(row[0])["entries"]:
                    if db.execute("SELECT 1 FROM artifacts WHERE artifact_id=?", (ident,)).fetchone():
                        continue
                    path = artifact(self.root, owner, ident, kind)
                    for candidate in (path, checked(path.with_name(path.name + ".part"))):
                        if not candidate.exists():
                            continue
                        with candidate.open("rb") as stream:
                            matches = hashlib.file_digest(stream, "sha256").hexdigest() == digest
                        if matches:
                            candidate.unlink()
                        else:
                            logger.warning("unexpected_unpublished_file id=%s", ident)
            with self.store.db.connection(write=True) as db:
                self.finish(db, owner, row[0])

    def recover(self, replay=None):
        with self.store.db.connection() as db:
            owners = list(db.execute("SELECT user_id,storage_pending FROM users WHERE storage_pending IS NOT NULL"))
        for row in owners:
            try:
                with self.lock(row[0]):
                    with self.store.db.connection() as db:
                        current = db.execute("SELECT storage_pending FROM users WHERE user_id=?", (row[0],)).fetchone()
                    if not current or current[0] != row[1]:
                        continue
                    info = json.loads(row[1]).get("publish")
                    if info:
                        # 由持有调度权的执行器决定如何处理未登记成果，API 重启不能代替它发布。
                        with self.store.db.connection() as db:
                            if db.execute("""SELECT 1 FROM task_outbox WHERE user_id=? AND task_id=?
                                            AND closed_at IS NULL""", (row[0], info["rid"])).fetchone():
                                continue
                        if replay:
                            replay(row[0], info, journal=row[1])
                    self.reconcile(row[0], row[1])
            except (OSError, HTTPException, ValueError):
                logger.exception("storage_recovery_pending")

    @staticmethod
    def publish(path, data, digest):
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = checked(path.with_name(path.name + ".part"))
        if path.exists():
            raise FileExistsError("文件标识冲突")
        with temp.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        with temp.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                raise OSError("暂存文件校验失败")
        temp.replace(path)
