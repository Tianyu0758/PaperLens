"""成果按账号独立保存。本人下载与 Agent 读取分开授权，文件名仅用于展示，磁盘地址全部由服务器生成。"""

import hashlib
import json
import re
from datetime import datetime, timedelta
from app.accounts.auth import stamp
from app.files.paths import artifact
from app.chat import working_memory
from app.files.storage import Storage
from app.tasks.lease import guard_run
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response

from app.accounts.auth import AuthError
from app.chat.chat_store import event, run, session

TYPES = {
    "plan": ("application/json", ".slides.json"),
    "outline": ("text/markdown", ".md"),
    "html": ("text/html", ".html"),
    "report": ("application/json", ".check.json"),
    "screenshot": ("image/png", ".png"),
    "chart": ("image/png", ".png"),
    "csv": ("text/csv", ".csv"),
    "data": ("application/json", ".json"),
    "text": ("text/plain", ".txt"),
}
MAX_BYTES = 40 * 1024 * 1024
SELECT = """SELECT a.*,r.status AS run_status FROM artifacts a LEFT JOIN runs r
            ON r.run_id=a.run_id AND r.session_id=a.session_id
            WHERE a.user_id=? AND a.status='available'"""


def public(row):
    return {k: row[k] for k in ("artifact_id", "session_id", "run_id", "paper_id", "kind", "filename",
                               "media_type", "size_bytes", "deck_id", "revision", "created_at", "run_status", "expires_at")}


def missing():
    return HTTPException(404, "成果不存在或不可用。")


class Artifacts:
    def __init__(self, store, storage):
        self.store = store
        self.storage = storage.resolve()
        self.space = Storage(store, self.storage)

    def _path(self, owner, ident):
        with self.store.db.connection() as db:
            row = db.execute("SELECT kind,layout FROM artifacts WHERE user_id=? AND artifact_id=?",
                             (owner, ident)).fetchone()
        if not row:
            raise missing()
        return artifact(self.storage, owner, ident, row["kind"], row["layout"])

    def discard_pending(self, job):
        """接管时仅清理该任务尚未登记的文件。已登记版本的发布与日志清空是原子操作。"""
        owner = job["user_id"]
        with self.space.lock(owner):
            with self.store.db.connection() as db:
                self.store.queue.check(db, job["lease"], self.store.now())
                pending = db.execute("SELECT storage_pending FROM users WHERE user_id=?", (owner,)).fetchone()[0]
            if pending and (json.loads(pending).get("publish") or {}).get("rid") == job["run_id"]:
                self.space.reconcile(owner, pending)

    def register(self, job, entries, *, deck=None, revision=1, source=None):
        """同一次输出全部登记成功后才发布事件。只接收程序生成的文件类型和名称。"""
        owner, rid = job["user_id"], job["run_id"]
        saved, journal = [], []
        plan = None
        for kind, stem, data in entries:
            mime, suffix = TYPES[kind]
            if not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", stem) or not 0 < len(data) <= MAX_BYTES:
                raise ValueError("无效的成果名称或大小")
            ident = str(uuid4())
            digest = hashlib.sha256(data).hexdigest()
            dependencies = []
            if kind == "plan":
                plan = ident
                dependencies = [{"artifact_id": s["image_artifact_id"], "page": i}
                                for i, s in enumerate(json.loads(data)["slides"], 1) if s.get("image_artifact_id")]
            parent = plan if kind == "outline" and plan else source
            journal.append((ident, kind, digest))
            saved.append((ident, kind, stem + suffix, mime, len(data), digest, parent, json.dumps(dependencies)))
        info = dict(rid=rid, deck=deck, revision=revision, saved=saved, created=self.store.now())
        lease = job.get("lease")
        with self.space.reserve(owner, sum(r[4] for r in saved), journal, info) as operation:
            with self.store.db.connection() as db:
                guard_run(db, rid, self.store.now(), lease)
                if lease:
                    self.store.queue.check(db, lease, self.store.now())
                self._check_task(db, run(db, owner, rid))
            for (ident, kind, digest), (_, _, data) in zip(journal, entries, strict=True):
                self.space.publish(artifact(self.storage, owner, ident, kind), data, digest)
            return self._commit(owner, **info, journal=operation, lease=lease)

    def replay(self, owner, info, *, journal):
        """仅对登记前意外退出、整组校验通过且原授权有效的输出补登。"""
        for ident, kind, name, mime, size, digest, parent, deps in info["saved"]:
            path = artifact(self.storage, owner, ident, kind)
            if not path.is_file() or path.stat().st_size != size:
                return
            with path.open("rb") as src:
                if hashlib.file_digest(src, "sha256").hexdigest() != digest:
                    return
        try:
            self._commit(owner, **info, journal=journal)
        except HTTPException:
            # 任务已取消或权限已变，按未发布的写入回滚。
            return

    def _commit(self, owner, rid, deck, revision, saved, created, *, journal, lease=None):
        plan = any(row[1] == "plan" for row in saved)
        with self.store.db.connection(write=True) as db:
            if not db.execute("SELECT 1 FROM users WHERE user_id=? AND status='active'", (owner,)).fetchone():
                raise missing()
            task = run(db, owner, rid)
            guard_run(db, rid, self.store.now(), lease)
            if lease:
                self.store.queue.check(db, lease, self.store.now())
            self._check_task(db, task)
            now = created
            if plan:
                counters = json.loads(session(db, owner, task["session_id"])["revisions_json"])
                if counters.get(deck, 0) >= revision:
                    raise HTTPException(409, "版本已更新，请重试。")
                counters[deck] = revision
                db.execute("UPDATE sessions SET revisions_json=? WHERE session_id=?",
                           (json.dumps(counters), task["session_id"]))
            used = json.loads(task["source_state_json"] or "{}").get("used")
            sources = used or json.loads(task["scope_snapshot_json"])["targets"]
            result = []
            checkpoint = json.loads(task["checkpoint_json"] or "{}")
            for ident, kind, name, mime, size, digest, parent, deps in saved:
                key = None
                if deck:
                    key = f"{deck}:{revision}:{parent or 'new'}:{kind}"
                    if kind == "screenshot":
                        key += ":" + name
                if lease and kind == "outline" and plan and parent:
                    # 与两份文件同事务登记，覆盖文件已发布但阶段状态还未推进的窗口。
                    draft = db.execute("""SELECT p.version,p.delivery FROM run_plans p
                        JOIN run_stages s USING(run_id,version)
                        WHERE p.run_id=? AND s.stage_id='draft' AND s.status='running'
                        AND p.version=(SELECT max(version) FROM run_plans WHERE run_id=?)""",
                        (rid,rid)).fetchone()
                    if draft and draft["delivery"] in ("outline","html"):
                        checkpoint["delivery"] = dict(plan=parent, outline=ident, deck=deck,
                            revision=revision, version=draft["version"], target=draft["delivery"])
                if lease and kind == "html":
                    checkpoint["delivery"] = dict(plan=parent, html=ident, deck=deck, revision=revision)
                if lease and kind == "report" and checkpoint.get("delivery", {}).get("html") == parent:
                    checkpoint["delivery"]["report"] = ident
                expiry = stamp(datetime.fromisoformat(now) + timedelta(days=7)) if kind == "screenshot" else None
                db.execute("""INSERT INTO artifacts (artifact_id,user_id,session_id,run_id,paper_id,
                        ingestion_id,context_epoch,kind,filename,media_type,size_bytes,sha256,deck_id,
                        revision,source_artifact_id,created_at,sources_json,dependencies_json,layout,expires_at,output_key)
                        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,2,?,?)""",
                           (ident, owner, task["session_id"], rid, task["paper_id"], task["ingestion_id"],
                            task["context_epoch"], kind, name, mime, size, digest, deck, revision, parent, now,
                            json.dumps(sources), deps, expiry, key))
                if kind == "plan" and deck:
                    working_memory.write(db, task, deck, ident, now)
                event(db, rid, "artifact.created", now, stage="已保存 " + name, artifact_id=ident, kind_name=kind)
                result.append(public(db.execute(SELECT+" AND a.artifact_id=?", (owner,ident)).fetchone()))
            guard_run(db, rid, self.store.now(), lease)
            if lease:
                self.store.queue.check(db, lease, self.store.now())
                db.execute("UPDATE runs SET checkpoint_json=? WHERE run_id=?", (json.dumps(checkpoint), rid))
            self.space.finish(db, owner, journal)
            return result

    @staticmethod
    def _check_task(db, task):
        chat = session(db, task["user_id"], task["session_id"])
        if (task["status"] != "running" or task["mode"] != "agent"
                or chat["context_epoch"] != task["context_epoch"] or chat["source_deleted_at"]):
            raise missing()

    def _query(self, db, owner, *, job=None, sid=None, rid=None):
        sql = SELECT + " AND (a.expires_at IS NULL OR a.expires_at>?)"
        args = [owner, self.store.now()]
        if job:
            current = run(db, owner, job["run_id"])
            self._check_task(db, current)
            sid = current["session_id"]
            # 同会话模型切换与跨会话逐文件授权均受本轮论文批次约束。
            imports = session(db, owner, sid)["imports_json"]
            sql += """ AND a.kind<>'screenshot' AND ((a.session_id=? AND (a.context_epoch=? OR EXISTS (
                          SELECT 1 FROM model_switches s, json_each(s.authorized_artifacts) g
                          WHERE s.session_id=a.session_id AND s.status='confirmed'
                            AND s.source_epoch=? AND a.context_epoch<=s.source_epoch
                            AND json_extract(g.value,'$.artifact_id')=a.artifact_id
                            AND json_extract(g.value,'$.revision')=a.revision)))
                          OR EXISTS (SELECT 1 FROM json_each(?) g WHERE
                              json_extract(g.value,'$.epoch')=? AND json_extract(g.value,'$.id')=a.artifact_id
                              AND json_extract(g.value,'$.revision')=a.revision AND a.session_id<>?))
                      AND json_array_length(a.sources_json)>0
                      AND NOT EXISTS (SELECT 1 FROM json_each(a.sources_json) src WHERE NOT EXISTS (
                          SELECT 1 FROM json_each(?) target WHERE
                          json_extract(target.value,'$.paper_id')=json_extract(src.value,'$.paper_id') AND
                          json_extract(target.value,'$.ingestion_id')=json_extract(src.value,'$.ingestion_id')))
                      AND (a.run_id=? OR r.status='completed')"""
            sources = job["sources"]
            visible = sources.active()
            pairs = [t.model_dump() for t in sources.snap.targets if t.paper_id in visible]
            args.extend([sid, current["context_epoch"], current["context_epoch"]-1, imports,
                         current["context_epoch"], sid, json.dumps(pairs), current["run_id"]])
            sid = None
        if sid is not None:
            session(db, owner, sid)
            sql += " AND a.session_id=?"
            args.append(sid)
        if rid is not None:
            run(db, owner, rid)
            sql += " AND a.run_id=?"
            args.append(rid)
        return sql, args

    def list_for(self, owner, *, job=None, sid=None, rid=None, limit=50, offset=0):
        with self.store.db.connection() as db:
            db.execute("BEGIN")
            sql, args = self._query(db, owner, job=job, sid=sid, rid=rid)
            rows = db.execute(sql + " ORDER BY a.created_at DESC,a.rowid DESC LIMIT ? OFFSET ?", (*args, limit, offset))
            return [public(row) for row in rows]

    def candidates(self, owner, sid, batch, offset, limit):
        """只向本人列出同一论文批次中能交给工具的成果。截图仅供本人查看。"""
        with self.store.db.connection() as db:
            db.execute("BEGIN")
            sql, args = self._query(db, owner, sid=sid)
            rows = db.execute(sql + """ AND json_array_length(a.sources_json)>0
                            AND NOT EXISTS (SELECT 1 FROM json_each(a.sources_json) src WHERE NOT EXISTS (
                                SELECT 1 FROM json_each(?) t WHERE t.key=json_extract(src.value,'$.paper_id')
                                AND t.value=json_extract(src.value,'$.ingestion_id')))
                            AND r.status='completed' AND a.kind<>'screenshot'
                             ORDER BY a.created_at DESC,a.rowid DESC LIMIT ? OFFSET ?""",
                              (*args, json.dumps(batch), limit, offset))
            return [public(row) for row in rows]

    def granted(self, job):
        """只列出本阶段获准读取的旧文件标识及名称。不会在模型请求中自动附加文件内容。"""
        with self.store.db.connection() as db:
            db.execute("BEGIN")
            sql, args = self._query(db, job["user_id"], job=job)
            rows = db.execute(sql + " AND (a.context_epoch<? OR a.session_id<>?) ORDER BY a.rowid DESC", (*args, job["context_epoch"], job["session_id"]))
            return [{key: row[key] for key in ("artifact_id", "kind", "filename", "revision")} for row in rows]

    def read(self, owner, ident, *, job=None, kind=None):
        with self.space.lock(owner):
            return self._read(owner, ident, job, kind)

    def _read(self, owner, ident, job, kind):
        with self.store.db.connection() as db:
            db.execute("BEGIN")
            sql, args = self._query(db, owner, job=job)
            row = db.execute(sql + " AND a.artifact_id=?", (*args, ident)).fetchone()
            if not row or (kind and row["kind"] != kind):
                raise missing()
        try:
            path = artifact(self.storage, owner, ident, row["kind"], row["layout"])
            if not path.is_file() or path.stat().st_size != row["size_bytes"]:
                raise missing()
            data = path.read_bytes()
        except OSError:
            raise missing() from None
        if hashlib.sha256(data).hexdigest() != row["sha256"]:
            raise missing()
        if job:
            sources = job["sources"]
            ids = {r["paper_id"] for r in json.loads(row["sources_json"])}
            with sources.papers.batch_guard(owner, ids):
                if set(sources.active(ids)) != ids:
                    raise missing()
                sources.end(ids)
        return public(row), data

    def next_revision(self, job, deck_id):
        with self.store.db.connection() as db:
            counters = json.loads(session(db, job["user_id"], job["session_id"])["revisions_json"])
            return counters.get(deck_id, 0) + 1


def artifact_router(files: Artifacts):
    router = APIRouter()

    def owner(request: Request):
        uid = request.app.state.auth.current(request.cookies.get("pl_session"), touch=True).account.user_id
        if request.headers.get("X-PaperLens-Account", uid) != uid:
            raise AuthError(401, "账号已切换，请重新打开成果。")
        return uid

    @router.get("/artifacts")
    def all_files(uid: str = Depends(owner), limit: int = Query(50, ge=1, le=200),
                  offset: int = Query(0, ge=0, le=10000000)):
        return {"artifacts": files.list_for(uid, limit=limit, offset=offset)}

    @router.get("/sessions/{sid}/artifacts")
    def conversation(sid: str, uid: str = Depends(owner), run_id: str | None = None, limit: int = Query(100, ge=1, le=200),
                     offset: int = Query(0, ge=0, le=10000000)):
        return {"artifacts": files.list_for(uid, sid=sid, rid=run_id, limit=limit, offset=offset)}

    @router.get("/artifacts/{ident}")
    def download(ident: str, uid: str = Depends(owner)):
        info, data = files.read(uid, ident)
        return Response(data, media_type=info["media_type"],
                        headers={"Content-Disposition": 'attachment; filename="' + info["filename"] + '"'})

    @router.get("/artifacts/{ident}/preview")
    def preview(ident: str, uid: str = Depends(owner)):
        _, data = files.read(uid, ident, kind="html")
        digest = re.search(rb"script-src 'sha256-([A-Za-z0-9+/=]{44})'", data[:2000])
        if not digest:
            raise missing()
        # 模板自身另有脚本哈希限制。这里也禁止同源权限、网络、弹窗、表单和外部嵌套。
        return Response(data, media_type="text/html", headers={
            "Content-Security-Policy": f"sandbox allow-scripts; default-src 'none'; script-src 'sha256-{digest[1].decode()}'; "
                                       "style-src 'unsafe-inline'; img-src data:; base-uri 'none'; "
                                       "form-action 'none'; frame-ancestors 'self'",
            "Referrer-Policy": "no-referrer",
        })

    return router
