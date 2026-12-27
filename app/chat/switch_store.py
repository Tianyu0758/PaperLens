"""模型切换的持久化和并发控制。确认之前不修改对话绑定，不在数据库事务中请求模型。"""

import json
from datetime import timedelta
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import HTTPException
from app.chat.run_scope import compatible, dependencies, summary_sources
from pydantic import Field, model_validator

from app.accounts.auth import stamp
from app.chat.chat_schema import Identifier
from app.chat.chat_store import fingerprint, session
from app.accounts.schemas import Input
from app.tasks.states import BLOCKING
from app.tasks.calls import settle_call
from app.tasks.lease import close, require
from app.tasks.qa_calls import REJECTED
from app.tasks.capacity import available, check_backlog

LIFETIME = timedelta(minutes=15)
PENDING = ("generating", "ready")


class StartSwitch(Input):
    scope_revision: int = Field(default=1, ge=1, le=2**63-1)
    request_id: Identifier
    context_epoch: int = Field(ge=1, le=2**31-1)
    source_revision: int = Field(ge=1, le=2**31-1)
    target_config_id: Identifier
    target_revision: int = Field(ge=1, le=2**31-1)
    confirm_key_change: bool = False


class Grant(Input):
    artifact_id: Identifier
    revision: int = Field(ge=1, le=2**31-1)


class ConfirmSwitch(Input):
    authorized_artifacts: list[Grant] = Field(max_length=100)

    @model_validator(mode="after")
    def distinct(self):
        if len({g.artifact_id for g in self.authorized_artifacts}) != len(self.authorized_artifacts):
            raise ValueError("文件重复")
        return self

    def grants(self):
        return sorted([g.model_dump() for g in self.authorized_artifacts], key=lambda g: g["artifact_id"])


def close_switch(db, ident, now):
    """取消或过期时撤销执行权，已经发出的请求保留为未知。"""
    row = db.execute("""SELECT dispatch_id FROM task_outbox WHERE task_kind='switch_summary'
                        AND task_id=? AND closed_at IS NULL""", (ident,)).fetchone()
    if row:
        db.execute("""UPDATE model_calls SET state='unknown',settled_at=?
                      WHERE dispatch_id=? AND state='intent'""", (now, row[0]))
        close(db, row[0], now, cancelled=True)


def expire(db, sid, now):
    for row in db.execute("""SELECT switch_id FROM model_switches WHERE session_id=?
                             AND status='generating' AND expires_at<=?""", (sid, now)):
        close_switch(db, row[0], now)
    db.execute("""UPDATE model_switches SET status='expired',summary=''
                  WHERE session_id=? AND status IN ('generating','ready') AND expires_at<=?""", (sid, now))


def config(db, owner, ident, revision):
    row = db.execute("""SELECT c.* FROM user_model_configs c JOIN users u USING(user_id)
                     WHERE user_id=? AND config_id=? AND revision=? AND u.status='active'""",
                     (owner, ident, revision)).fetchone()
    if not row:
        raise HTTPException(409, "模型配置已变化或不可用，请刷新后重新选择。")
    return row


def label(row):
    return " · ".join((row["config_name"], row["model_name"], urlsplit(row["base_url"]).netloc))


def boundary(db, sid):
    return tuple(db.execute("""SELECT COALESCE(MAX(CASE WHEN status='completed' THEN turn_index END),0),
                                COALESCE(MAX(turn_index),0) FROM runs WHERE session_id=?""", (sid,)).fetchone())


def idle(db, chat):
    if chat["source_deleted_at"] or not chat["model_config_id"]:
        raise HTTPException(409, "无法在这段对话中切换，请在可用论文下新建对话。")
    if db.execute(f"SELECT 1 FROM runs WHERE session_id=? AND status IN {BLOCKING}",
                  (chat["session_id"],)).fetchone():
        raise HTTPException(409, "请先等待本段对话的任务结束。")


def operation(db, sid, ident):
    item = db.execute("SELECT * FROM model_switches WHERE session_id=? AND switch_id=?", (sid, ident)).fetchone()
    if not item:
        raise HTTPException(404, "切换记录不存在。")
    return item


def encoded_sources(batch):
    return json.dumps([{"paper_id":p,"ingestion_id":b} for p,b in sorted(batch.items())])


def validate(db, chat, row, batch, now):
    """调用旧模型、接收摘要和最终确认时都重新读取双方配置及对话边界。"""
    idle(db, chat)
    if row["expires_at"] <= now:
        raise HTTPException(409, "切换已过期，请重新打开对话。")
    if (row["source_epoch"] != chat["context_epoch"] or row["source_config_id"] != chat["model_config_id"]
            or json.loads(row["sources_json"] or "[]") != json.loads(encoded_sources(batch))
            or boundary(db, chat["session_id"]) != (row["through_turn"], row["last_turn"])):
        raise HTTPException(409, "对话或论文已变化，请取消本次切换。")
    source = config(db, chat["user_id"], row["source_config_id"], row["source_revision"])
    target = config(db, chat["user_id"], row["target_config_id"], row["target_revision"])
    if fingerprint(source) != chat["model_binding_hash"]:
        raise HTTPException(409, "原模型地址或名称已变化，请另建对话。")
    return source, target


def check_files(db, sid, batch, epoch, grants):
    for g in grants:
        ok = db.execute("""SELECT a.sources_json FROM artifacts a JOIN runs r USING(session_id,run_id)
                        WHERE a.session_id=? AND a.context_epoch<=?
                        AND a.status='available' AND r.status='completed' AND a.kind<>'screenshot'
                        AND a.artifact_id=? AND a.revision=?""",
                        (sid, epoch, g["artifact_id"], g["revision"])).fetchone()
        if not ok or not compatible(json.loads(ok[0] or "[]"), batch):
            raise HTTPException(409, "文件或版本已不可用，请重新核对授权范围。")


def public(row):
    value = {k: row[k] for k in ("switch_id", "source_epoch", "source_label", "target_label", "target_config_id",
             "through_turn", "last_turn", "status", "summary", "error_code", "created_at", "expires_at", "confirmed_at")}
    value["authorized_artifacts"] = json.loads(row["authorized_artifacts"])
    return value


class SwitchStore:
    def __init__(self, store):
        self.store = store
        self.db = store.db

    def recover(self):
        # 进程崩溃后无法确认供应商是否收到过请求。重新启动不重发，待用户核对的摘要仍可继续使用。
        with self.db.connection(write=True) as db:
            db.execute("""UPDATE model_switches SET status='unknown',error_code='interrupted' WHERE status='generating'
                          AND NOT EXISTS (SELECT 1 FROM task_outbox WHERE task_kind='switch_summary'
                                          AND task_id=model_switches.switch_id AND closed_at IS NULL)""")
            db.execute("""UPDATE model_switches SET status='expired',summary=''
                       WHERE status='ready' AND expires_at<=?""", (self.store.now(),))

    def state(self, owner, sid, ident=None):
        with self.db.connection(write=True) as db:
            session(db, owner, sid)
            expire(db, sid, self.store.now())
            if ident:
                return public(operation(db, sid, ident))
            rows = db.execute("""SELECT switch_id,source_epoch,source_label,target_label,last_turn,status,
                                  json_array_length(authorized_artifacts) AS count
                                  FROM model_switches WHERE session_id=? AND status='confirmed'
                                  ORDER BY source_epoch""", (sid,)).fetchall()
            last = db.execute("""SELECT switch_id,status,error_code,created_at FROM model_switches
                                 WHERE session_id=? ORDER BY rowid DESC LIMIT 1""", (sid,)).fetchone()
            return {"history": [dict(r) for r in rows], "last": dict(last) if last else None}

    @staticmethod
    def existing(db, sid, data):
        prior = db.execute("SELECT * FROM model_switches WHERE session_id=? AND request_id=?",
                           (sid, data.request_id)).fetchone()
        if prior and (prior["source_epoch"], prior["source_revision"], prior["target_config_id"],
                      prior["target_revision"]) != (data.context_epoch, data.source_revision, data.target_config_id,
                                                    data.target_revision):
            raise HTTPException(409, "该请求标识已用于另一次模型切换。")
        return prior

    def prepare(self, owner, sid, data):
        with self.db.connection() as db:
            chat = session(db, owner, sid)
            prior = self.existing(db, sid, data)
            return chat["paper_id"], prior["switch_id"] if prior else None

    def reserve(self, owner, sid, data, paper, batch):
        if isinstance(batch, str):
            batch = {paper:batch}
        with self.db.connection(write=True) as db:
            chat = session(db, owner, sid)
            prior = self.existing(db, sid, data)
            if prior:
                return prior["switch_id"], False
            idle(db, chat)
            now = self.store.clock()
            expire(db, sid, stamp(now))
            if self.store.managed_modes:
                check_backlog(db, owner, "agent", stamp(now))
                if not available(db, owner, "agent", stamp(now)):
                    raise HTTPException(429, "当前模型任务已满，请稍后再切换。")
            if db.execute("SELECT 1 FROM model_switches WHERE session_id=? AND status IN ('generating','ready')",
                          (sid,)).fetchone():
                raise HTTPException(409, "已有切换正在进行，请先查看或取消。")
            if (chat["context_epoch"] != data.context_epoch or chat["paper_id"] != paper
                    or chat["scope_revision"] != data.scope_revision):
                raise HTTPException(409, "对话已变化，请刷新。")
            if chat["model_config_id"] == data.target_config_id:
                raise HTTPException(409, "请选择另一套模型配置。")
            source = config(db, owner, chat["model_config_id"], data.source_revision)
            target = config(db, owner, data.target_config_id, data.target_revision)
            if fingerprint(source) != chat["model_binding_hash"]:
                raise HTTPException(409, "旧模型已不可用，请新建对话。")
            if data.source_revision != chat["model_config_revision"] and not data.confirm_key_change:
                raise HTTPException(409, "请先确认使用更新后的旧模型凭证。")
            through, last = boundary(db, sid)
            if not through:
                raise HTTPException(409, "尚无成功的问答可供总结，请直接新建对话。")
            ident = str(uuid4())
            db.execute("""INSERT INTO model_switches
                (switch_id,session_id,request_id,source_epoch,source_config_id,source_revision,source_label,
                 target_config_id,target_revision,target_label,ingestion_id,through_turn,last_turn,status,
                 created_at,expires_at,sources_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'generating',?,?,?)""",
                (ident, sid, data.request_id, data.context_epoch, source["config_id"], data.source_revision,
                 label(source), data.target_config_id, data.target_revision, label(target),
                 next(iter(batch.values())) if len(batch)==1 else None, through, last,
                 stamp(now), stamp(now+LIFETIME), encoded_sources(batch)))
            if "agent" in self.store.managed_modes:
                self.store.queue.enqueue(db, "switch_summary", ident)
            return ident, True

    def input(self, owner, sid, ident, batch):
        with self.db.connection() as db:
            db.execute("BEGIN")
            chat = session(db, owner, sid)
            row = operation(db, sid, ident)
            if row["status"] != "generating":
                return None
            source, _ = validate(db, chat, row, batch, self.store.now())
            allowed = batch
            reuse = compatible(summary_sources(db, chat), allowed)
            pairs = db.execute("""SELECT r.turn_index,r.question,m.message_json,r.source_state_json,r.scope_snapshot_json FROM runs r
                                  JOIN messages m USING(session_id,run_id)
                                  WHERE r.session_id=? AND r.context_epoch=? AND r.status='completed'
                                    AND r.turn_index>? AND r.turn_index<=? AND m.scope='main'
                                    AND m.role='ai' AND m.visible=1 ORDER BY r.turn_index""",
                               (sid, row["source_epoch"], chat["summary_through_turn"] if reuse else 0, row["through_turn"]))
            content = {"已有摘要": chat["context_summary"] if reuse else "",
                       "成功问答": [[r["turn_index"], r["question"], json.loads(r["message_json"])["content"]]
                                    for r in pairs if compatible(dependencies(r), allowed)]}
            if not content["已有摘要"] and not content["成功问答"]:
                raise HTTPException(409, "当前范围没有可交接的历史。")
            return source, content

    def claimed_session(self, lease):
        with self.db.connection() as db:
            db.execute("BEGIN")
            return self.store.queue.check(db, lease, self.store.now())["session_id"]

    def ready(self, owner, sid, ident, batch, summary, lease=None, call_id=None):
        with self.db.connection(write=True) as db:
            chat = session(db, owner, sid)
            row = operation(db, sid, ident)
            if row["status"] != "generating":
                return
            validate(db, chat, row, batch, self.store.now())
            if lease:
                now = self.store.now()
                self.store.queue.check(db, lease, now)
                settle_call(db, lease, now, call_id, result_ref="switch:"+ident)
                close(db, lease.dispatch_id, now)
            db.execute("UPDATE model_switches SET status='ready',summary=? WHERE switch_id=?", (summary, ident))

    def fail(self, ident, code, unknown=False, lease=None):
        with self.db.connection(write=True) as db:
            if lease:
                now = self.store.now()
                require(db, lease, now)
                call = db.execute("""SELECT call_id FROM model_calls WHERE dispatch_id=? AND state='intent'""",
                                  (lease.dispatch_id,)).fetchone()
                unknown = bool(call) and code not in REJECTED
                if unknown:
                    db.execute("UPDATE model_calls SET state='unknown',settled_at=? WHERE call_id=?", (now, call[0]))
                elif call:
                    settle_call(db, lease, now, call[0], error_code=code)
                close(db, lease.dispatch_id, now)
            db.execute("""UPDATE model_switches SET status=?,error_code=? WHERE switch_id=? AND status='generating'""",
                       ("unknown" if unknown else "failed", code, ident))

    def cancel(self, owner, sid, ident):
        with self.db.connection(write=True) as db:
            session(db, owner, sid)
            row = operation(db, sid, ident)
            if row["status"] == "confirmed":
                raise HTTPException(409, "已经确认过的切换不能取消。")
            close_switch(db, ident, self.store.now())
            db.execute("""UPDATE model_switches SET status='cancelled',summary=''
                       WHERE switch_id=? AND status IN ('generating','ready')""", (ident,))
            return public(operation(db, sid, ident))

    def confirm(self, owner, sid, ident, grants, batch):
        with self.db.connection(write=True) as db:
            chat = session(db, owner, sid)
            row = operation(db, sid, ident)
            if row["status"] == "confirmed":
                if grants != json.loads(row["authorized_artifacts"]):
                    raise HTTPException(409, "切换已经完成，无法追加授权。")
                return public(row)
            if row["status"] != "ready":
                raise HTTPException(409, "摘要尚未就绪或本次切换已结束。")
            now = self.store.now()
            _, target = validate(db, chat, row, batch, now)
            check_files(db, sid, batch, chat["context_epoch"], grants)
            sources = encoded_sources(batch)
            db.execute("""UPDATE sessions SET summary_sources_json=?,model_config_id=?,model_config_revision=?,model_binding_hash=?,
                       context_epoch=context_epoch+1,imports_json='[]',focus_task_id=NULL,focus_revision=focus_revision+1,
                       context_summary=?,summary_through_turn=?,updated_at=?
                       WHERE session_id=?""", (sources, target["config_id"], target["revision"], fingerprint(target),
                                              row["summary"], row["through_turn"], now, sid))
            db.execute("""UPDATE model_switches SET status='confirmed',authorized_artifacts=?,confirmed_at=?,sources_json=?
                       WHERE switch_id=?""", (json.dumps(grants), now, sources, ident))
            return public(operation(db, sid, ident))
