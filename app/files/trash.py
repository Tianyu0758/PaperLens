"""单机回收站。先展示删除影响，再按账号和清单版本复核，在短事务中同步两份本地 SQLite 库。"""

import hashlib
import json
from contextlib import contextmanager
from datetime import timedelta
from threading import RLock
from uuid import uuid4

from fastapi import HTTPException

from app.accounts.auth import stamp
from app.tasks.states import BLOCKING
from app.files.trash_cleanup import Cleanup
from app.files.dependencies import dependencies

RETENTION = timedelta(hours=168)
# ?1 是当前账号，?2 是目标论文。只有被选中或实际依赖的版本会建立关联。
SESSION_USES = """(s.paper_id=?2 OR ?2 IN (SELECT value FROM json_each(s.selected_paper_ids_json))
    OR EXISTS (SELECT 1 FROM runs r WHERE r.session_id=s.session_id AND (
        ?2 IN (SELECT value FROM json_each(r.scope_snapshot_json,'$.required_paper_ids'))
        OR EXISTS (SELECT 1 FROM json_each(r.source_state_json,'$.used') u
                   WHERE json_extract(u.value,'$.paper_id')=?2)
        OR EXISTS (SELECT 1 FROM json_each(r.source_state_json,'$.reading') v
                   WHERE json_extract(v.value,'$.paper_id')=?2))))"""
FILE_USES = """(a.paper_id=?2 OR EXISTS (SELECT 1 FROM json_each(a.sources_json) f
                      WHERE json_extract(f.value,'$.paper_id')=?2))"""
OPEN = "('trashed','restoring','purging')"


def missing():
    return HTTPException(404, "找不到该项目。")


def digest(data):
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def identifiable(row):
    return {"resource_id": row["resource_id"], "resource_type": row["resource_type"]}


def item_view(row, now):
    result = {k: row[k] for k in ("trash_id", "deletion_id", "resource_type", "resource_id", "status",
                                  "trashed_at", "purge_after", "error")}
    result.update(json.loads(row["display_json"]))
    result["can_restore"] = row["status"] == "trashed" and row["purge_after"] > now
    result["can_purge"] = result["can_restore"]
    return result


class Trash:
    def __init__(self, chat):
        self.chat = chat
        self.store, self.rag = chat.store, chat.rag.service
        self.files = chat.files
        self.lock = RLock()
        self.cleanup = Cleanup(self)

    @contextmanager
    def transaction(self, write=False):
        # 仅在本机的两个数据库之间协调写入，不在事务里请求模型、浏览器或向量服务。
        with self.store.db.connection() as db:
            db.execute("ATTACH DATABASE ? AS library", (str(self.rag.store.db.path),))
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            if write:
                db.commit()

    def preview(self, owner, kind, ident):
        with self.transaction() as db:
            return self._preview(db, owner, kind, ident)

    def _preview(self, db, owner, kind, ident):
        now = self.store.now()
        blockers, warnings, related, existing = [], [], [], []
        current = {(r["resource_type"], r["resource_id"]): r for r in db.execute(
            f"SELECT * FROM trash_items WHERE user_id=? AND status IN {OPEN}", (owner,))}
        if (kind, ident) in current:
            raise missing()
        if kind == "paper":
            paper = db.execute("""SELECT * FROM library.papers WHERE user_id=? AND paper_id=?
                                AND status<>'trashed'""", (owner, ident)).fetchone()
            if not paper:
                raise missing()
            if db.execute("SELECT 1 FROM library.ingestions WHERE paper_id=? AND status='processing'",
                          (ident,)).fetchone():
                blockers.append("论文仍在入库，请等待完成。")
            root = {"resource_type": kind, "resource_id": ident, "name": paper["title"],
                    "updated_at": paper["updated_at"], "ingestion_id": paper["active_ingestion_id"]}
            warnings.append("原始 PDF、解析正文和检索索引将一起停用。单篇对话只读，多篇对话可改选其他论文。保留的成果可能仍含摘录。")
            session_filter, file_filter = SESSION_USES, FILE_USES
        elif kind == "session":
            root = None
            session_filter, file_filter = "s.session_id=?", "a.session_id=?"
            warnings.append("这段对话的问答、摘要和执行记录将一起停用。保留的文件仍可从「我的成果」打开。")
        elif kind == "artifact":
            root = None
            session_filter, file_filter = None, "a.artifact_id=?"
        else:
            raise missing()

        def include(item):
            nonlocal root
            key = item["resource_type"], item["resource_id"]
            if key == (kind, ident):
                root = item
            elif key in current:
                existing.append(item_view(current[key], now))
            else:
                related.append(item)

        sids = set()
        if session_filter:
            rows = db.execute(f"""SELECT s.*,(SELECT count(*) FROM runs WHERE session_id=s.session_id) AS turns
                                 FROM sessions s WHERE user_id=? AND {session_filter} ORDER BY s.rowid""",
                              (owner, ident))
            for row in rows:
                sids.add(row["session_id"])
                include({"resource_type":"session", "resource_id":row["session_id"], "name":row["title"],
                         "updated_at":row["updated_at"], "turns":row["turns"]})
        rows = db.execute(f"""SELECT a.*,s.title AS session_title FROM artifacts a LEFT JOIN sessions s
                              ON a.session_id=s.session_id AND s.user_id=a.user_id
                              WHERE a.user_id=? AND {file_filter} ORDER BY a.rowid DESC""", (owner, ident))
        for row in rows:
            key = ("artifact", row["artifact_id"])
            if row["status"] != "available" and key not in current:
                continue
            if row["session_id"]:
                sids.add(row["session_id"])
            item = {"resource_type":"artifact", "resource_id":row["artifact_id"], "name":row["filename"],
                    **{k: row[k] for k in ("kind", "revision", "size_bytes", "created_at", "session_title")}}
            links = db.execute("""SELECT DISTINCT s.session_id,s.title FROM sessions s,json_each(s.imports_json) g
                         WHERE s.user_id=? AND json_extract(g.value,'$.id')=?
                           AND json_extract(g.value,'$.epoch')=s.context_epoch""", (owner, row["artifact_id"])).fetchall()
            if links:
                sids.update(link[0] for link in links)
                warnings.append(row["filename"]+" 已授权给其他对话，移入后将无法读取："+"、".join(link[1] for link in links))
            if key not in current and row["kind"] == "chart":
                item["dependents"] = self.dependents(db, owner, row)
            include(item)
        if not root:
            raise missing()

        if sids:
            ids = json.dumps(sorted(sids))
            if db.execute(f"""SELECT 1 FROM runs WHERE status IN {BLOCKING}
                          AND session_id IN (SELECT value FROM json_each(?))""", (ids,)).fetchone():
                blockers.append("请先处理相关对话中的待确认请求，或等待排队和运行中的任务结束。")
            if db.execute("""SELECT 1 FROM model_switches WHERE status IN ('generating','ready')
                          AND expires_at>? AND session_id IN (SELECT value FROM json_each(?))""",
                          (now, ids)).fetchone():
                blockers.append("相关对话正在切换模型，请先确认或取消切换。")
        if kind == "artifact" and root["kind"] == "plan":
            warnings.append("已生成的 HTML 仍可播放。恢复这份源稿前，不能用它修改页面或重新渲染。")
        if kind == "artifact" and root["kind"] == "html":
            warnings.append("只停用这份 HTML。其他版本、大纲和源稿保持原样。")
        result = {"target":root, "related":related, "already_trashed":existing, "warnings":warnings,
                  "blockers":blockers}
        result["preview_version"] = digest(result)
        return result

    def dependents(self, db, owner, chart):
        """只查看同一账号的稿件，列出独立图表的引用关系。无法检查时明确提示。"""
        names = []
        for row in db.execute("SELECT * FROM artifacts WHERE user_id=? AND kind='plan' ORDER BY rowid", (owner,)):
            label = row["filename"] + ("（回收站）" if row["status"] == "trashed" else "")
            try:
                pages = [str(d["page"]) for d in dependencies(self.files, row)
                         if d["artifact_id"] == chart["artifact_id"]]
                if pages:
                    names.append(label + " 第" + "、".join(pages) + "页")
            except (HTTPException, ValueError, KeyError, TypeError):
                names.append(label + "（依赖无法核对）")
        return names

    def move(self, owner, kind, ident, request_id, version, sessions=(), files=()):
        wanted = {("session", sid) for sid in sessions} | {("artifact", aid) for aid in files}
        signature = digest([kind, ident, version, sorted(wanted)])
        with self.lock, self.transaction(write=True) as db:
            prior = db.execute("SELECT * FROM deletion_batches WHERE user_id=? AND request_id=?",
                               (owner, request_id)).fetchone()
            if prior:
                if prior["request_hash"] != signature:
                    raise HTTPException(409, "请求标识已用于其他清单。")
                return self._detail(db, owner, prior["deletion_id"])
            view = self._preview(db, owner, kind, ident)
            if version is not None and view["preview_version"] != version:
                raise HTTPException(409, "关联内容已变化，请重新打开并核对清单。")
            if view["blockers"]:
                raise HTTPException(409, view["blockers"][0])
            moving, kept = [view["target"]], []
            for item in view["related"]:
                key = item["resource_type"], item["resource_id"]
                if key in wanted:
                    moving.append(item)
                    wanted.remove(key)
                else:
                    kept.append(identifiable(item))
            if wanted:
                raise missing()
            batch = str(uuid4())
            now = self.store.clock()
            when, deadline = stamp(now), stamp(now + RETENTION)
            db.execute("""INSERT INTO deletion_batches
                       (deletion_id,user_id,request_id,target_type,target_id,request_hash,preview_version,kept_json,created_at)
                       VALUES (?,?,?,?,?,?,?,?,?)""",
                       (batch, owner, request_id, kind, ident, signature, view["preview_version"], json.dumps(kept), when))
            for item in moving:
                typ, rid = item["resource_type"], item["resource_id"]
                # 不在批次里另存正文、文件内容或被保留项目的名称。
                display = {k: v for k, v in item.items() if k in
                           ("name", "kind", "size_bytes", "revision", "turns", "created_at")}
                db.execute("""INSERT INTO trash_items
                          (trash_id,deletion_id,user_id,resource_type,resource_id,display_json,trashed_at,purge_after,
                           status,updated_at) VALUES(?,?,?,?,?,?,?,?,'trashed',?)""",
                          (str(uuid4()), batch, owner, typ, rid, json.dumps(display, ensure_ascii=False), when, deadline, when))
                if typ == "paper":
                    db.execute("UPDATE library.papers SET status='trashed',updated_at=? WHERE user_id=? AND paper_id=?",
                               (when, owner, rid))
                    db.execute("""UPDATE library.task_outbox SET closed_at=?, delivery_state='cancelled',
                               reserved_at=NULL,reserve_until=NULL,claim_token=NULL,lease_until=NULL
                               WHERE user_id=? AND task_kind='embed' AND closed_at IS NULL AND task_id IN
                               (SELECT ingestion_id FROM library.ingestions WHERE paper_id=?)""", (when,owner,rid))
                    db.execute("""UPDATE library.ingestions SET embedding_status='pending',embedding_claim=NULL
                               WHERE paper_id=? AND embedding_status='processing'""", (rid,))
                    db.execute("UPDATE sessions SET source_deleted_at=? WHERE user_id=? AND paper_id=?", (when, owner, rid))
                elif typ == "artifact":
                    db.execute("UPDATE artifacts SET status='trashed' WHERE user_id=? AND artifact_id=?", (owner, rid))
                # 对话通过 live_sessions 视图隔离，任务、消息、切换和 SSE 均复用该范围。
            return self._detail(db, owner, batch)

    def detail(self, owner, batch):
        with self.transaction() as db:
            return self._detail(db, owner, batch)

    def _detail(self, db, owner, batch):
        row = db.execute("SELECT * FROM deletion_batches WHERE user_id=? AND deletion_id=?", (owner, batch)).fetchone()
        if not row:
            raise missing()
        items = db.execute("SELECT * FROM trash_items WHERE user_id=? AND deletion_id=? ORDER BY rowid", (owner,batch))
        return {"deletion_id":batch, "status":"completed", "created_at":row["created_at"],
                "target_type":row["target_type"], "target_id":row["target_id"], "kept":json.loads(row["kept_json"]),
                "items":[item_view(item, self.store.now()) for item in items]}

    def listing(self, owner, offset, limit):
        with self.transaction() as db:
            rows = db.execute(f"""SELECT * FROM trash_items WHERE user_id=? AND status IN {OPEN}
                                  ORDER BY trashed_at DESC,deletion_id,rowid LIMIT ? OFFSET ?""", (owner, limit+1, offset))
            items = [item_view(row, self.store.now()) for row in rows]
            for item in items[:limit]:
                typ, rid = item["resource_type"], item["resource_id"]
                if typ == "paper":
                    item["retained_sessions"] = db.execute(
                        f"SELECT count(*) FROM sessions s WHERE user_id=? AND {SESSION_USES}", (owner,rid)).fetchone()[0]
                if typ in ("paper", "session"):
                    field = FILE_USES if typ == "paper" else "a.session_id=?"
                    item["retained_files"] = db.execute(
                        f"SELECT count(*) FROM artifacts a WHERE a.user_id=? AND {field}", (owner,rid)).fetchone()[0]
                if typ == "artifact" and item["kind"] == "chart":
                    chart = db.execute("SELECT * FROM artifacts WHERE user_id=? AND artifact_id=?", (owner,rid)).fetchone()
                    if chart:
                        item["dependents"] = self.dependents(db, owner, chart)
            return {"items":items[:limit], "has_more":len(items)>limit, "server_time":self.store.now()}

    def change(self, owner, ids, request_id, purge):
        """整批校验先于状态变化。清理资格先提交，再访问文件或向量索引，崩溃后可重试。"""
        ids = sorted(ids)
        with self.lock:
            with self.transaction() as db:
                prior = db.execute("SELECT * FROM trash_items WHERE user_id=? AND action_id=? ORDER BY trash_id",
                                   (owner, request_id)).fetchall()
                if prior:
                    if [r["trash_id"] for r in prior] != ids or purge != (prior[0]["status"] in ("purging","purged")):
                        raise HTTPException(409, "请求标识与上次操作不符。")
                    return {"items":[item_view(r, self.store.now()) for r in prior]}
                # 单机恢复和清理共用互斥锁。以拿到锁且首次完整核对清单的时刻判定期限，
                # 避免截止前开始的恢复因校验大文件或向量耗时而被拒绝。
                claimed_at = self.store.now()
                rows = self._available(db, owner, ids, claimed_at)
            if not purge:
                for row in rows:
                    self.cleanup.verify(row)
            with self.transaction(write=True) as db:
                rows = self._available(db, owner, ids, claimed_at)
                now = self.store.now()
                for row in rows:
                    db.execute("UPDATE trash_items SET status=?,action_id=?,updated_at=? WHERE trash_id=?",
                               ("purging" if purge else "restoring", request_id, now, row["trash_id"]))
                    if not purge:
                        self.cleanup.restore(db, row, now)
            if purge:
                for row in rows:
                    self.cleanup.purge(row["trash_id"])
            with self.transaction() as db:
                results = db.execute("SELECT * FROM trash_items WHERE user_id=? AND action_id=?", (owner,request_id))
                return {"items":[item_view(r, self.store.now()) for r in results]}

    def _available(self, db, owner, ids, claimed_at):
        rows = db.execute("""SELECT * FROM trash_items WHERE user_id=?
                             AND trash_id IN (SELECT value FROM json_each(?))""", (owner, json.dumps(ids))).fetchall()
        if len(rows) != len(ids):
            raise missing()
        if any(r["status"] != "trashed" or r["purge_after"] <= claimed_at for r in rows):
            raise HTTPException(409, "所选内容已到期或状态已变化，请刷新回收站。")
        return rows
