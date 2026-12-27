"""持久化对话、执行尝试、可见消息和进度。跨表写入共用短事务，事务里不请求外部服务。"""

import hashlib
import json
from uuid import uuid4

from fastapi import HTTPException

from app import observability as obs
from app.accounts.auth import stamp
from app.chat.chat_schema import Attempt, Question
from app.db.database import Database
from app.chat.run_scope import Snapshot, SourceState, Target, compatible, dependencies, summary_sources

from app.tasks.calls import settle_call
from app.tasks.capacity import check_backlog, available
from app.tasks.lease import close, current, guard_run
from app.chat import task_focus
from app.routing.entry import execution_mode, route_source
from app.tasks.outbox import Outbox
from app.tasks.states import BLOCKING, IN_FLIGHT, TERMINAL, event, status_event

SESSION_FIELDS = """session_id,paper_id,title,model_config_id,model_config_revision,
                    context_epoch,created_at,updated_at,source_deleted_at,scope_mode,scope_revision,
                    selected_paper_ids_json,focus_paper_id"""
RUN_QUERY = """SELECT r.*,s.user_id,
    CASE WHEN r.ingestion_id IS NOT NULL THEN json_extract(r.scope_snapshot_json,'$.targets[0].paper_id') END AS paper_id,
    (SELECT max(seq) FROM run_events WHERE run_id=r.run_id) AS last_event_seq
    FROM runs r JOIN live_sessions s USING(session_id) WHERE s.user_id=?"""


def session(db, owner, sid):
    item = db.execute("SELECT * FROM live_sessions WHERE user_id=? AND session_id=?", (owner, sid)).fetchone()
    if item is None:
        raise HTTPException(404, "对话不存在")
    return item


def run(db, owner, rid):
    item = db.execute(RUN_QUERY + " AND r.run_id=?", (owner, rid)).fetchone()
    if item is None:
        raise HTTPException(404, "任务不存在")
    return item


def public_session(item):
    result = {key.strip(): item[key.strip()] for key in SESSION_FIELDS.split(",")}
    result["selected_paper_ids"] = json.loads(result.pop("selected_paper_ids_json"))
    return result


def public_run(db, row, *, detail=True):
    item = dict(row)
    del item["user_id"]
    item.pop("checkpoint_json", None)
    item.pop("presentation_spec_json", None)
    item.pop("route_snapshot_json", None)
    item.pop("decision_json", None)
    snapshot = item.pop("scope_snapshot_json")
    state = item.pop("source_state_json")
    if detail:
        item["scope_snapshot"] = json.loads(snapshot) if snapshot else None
        item["source_state"] = json.loads(state) if state else None
    result = json.loads(item.pop("result_json"))
    if detail:
        if item["mode"] == "agent":
            result["artifact_ids"] = [r[0] for r in db.execute(
                """SELECT artifact_id FROM artifacts WHERE user_id=? AND session_id=?
                   AND run_id=? AND status='available' ORDER BY rowid""",
                (row["user_id"], row["session_id"], row["run_id"]))]
        if item["status"] == "completed":
            answer = db.execute("""SELECT message_json FROM messages WHERE run_id=? AND role='ai'
                                AND visible=1""", (item["run_id"],)).fetchone()
            result["answer"] = json.loads(answer[0])["content"]
        item["result"] = result
        from app.tasks.plans import summary
        item["plan"] = summary(db, row["run_id"])
    return item


def fingerprint(config):
    value = json.dumps([config["base_url"], config["model_name"]])
    return hashlib.sha256(value.encode()).hexdigest()


def message(db, sid, rid, role, text, now):
    mid = str(uuid4())
    index = db.execute("SELECT count(*) FROM messages WHERE run_id=?", (rid,)).fetchone()[0]
    db.execute("""INSERT INTO messages
               (message_id,session_id,run_id,sequence_index,scope,native_id,role,message_json,visible,created_at)
               VALUES(?,?,?,?,'main',?,?,?,1,?)""",
               (mid, sid, rid, index, mid, role,
                json.dumps({"content": text}, ensure_ascii=False), now))


def existing(db, sid, data, question, mode, retry):
    prior = db.execute("SELECT * FROM runs WHERE session_id=? AND request_id=?", (sid, data.request_id)).fetchone()
    if prior is not None:
        fields = ("question", "mode", "retry_of", "model_config_id", "model_config_revision", "context_epoch")
        expected = (question, mode, retry, data.model_config_id, data.model_config_revision, data.context_epoch)
        snap = json.loads(prior["scope_snapshot_json"] or "{}")
        if (tuple(prior[key] for key in fields) != expected
                or data.scope_revision != snap.get("scope_revision", 1)
                or data.strategy != snap.get("requested_strategy", "auto")
                or sorted(data.target_paper_ids) != snap.get("requested_ids", [])):
            raise HTTPException(409, "同一个请求标识已用于不同内容，请核对本次提交。")
        return prior["run_id"]


class ChatStore:
    def __init__(self, database: Database, clock, *, managed_modes=()):
        # 默认仍走原来的本机执行器。模拟投递必须显式指定接管的模式。
        self.managed_modes = frozenset(managed_modes)
        self.queue = Outbox(database, clock)
        self.db = database
        self.clock = clock

    def now(self):
        return stamp(self.clock())

    @staticmethod
    def _check_visible(db, owner, ids):
        if db.execute("""SELECT 1 FROM trash_items WHERE user_id=? AND resource_type='paper'
                       AND resource_id IN (SELECT value FROM json_each(?)) AND status<>'restored'""",
                      (owner, json.dumps(list(ids)))).fetchone():
            raise HTTPException(409, "论文已移入回收站或已彻底删除。")

    def create(self, owner, selection, title):
        with self.db.connection(write=True) as db:
            self._check_visible(db, owner, selection.selected_paper_ids or [selection.focus_paper_id])
            now, sid = self.now(), str(uuid4())
            db.execute("""INSERT INTO sessions
                       (session_id,user_id,paper_id,title,custom_title,created_at,updated_at,
                        scope_mode,selected_paper_ids_json,focus_paper_id)
                       VALUES(?,?,?,?,?,?,?,?,?,?)""",
                       (sid, owner, selection.single, title or "新对话", int(bool(title)), now, now,
                        selection.scope_mode, json.dumps(selection.selected_paper_ids), selection.focus_paper_id))
            return public_session(session(db, owner, sid))

    def change_scope(self, owner, sid, selection):
        with self.db.connection(write=True) as db:
            chat = session(db, owner, sid)
            if chat["source_deleted_at"] or chat["scope_revision"] != selection.scope_revision:
                raise HTTPException(409, "会话只读或范围已变更，请刷新。")
            self._check_visible(db, owner, selection.selected_paper_ids or [selection.focus_paper_id])
            if db.execute("SELECT 1 FROM runs WHERE session_id=? AND status='needs_confirmation'", (sid,)).fetchone():
                raise HTTPException(409, "请先处理待确认的模型请求。")
            if db.execute("""SELECT 1 FROM model_switches WHERE session_id=? AND status IN ('generating','ready')
                             AND expires_at>?""", (sid, self.now())).fetchone():
                raise HTTPException(409, "请先确认或取消当前的模型切换。")
            db.execute("""UPDATE sessions SET scope_mode=?,selected_paper_ids_json=?,focus_paper_id=?,
                       focus_task_id=NULL,focus_revision=focus_revision+1,
                       paper_id=?,scope_revision=scope_revision+1,updated_at=?,context_summary='',
                       summary_through_turn=0,summary_sources_json=NULL WHERE session_id=?""",
                       (selection.scope_mode, json.dumps(selection.selected_paper_ids), selection.focus_paper_id,
                        selection.single, self.now(), sid))
            return public_session(session(db, owner, sid))

    def sessions(self, owner, paper, limit, offset):
        with self.db.connection() as db:
            sql = f"SELECT {SESSION_FIELDS} FROM sessions WHERE user_id=? AND session_id IN (SELECT session_id FROM live_sessions WHERE user_id=?)"
            args = [owner, owner]
            if paper:
                sql += " AND (? IN (SELECT value FROM json_each(selected_paper_ids_json)) OR focus_paper_id=?)"
                args.append(paper)
                args.append(paper)
            # 时间戳相同时优先显示后创建的记录，避免按随机 UUID 排到旧对话后面。
            rows = db.execute(sql + " ORDER BY updated_at DESC,rowid DESC LIMIT ? OFFSET ?", (*args, limit, offset))
            return {"sessions": [public_session(row) for row in rows]}

    def get(self, owner, sid):
        with self.db.connection() as db:
            db.execute("BEGIN")
            row = session(db, owner, sid)
            item = public_session(row)
            item["focus_task"] = task_focus.describe(db, row, self.now())
            item["binding_status"] = "unbound"
            if row["model_config_id"]:
                config = db.execute("SELECT * FROM user_model_configs WHERE user_id=? AND config_id=?",
                                    (owner, row["model_config_id"])).fetchone()
                if not config or fingerprint(config) != row["model_binding_hash"]:
                    item["binding_status"] = "unavailable"
                elif config["revision"] != row["model_config_revision"]:
                    item["binding_status"] = "key_changed"
                else:
                    item["binding_status"] = "bound"
            return item

    def rename(self, owner, sid, title):
        with self.db.connection(write=True) as db:
            db.execute("""UPDATE sessions SET title=?,custom_title=1,updated_at=?
                       WHERE user_id=? AND session_id=?""", (title, self.now(), owner, sid))
            return public_session(session(db, owner, sid))

    def messages(self, owner, sid, before, limit):
        with self.db.connection() as db:
            db.execute("BEGIN")
            chat = session(db, owner, sid)
            turns = db.execute("""SELECT turn_index FROM runs WHERE session_id=? AND turn_index<?
                               ORDER BY turn_index DESC LIMIT ?""", (sid, before or 2**63-1, limit+1)).fetchall()
            items = []
            cursor = None
            if turns:
                low = turns[:limit][-1][0]
                cursor = low if len(turns) > limit else None
                rows = db.execute("""SELECT m.message_id,m.run_id,m.role,m.message_json,m.created_at,
                                  r.turn_index,r.mode,r.status,r.wait_for_batch,r.retry_of,r.context_epoch,r.model_name_snapshot,
                                  r.error,r.result_json FROM messages m JOIN runs r USING(run_id,session_id)
                                  WHERE m.session_id=? AND m.visible=1 AND m.scope='main'
                                  AND r.turn_index BETWEEN ? AND ? ORDER BY r.turn_index,m.sequence_index""",
                                  (sid, low, turns[0][0]))
                for row in rows:
                    item = dict(row)
                    item["content"] = json.loads(item.pop("message_json"))["content"]
                    item["role"] = "user" if row["role"] == "human" else "assistant"
                    result = json.loads(item.pop("result_json"))
                    if item["role"] == "assistant":
                        item["citations"] = result.get("citations", [])
                    items.append(item)
            return {"session_id": sid, "messages": items, "next_before_turn": cursor,
                    "focus_task": task_focus.describe(db, chat, self.now())}

    def runs(self, owner, sid, limit, offset):
        with self.db.connection() as db:
            session(db, owner, sid)
            rows = db.execute(RUN_QUERY + " AND r.session_id=? ORDER BY turn_index DESC LIMIT ? OFFSET ?",
                              (owner, sid, limit, offset))
            return {"runs": [public_run(db, row, detail=False) for row in rows]}

    def detail(self, owner, rid):
        with self.db.connection() as db:
            return public_run(db, run(db, owner, rid))

    def prepare(self, owner, sid, data: Attempt, retry):
        """先按登录身份查重。已受理请求即使论文或配置后来变动也不再次调度。"""
        with self.db.connection() as db:
            if retry:
                old = run(db, owner, retry)
                sid, question, mode = old["session_id"], old["question"], old["mode"]
                if old["status"] == "needs_confirmation":
                    if not data.confirm_charge:
                        raise HTTPException(409, "请先确认重试可能再次计费。")
                    if old["context_epoch"] != data.context_epoch or data.scope_revision != json.loads(
                            old["scope_snapshot_json"] or "{}").get("scope_revision", 1):
                        raise HTTPException(409, "原模型或范围已改变，请结束本轮并重新提问。")
                elif old["status"] not in ("failed", "interrupted"):
                    raise HTTPException(409, "只有失败或中断的任务可以重试。")
            else:
                assert isinstance(data, Question)
                question, mode = data.question, execution_mode(data.question, data.mode)
            chat = session(db, owner, sid)
            prior = existing(db, sid, data, question, mode, retry)
            if not prior:
                if chat["context_epoch"] != data.context_epoch or (retry and old["context_epoch"] != data.context_epoch):
                    raise HTTPException(409, "当前模型阶段已变更，请重新打开对话。")
                if chat["scope_revision"] != data.scope_revision:
                    raise HTTPException(409, "论文范围已更改，请刷新后确认。")
                if chat["source_deleted_at"] or (not chat["paper_id"] and chat["scope_mode"] == "selected"
                                                and not json.loads(chat["selected_paper_ids_json"])):
                    raise HTTPException(409, "源论文不可用，只能查看历史。")
            return sid, question, mode, dict(chat), prior

    def accept(self, owner, sid, data, retry, question, mode, paper, batch, waiting=False, snapshot=None):
        if snapshot is None:
            snapshot = Snapshot(scope_revision=data.scope_revision, scope_mode="selected", coverage="required",
                                targets=[Target(paper_id=paper, ingestion_id=batch)], required_paper_ids=[paper])
        with self.db.connection(write=True) as db:
            chat = session(db, owner, sid)
            prior = existing(db, sid, data, question, mode, retry)
            if prior:
                return prior, False
            self._check_visible(db, owner, snapshot.pairs)
            if (chat["context_epoch"] != data.context_epoch or chat["scope_revision"] != snapshot.scope_revision
                    or chat["source_deleted_at"]):
                raise HTTPException(409, "对话已变化，请刷新。")
            if db.execute("""SELECT 1 FROM model_switches WHERE session_id=? AND status IN ('generating','ready')
                             AND expires_at>?""", (sid, self.now())).fetchone():
                raise HTTPException(409, "请先确认或取消当前的模型切换。")
            if retry:
                old = run(db, owner, retry)
                if old["status"] == "needs_confirmation":
                    if not data.confirm_charge or db.execute(
                            "SELECT 1 FROM runs WHERE session_id=? AND wait_for_batch=1", (sid,)).fetchone():
                        raise HTTPException(409, "请核对费用并先处理后续排队任务。")
                    previous = json.loads(old["scope_snapshot_json"] or "{}")
                    if (old["context_epoch"] != data.context_epoch or old["model_config_id"] != data.model_config_id
                            or old["model_config_revision"] != data.model_config_revision
                            or previous.get("targets") != snapshot.model_dump(mode="json")["targets"]):
                        raise HTTPException(409, "模型或来源已变化，请结束本轮并重新提问。")
                    self._resolve(db, old)
                elif old["error_code"] == "charge_acknowledged" and data.confirm_charge:
                    raise HTTPException(409, "这条待确认任务已处理，刷新后查看结果。")
            if db.execute("SELECT 1 FROM runs WHERE session_id=? AND status='needs_confirmation'", (sid,)).fetchone():
                raise HTTPException(409, "请先处理待确认的模型请求。")
            if not waiting and db.execute(f"SELECT 1 FROM runs WHERE session_id=? AND status IN {BLOCKING}", (sid,)).fetchone():
                raise HTTPException(409, "这段对话还有任务在运行，请稍后再发。")
            config = db.execute("SELECT * FROM user_model_configs WHERE user_id=? AND config_id=?",
                                (owner, data.model_config_id)).fetchone()
            if not config:
                raise HTTPException(404, "模型配置不存在。")
            if config["revision"] != data.model_config_revision:
                raise HTTPException(409, "模型配置已更新，请刷新后确认。")
            binding = fingerprint(config)
            if chat["model_config_id"]:
                if chat["model_config_id"] != data.model_config_id or chat["model_binding_hash"] != binding:
                    raise HTTPException(409, "这段对话已绑定其他模型，请新建对话。")
                if chat["model_config_revision"] != data.model_config_revision and not data.confirm_key_change:
                    raise HTTPException(409, "请先确认使用更新后的凭证。")
            now, rid = self.now(), str(uuid4())
            if self.managed_modes:
                check_backlog(db, owner, mode, now)
            turn = db.execute("SELECT COALESCE(max(turn_index),0)+1 FROM runs WHERE session_id=?", (sid,)).fetchone()[0]
            title = chat["title"]
            if turn == 1 and not chat["custom_title"]:
                line = " ".join(question.split())
                title = line if len(line) <= 42 else line[:41].rstrip() + "…"
            db.execute("""UPDATE sessions SET title=?,updated_at=?,model_config_id=?,model_config_revision=?,
                       model_binding_hash=? WHERE session_id=? AND user_id=?""",
                       (title, now, data.model_config_id, data.model_config_revision, binding, sid, owner))
            stage = "等待论文版本切换" if waiting else "已提交"
            db.execute("""INSERT INTO runs(run_id,session_id,request_id,turn_index,question,mode,model_config_id,
                       model_config_revision,model_name_snapshot,context_epoch,ingestion_id,status,stage,retry_of,created_at,wait_for_batch,
                       scope_snapshot_json,source_state_json)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,'queued',?,?,?,?,?,?)""",
                       (rid, sid, data.request_id, turn, question, mode, data.model_config_id, data.model_config_revision,
                        config["model_name"], data.context_epoch, batch, stage, retry, now, int(waiting),
                        snapshot.model_dump_json(), SourceState().model_dump_json()))
            source = route_source(question) if not retry and data.mode == "auto" else None
            if retry and old["route_source"]:
                task_focus.retry_route(db, chat, old, run(db,owner,rid), now)
            elif source:
                task_focus.freeze_route(db, chat, rid, source, data.focus_run_id)
            else:
                task_focus.bind(db, chat, run(db, owner, rid), now, retry, getattr(data, "focus_run_id", None))
            message(db, sid, rid, "human", question, now)
            event(db, rid, "run.queued", now, stage=stage)
            if mode in self.managed_modes:
                self.queue.enqueue(db, mode, rid)
            if snapshot.skipped:
                event(db, rid, "scope.skipped", now, available=len(snapshot.targets),
                      stage=f"可检索 {len(snapshot.targets)} 篇，跳过 {len(snapshot.skipped)} 篇",
                      skipped=[s.model_dump() for s in snapshot.skipped])
            return rid, True

    def events(self, owner, rid, cursor):
        with self.db.connection() as db:
            db.execute("BEGIN")
            current = run(db, owner, rid)
            if cursor > current["last_event_seq"]:
                raise HTTPException(400, "事件游标超过任务进度。")
            rows = db.execute("""SELECT * FROM run_events WHERE run_id=? AND seq>? ORDER BY seq LIMIT 50""",
                              (rid, cursor))
            events = [{"run_id": rid, "seq": row["seq"], "event": row["event_type"],
                       "data": json.loads(row["payload_json"]), "created_at": row["created_at"]} for row in rows]
            for item in events:
                aid = item["data"].get("artifact_id")
                if aid and not db.execute("""SELECT 1 FROM artifacts WHERE user_id=? AND run_id=?
                                          AND artifact_id=? AND status='available'""", (owner, rid, aid)).fetchone():
                    item["data"] = {"stage": "文件已移入回收站或已彻底删除"}
            return events, current["status"] in TERMINAL

    def cancel(self, owner, rid):
        """排队直接撤销，运行中立即拦截新操作，待执行者退出后再释放。"""
        with self.db.connection(write=True) as db:
            row = run(db, owner, rid)
            if row["status"] in ("cancelled", "cancel_requested") or row["error_code"] == "cancelled":
                return
            if row["status"] not in IN_FLIGHT:
                raise HTTPException(409, "任务已结束。")
            now = self.now()
            task = current(db, rid)
            db.execute("UPDATE runs SET cancel_requested_at=? WHERE run_id=?", (now, rid))
            if row["status"] == "running":
                status_event(db, rid, "cancel_requested", "已请求取消，等待当前操作结束", now)
            else:
                if task:
                    close(db, task["dispatch_id"], now, cancelled=True)
                status_event(db, rid, "cancelled", "已取消", now, code="cancelled")

    def resolve(self, owner, rid):
        with self.db.connection(write=True) as db:
            row = run(db, owner, rid)
            if row["error_code"] == "charge_acknowledged":
                return
            self._resolve(db, row)

    def _resolve(self, db, row):
        if row["status"] != "needs_confirmation":
            raise HTTPException(409, "当前任务无需确认。")
        status_event(db, row["run_id"], "interrupted", "已结束本次尝试", self.now(),
                     code="charge_acknowledged", error="已结束本次尝试，原请求仍可能计费。")

    def cancel_waiter(self, owner, rid):
        """开始执行和取消共用 SQLite 写事务，取消成功后执行器不能再领取。"""
        with self.db.connection(write=True) as db:
            row = run(db, owner, rid)
            if row["error_code"] == "cancelled":
                return
            if not row["wait_for_batch"] or row["status"] != "queued":
                raise HTTPException(409, "该任务已不在等待队列，无法取消。")
            now = self.now()
            db.execute("""UPDATE runs SET wait_for_batch=0,status='interrupted',stage='已取消排队',
                       error_code='cancelled',error='已取消等待，未调用模型。',finished_at=? WHERE run_id=?""",
                       (now, rid))
            task = current(db,rid)
            if task:
                close(db,task["dispatch_id"],now,cancelled=True)
            event(db, rid, "run.interrupted", now, stage="已取消排队", error_code="cancelled")

    def waiters(self):
        """每段对话只取最早一轮。上轮提交终态后，下一轮才能构建历史。"""
        with self.db.connection() as db:
            return [dict(r) for r in db.execute(f"""
                SELECT r.run_id,r.scope_snapshot_json,s.user_id FROM runs r
                JOIN sessions s USING(session_id)
                WHERE r.wait_for_batch=1 AND NOT EXISTS (
                    SELECT 1 FROM task_outbox WHERE task_id=r.run_id AND task_kind=r.mode AND closed_at IS NULL
                ) AND NOT EXISTS (
                    SELECT 1 FROM runs earlier WHERE earlier.session_id=r.session_id
                    AND earlier.turn_index<r.turn_index AND earlier.status IN {BLOCKING})
                ORDER BY r.created_at,r.rowid""")]

    def claimed_job(self, lease):
        """只从当前账号的业务记录恢复任务，队列消息不提供模型配置或论文内容。"""
        with self.db.connection() as db:
            db.execute("BEGIN")
            self.queue.check(db, lease, self.now())
            job = task_focus.execution_job(db, run(db, lease.owner, lease.task_id))
            job["lease"] = lease
            return job

    def start(self, owner, rid):
        with self.db.connection(write=True) as db:
            row = run(db, owner, rid)
            if row["status"] != "queued" or current(db,rid):
                return None
            if row["wait_for_batch"] and db.execute(
                f"""SELECT 1 FROM runs WHERE session_id=? AND turn_index<? AND status IN {BLOCKING}""",
                (row["session_id"], row["turn_index"])
            ).fetchone():
                return None
            now = self.now()
            if self.managed_modes and not available(db, owner, row["mode"], now):
                return False  # 仍在排队，调用方稍后重新竞争名额。
            db.execute("UPDATE runs SET status='running',wait_for_batch=0,stage='开始处理',started_at=? WHERE run_id=?", (now, rid))
            event(db, rid, "run.started", now, stage="开始处理")
            return dict(task_focus.execution_job(db, row), started_at=now)

    def step(self, rid, stage, kind="stage.changed", *, lease=None, **counts):
        with self.db.connection(write=True) as db:
            guard_run(db, rid, self.now(), lease)
            if not db.execute("UPDATE runs SET stage=? WHERE run_id=? AND status='running'", (stage, rid)).rowcount:
                raise HTTPException(409, "任务已结束。")
            event(db, rid, kind, self.now(), stage=stage, **counts)

    def tool_pair(self, job, scope, parent, call, summary):
        """隐藏的工具请求和结果成对提交。只保留调用名称与结果摘要，不写入推理、脚本或服务商报文。"""
        rid = job["run_id"]
        with self.db.connection(write=True) as db:
            guard_run(db, rid, self.now(), job.get("lease"))
            row = run(db, job["user_id"], rid)
            if row["status"] != "running":
                raise HTTPException(409, "任务已结束。")
            start = db.execute("SELECT count(*) FROM messages WHERE run_id=?", (rid,)).fetchone()[0]
            now = self.now()
            for i, (role, content) in enumerate([("ai", {"name":call["function"]["name"]}), ("tool", summary)]):
                db.execute("""INSERT INTO messages (message_id,session_id,run_id,sequence_index,scope,parent_call_id,
                           native_id,role,message_json,visible,created_at) VALUES(?,?,?,?,?,?,?,?,?,0,?)""",
                           (str(uuid4()), row["session_id"], rid, start+i, scope, parent, role+"-"+call["id"], role,
                            json.dumps({"tool_call_id":call["id"], **content}, ensure_ascii=False), now))

    def finish(self, rid, *, answer=None, citations=None, code=None, error=None, interrupted=False,
               lease=None, call_id=None, presentation_result=None):
        """同一事务结算最终付费调用、保存回答和事件、释放调度。"""
        with self.db.connection(write=True) as db:
            row = db.execute("SELECT * FROM runs WHERE run_id=?", (rid,)).fetchone()
            if not row or row["status"] in TERMINAL or (row["status"] == "queued" and not interrupted):
                return False
            now = self.now()
            guard_run(db, rid, now, lease)
            cancelled = row["status"] == "cancel_requested"
            unknown = False
            if lease:
                if not cancelled:
                    self.queue.check(db, lease, now)
                if call_id and answer and not (code or interrupted or cancelled):
                    settle_call(db, lease, now, call_id, result_ref="answer:"+rid)
                unknown = db.execute("""UPDATE model_calls SET state='unknown',settled_at=?
                    WHERE dispatch_id=? AND state IN ('intent','unknown')""", (now,lease.dispatch_id)).rowcount
            if unknown:
                status, stage, code = "needs_confirmation", "等待费用确认", "unknown_call"
                error = "模型可能已收到请求并计费，尚未取得可核实的结果。"
                if db.execute("""SELECT 1 FROM model_calls WHERE dispatch_id=? AND state='unknown'
                                AND error_code LIKE '%.output_limit'""", (lease.dispatch_id,)).fetchone():
                    error = "模型达到输出上限，结果被截断，未交付完整内容。重试可能再次计费。"
            elif cancelled:
                status, stage, code, error = "cancelled", "已取消", "cancelled", None
            elif interrupted:
                status, stage = "interrupted", "执行中断"
            elif code:
                status, stage = "failed", "处理失败"
            else:
                if not answer or not answer.strip():
                    raise ValueError("回答为空")
                status, stage = "completed", "回答已保存"
                message(db, row["session_id"], rid, "ai", answer, now)
            result = {"citations": citations or []} if status == "completed" else {}
            if status == "completed" and presentation_result:
                result.update(presentation_result)
            db.execute("UPDATE runs SET result_json=?,checkpoint_json=NULL WHERE run_id=?", (json.dumps(result), rid))
            db.execute("UPDATE sessions SET updated_at=? WHERE session_id=?", (now, row["session_id"]))
            status_event(db, rid, status, stage, now, code=code, error=error)
            if lease:
                # 在提交边界复查一次，写入过程跨过租约截止点时回滚整组结果。
                guard_run(db, rid, self.now(), lease)
                close(db, lease.dispatch_id, now, cancelled=cancelled)
        # 只在写事务成功提交后标记最终状态。
        obs.mark(status=status, error=code)
        return True

    def session_sources(self, owner, sid):
        with self.db.connection() as db:
            chat = session(db, owner, sid)
            ids = {r["paper_id"] for r in summary_sources(db, chat)}
            if chat["focus_paper_id"]:
                ids.add(chat["focus_paper_id"])
            for row in db.execute("""SELECT scope_snapshot_json,source_state_json FROM runs
                                    WHERE session_id=? AND status='completed'""", (sid,)):
                ids.update(item["paper_id"] for item in dependencies(row))
            return sorted(ids)

    def busy(self, owner, paper, batch):
        """按论文和版本配对判断占用，历史会话当前选择不参与旧任务判定。"""
        with self.db.connection() as db:
            if db.execute("""SELECT 1 FROM sessions s JOIN model_switches m USING(session_id)
                            WHERE s.user_id=? AND m.status='generating' AND EXISTS (
                              SELECT 1 FROM json_each(m.sources_json) f WHERE json_extract(f.value,'$.paper_id')=?
                              AND json_extract(f.value,'$.ingestion_id')=?)""",
                          (owner, paper, batch)).fetchone():
                return True
            for row in db.execute(f"""SELECT scope_snapshot_json,source_state_json FROM runs JOIN sessions USING(session_id)
                                    WHERE user_id=? AND status IN {IN_FLIGHT}""", (owner,)):
                if not row[0]:
                    continue
                snap = Snapshot.model_validate_json(row[0])
                state = SourceState.model_validate_json(row[1] or "{}")
                if any(t.paper_id == paper and t.ingestion_id == batch
                       for t in (*snap.required, *state.reading, *state.used)):
                    return True
            return False

    def interrupt_active(self):
        with self.db.connection() as db:
            ids = db.execute(f"""SELECT run_id FROM runs WHERE status IN {IN_FLIGHT} AND wait_for_batch=0
                AND NOT EXISTS (SELECT 1 FROM task_outbox WHERE task_id=runs.run_id
                AND task_kind=runs.mode AND closed_at IS NULL)""").fetchall()
        for row in ids:
            self.finish(row[0], interrupted=True, code="interrupted", error="服务中断，请确认后重试。")

    def track(self, job, state):
        with self.db.connection(write=True) as db:
            self._check_visible(db, job["user_id"], [t.paper_id for t in state.reading + state.used])
            guard_run(db, job["run_id"], self.now(), job.get("lease"))
            updated = db.execute("UPDATE runs SET source_state_json=? WHERE run_id=? AND status='running'",
                                 (state.model_dump_json(), job["run_id"]))
            if not updated.rowcount:
                raise HTTPException(409, "任务已结束。")

    def history(self, job, allowed):
        with self.db.connection() as db:
            db.execute("BEGIN")
            chat = session(db, job["user_id"], job["session_id"])
            sources = summary_sources(db, chat)
            reuse = (chat["scope_revision"] == job["sources"].snap.scope_revision and compatible(sources, allowed))
            before = chat["summary_through_turn"] if reuse else 0
            used = {s["paper_id"] for s in sources} if reuse else set()
            rows = db.execute("""SELECT r.turn_index,r.question,m.message_json,r.source_state_json,r.scope_snapshot_json FROM runs r
                        JOIN messages m USING(session_id,run_id)
                        WHERE r.session_id=? AND r.context_epoch=? AND r.status='completed'
                        AND r.turn_index>? AND r.turn_index<? AND m.scope='main' AND m.role='ai' AND m.visible=1
                        ORDER BY r.turn_index""", (job["session_id"], job["context_epoch"],
                                                  before, job["turn_index"]))
            pairs = []
            for row in rows:
                refs = dependencies(row)
                if compatible(refs, allowed):
                    pairs.append((row["turn_index"], row["question"], json.loads(row["message_json"])["content"]))
                    used.update(s["paper_id"] for s in refs)
            return chat["context_summary"] if reuse else "", before, pairs, used

    def recent_tools(self, job):
        """追问时按对读取最近八次主助手操作的摘要，排除子助手、旧论文批次、失败任务及已压缩轮次。"""
        with self.db.connection() as db:
            rows = db.execute("""
                SELECT r.turn_index, r.scope_snapshot_json,r.source_state_json, a.message_json AS request, t.message_json AS result
                FROM sessions s JOIN runs r USING(session_id)
                JOIN messages t ON r.run_id=t.run_id AND t.scope='main' AND t.role='tool'
                JOIN messages a ON a.run_id=t.run_id AND a.scope='main' AND a.role='ai'
                    AND a.visible=0 AND a.sequence_index=t.sequence_index-1
                WHERE s.user_id=? AND s.session_id=? AND s.context_epoch=? AND r.context_epoch=s.context_epoch
                  AND r.ingestion_id=? AND r.status='completed' AND r.turn_index>s.summary_through_turn
                  AND r.turn_index<? ORDER BY r.turn_index DESC,t.sequence_index DESC LIMIT 8
            """, (job["user_id"], job["session_id"], job["context_epoch"], job["ingestion_id"],
                  job["turn_index"])).fetchall()
        actions = []
        for row in reversed(rows):
            if not compatible(dependencies(row), job["sources"].pairs):
                continue
            request, result = json.loads(row["request"]), json.loads(row["result"])
            if request["tool_call_id"] == result.pop("tool_call_id"):
                actions.append({"turn":row["turn_index"], "tool":request["name"], **result})
        return actions

    def summarize(self, job, before, through, summary):
        with self.db.connection(write=True) as db:
            guard_run(db, job["run_id"], self.now(), job.get("lease"))
            sources = job["sources"]
            updated = db.execute("""UPDATE sessions SET context_summary=?,summary_through_turn=?,summary_sources_json=?
                       WHERE user_id=? AND session_id=? AND context_epoch=? AND scope_revision=?
                       AND EXISTS (SELECT 1 FROM runs WHERE run_id=? AND status='running')""",
                       (summary, through, json.dumps([t.model_dump() for t in sources.state.used]), job["user_id"],
                        job["session_id"], job["context_epoch"], sources.snap.scope_revision, job["run_id"]))
            return bool(updated.rowcount)
