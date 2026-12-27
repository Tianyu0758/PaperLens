"""两个 SQLite 库的发件箱操作。投递层只拿调度标识，业务记录决定账号与任务类型。"""

from datetime import timedelta
import json
from uuid import uuid4

from app.accounts.auth import stamp, utcnow
from .capacity import available
from .lease import Lease, LostLease, close, require
from .states import BLOCKING, event, status_event

RUNS = ("qa", "agent")
AGENT = (*RUNS, "switch_summary")
CATALOG = ("ingest", "embed")


def parent(db, kind, task_id):
    """仅通过固定查询定位父记录，拒绝已停用账号、回收站内容和跨库伪造。"""
    if kind in RUNS:
        return db.execute("""SELECT r.*,s.user_id FROM runs r JOIN live_sessions s USING(session_id)
            JOIN users u ON s.user_id=u.user_id WHERE r.run_id=? AND r.mode=? AND u.status='active'
            AND s.context_epoch=r.context_epoch AND s.source_deleted_at IS NULL""", (task_id, kind)).fetchone()
    if kind == "switch_summary":
        return db.execute("""SELECT m.*,s.user_id FROM model_switches m JOIN live_sessions s USING(session_id)
            JOIN users u ON s.user_id=u.user_id WHERE m.switch_id=? AND u.status='active'
            AND s.context_epoch=m.source_epoch AND s.source_deleted_at IS NULL""", (task_id,)).fetchone()
    if kind in CATALOG:
        return db.execute("""SELECT i.*,p.user_id,p.active_ingestion_id,p.pending_ingestion_id
            FROM ingestions i JOIN papers p USING(paper_id) WHERE i.ingestion_id=? AND p.status<>'trashed'""",
            (task_id,)).fetchone()
    raise ValueError("未知任务类型")


def _config_valid(db, kind, task):
    config, revision = (("model_config_id", "model_config_revision") if kind in RUNS
                        else ("source_config_id", "source_revision"))
    return bool(db.execute("""SELECT 1 FROM user_model_configs
        WHERE config_id=? AND user_id=? AND revision=?""",
        (task[config], task["user_id"], task[revision])).fetchone())


def _ready(db, kind, row, now, *, releasing=False):
    if kind in RUNS:
        if row["status"] not in ("queued","retry_wait","recovering") or (row["wait_for_batch"] and not releasing):
            return False
        if db.execute(f"""SELECT 1 FROM runs WHERE session_id=? AND turn_index<? AND status IN {BLOCKING}""",
                      (row["session_id"], row["turn_index"])).fetchone():
            return False
        return _config_valid(db, kind, row)
    if kind == "switch_summary":
        return row["status"] == "generating" and row["expires_at"] > now and _config_valid(db, kind, row)
    if kind == "ingest":
        return row["status"] == "processing" and row["stage"] != "registered"
    return (row["status"] == "ready" and row["ingestion_id"] in
            (row["active_ingestion_id"], row["pending_ingestion_id"]) and
            (row["embedding_status"] == "pending" or
             (row["embedding_status"] == "failed" and row["embedding_next_retry_at"]
              and row["embedding_next_retry_at"] <= now)))


class Outbox:
    """模拟发布与后续 Redis 发布共用这组短事务，不持有事务等待网络。"""

    def __init__(self, database, clock=utcnow):
        self.db, self.clock = database, clock
        self.kinds = AGENT if database.name == "agent" else CATALOG

    def enqueue(self, db, kind, task_id, *, blocked=False):
        """必须在创建业务记录的同一写事务调用。重复投递不新建调度。"""
        if kind not in self.kinds or not db.in_transaction:
            raise ValueError("任务类别或事务不匹配")
        task = parent(db, kind, task_id)
        if not task:
            raise ValueError("任务不存在或已失效")
        existing = db.execute("""SELECT dispatch_id,closed_at FROM task_outbox
            WHERE task_kind=? AND task_id=? ORDER BY attempt_no DESC LIMIT 1""", (kind,task_id)).fetchone()
        if existing:
            if existing["closed_at"] is not None:
                raise ValueError("任务已关闭，请使用新请求")
            return existing["dispatch_id"]
        now = self.clock()
        deadline = None
        if kind in RUNS:
            if task["status"] != "queued":
                raise ValueError("只接收排队任务")
            blocked = blocked or bool(task["wait_for_batch"])
            deadline = stamp(now + timedelta(minutes=5 if kind == "qa" else 15))
        elif kind == "switch_summary":
            deadline = task["expires_at"]
        elif kind == "ingest" and task["stage"] == "registered":
            blocked = True
        return self._insert(db, kind, task_id, task["user_id"], stamp(now), deadline, blocked=blocked)

    @staticmethod
    def _insert(db, kind, task_id, owner, now, deadline, *, blocked=False, attempt=1,
                epoch=1, execution_deadline=None, available=None):
        ident = str(uuid4())
        db.execute("""INSERT INTO task_outbox(dispatch_id,task_kind,task_id,user_id,attempt_no,stream,
            delivery_state,available_at,execution_epoch,created_at,queue_deadline,execution_deadline)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (ident, kind, task_id, owner, attempt, "agent" if kind=="switch_summary" else kind,
             "blocked" if blocked else "pending",available or now,epoch,now,deadline,execution_deadline))
        return ident

    def reserve(self, ident):
        """短期占用名额。到期前不能二次预留，已开跑的任务受总期限约束。"""
        with self.db.connection(write=True) as db:
            clock = self.clock()
            now = stamp(clock)
            if self.kinds == CATALOG:
                item = db.execute("SELECT * FROM task_outbox WHERE dispatch_id=? AND closed_at IS NULL",
                                  (ident,)).fetchone()
                if not item:
                    return False
                kind = item["task_kind"]
                task = parent(db, kind, item["task_id"])
                if not task or task["user_id"] != item["user_id"] or not _ready(db, kind, task, now):
                    return False
                occupied = db.execute("""SELECT count(*) FROM task_outbox WHERE task_kind=?
                    AND closed_at IS NULL AND (claim_token IS NOT NULL OR reserve_until>?)""", (kind, now))
                if occupied.fetchone()[0] >= (2 if kind == "ingest" else 1):
                    return False
            if self.kinds == AGENT:
                item = db.execute("SELECT * FROM task_outbox WHERE dispatch_id=? AND closed_at IS NULL",
                                  (ident,)).fetchone()
                if not item:
                    return False
                if item["task_kind"] in RUNS:
                    task = parent(db, item["task_kind"], item["task_id"])
                    if (not task or task["user_id"] != item["user_id"] or
                            not _ready(db, item["task_kind"], task, now) or
                            not available(db, item["user_id"], item["task_kind"], now)):
                        return False
            result = db.execute("""UPDATE task_outbox SET reserved_at=?,reserve_until=?,
                delivery_state='publishing',publish_attempts=publish_attempts+1
                WHERE dispatch_id=? AND closed_at IS NULL AND claim_token IS NULL
                AND delivery_state IN ('pending','publishing','published') AND available_at<=?
                AND (reserve_until IS NULL OR reserve_until<=?)
                AND (coalesce(execution_deadline,queue_deadline) IS NULL
                     OR coalesce(execution_deadline,queue_deadline)>?)""",
                (now,stamp(clock+timedelta(seconds=30)),ident,now,now,now))
            return bool(result.rowcount)

    def published(self, ident, stream_id):
        """允许消费者比发布回写先到，迟到的回写不能复活已关闭的调度。"""
        with self.db.connection(write=True) as db:
            return bool(db.execute("""UPDATE task_outbox SET delivery_state='published',stream_id=?,published_at=?
                WHERE dispatch_id=? AND closed_at IS NULL AND delivery_state='publishing'""",
                (stream_id,stamp(self.clock()),ident)).rowcount)

    def claim(self, ident, kind, task_id):
        if kind not in self.kinds:
            return None
        with self.db.connection(write=True) as db:
            clock = self.clock()
            now = stamp(clock)
            row = db.execute("""SELECT * FROM task_outbox WHERE dispatch_id=? AND task_kind=? AND task_id=?
                AND delivery_state IN ('publishing','published') AND closed_at IS NULL AND claim_token IS NULL
                AND reserve_until>? AND available_at<=? AND (coalesce(execution_deadline,queue_deadline)
                IS NULL OR coalesce(execution_deadline,queue_deadline)>?)""",
                (ident,kind,task_id,now,now,now)).fetchone()
            if row is None:
                return None
            task = parent(db,kind,task_id)
            if not task or task["user_id"] != row["user_id"] or not _ready(db,kind,task,now):
                return None
            lease = Lease(ident,kind,task_id,row["user_id"],row["execution_epoch"],str(uuid4()))
            deadline = row["execution_deadline"]
            if not deadline and kind in AGENT:
                deadline = stamp(clock+timedelta(seconds=900))
                if kind == "switch_summary":
                    deadline = min(deadline,task["expires_at"])
            result = db.execute("""UPDATE task_outbox SET reserved_at=NULL,reserve_until=NULL,
                claim_token=?,lease_until=?,execution_deadline=? WHERE dispatch_id=?
                AND closed_at IS NULL AND claim_token IS NULL AND reserve_until>?""",
                (lease.token,stamp(clock+timedelta(seconds=60)),deadline,ident,now))
            if not result.rowcount:
                return None
            if kind in RUNS:
                db.execute("""UPDATE runs SET status='running',stage='开始处理',
                    started_at=coalesce(started_at,?) WHERE run_id=?""", (now,task_id))
                event(db,task_id,"run.started",now,stage="开始处理")
            elif kind == "embed":
                db.execute("""UPDATE ingestions SET embedding_claim=?,embedding_status='processing',
                    embedding_retry_count=embedding_retry_count+(embedding_status='failed'),embedding_error=NULL,
                    embedding_next_retry_at=NULL,embedding_updated_at=? WHERE ingestion_id=?""",
                    (lease.token,now,task_id))
            return lease

    def renew(self, lease):
        with self.db.connection(write=True) as db:
            clock = self.clock()
            try:
                self.check(db, lease, stamp(clock))
            except LostLease:
                return False
            db.execute("UPDATE task_outbox SET lease_until=? WHERE dispatch_id=?",
                       (stamp(clock+timedelta(seconds=60)),lease.dispatch_id))
            return True

    @staticmethod
    def check(db, lease, now):
        require(db,lease,now)
        task = parent(db,lease.kind,lease.task_id)
        if not task or task["user_id"] != lease.owner:
            raise LostLease()
        if lease.kind in AGENT and not _config_valid(db, lease.kind, task):
            raise LostLease()
        if lease.kind in RUNS and task["status"] != "running":
            raise LostLease()
        if lease.kind == "switch_summary" and task["status"] != "generating":
            raise LostLease()
        if lease.kind == "embed" and (task["embedding_claim"] != lease.token or
                task["ingestion_id"] not in (task["active_ingestion_id"], task["pending_ingestion_id"])):
            raise LostLease()
        if lease.kind == "ingest" and task["status"] != "processing":
            raise LostLease()
        return task

    def unblock(self, db, ident, *, papers=None):
        """调用方须持有相关论文锁并在同一事务内完成 PDF 或批次校验。"""
        row = db.execute("SELECT * FROM task_outbox WHERE dispatch_id=? AND closed_at IS NULL",
                         (ident,)).fetchone()
        if not row or row["delivery_state"] != "blocked":
            return False
        task = parent(db,row["task_kind"],row["task_id"])
        if not task or task["user_id"] != row["user_id"] or not _ready(
                db, row["task_kind"], task, stamp(self.clock()), releasing=True):
            return False
        if row["task_kind"] in RUNS and task["wait_for_batch"]:
            from app.chat.run_scope import Snapshot
            snapshot = Snapshot.model_validate_json(task["scope_snapshot_json"])
            if papers is None or not snapshot.ready(papers):
                return False
            db.execute("UPDATE runs SET wait_for_batch=0 WHERE run_id=?", (row["task_id"],))
        # 文件或新批次的准备时间单列，等待投递的计时从解除阻塞开始。
        db.execute("UPDATE task_outbox SET delivery_state='pending',available_at=? WHERE dispatch_id=?",
                   (stamp(self.clock()), ident))
        return True

    def recover(self, ident, *, retry_safe=False):
        """租约过期后对账。只对可验证的安全步骤续办，不推断服务商是否收费。"""
        with self.db.connection(write=True) as db:
            clock = self.clock()
            now = stamp(clock)
            row = db.execute("""SELECT * FROM task_outbox WHERE dispatch_id=? AND closed_at IS NULL
                AND (lease_until<=? OR coalesce(execution_deadline,queue_deadline)<=?)""",
                (ident,now,now)).fetchone()
            if not row:
                return None
            kind,tid = row["task_kind"],row["task_id"]
            task = parent(db,kind,tid)
            # 只有已结算路由或仍与调用台账一致的阶段记录可以自动接管。
            if kind == "agent" and task and task["route_source"] == "model":
                checkpoint = json.loads(task["checkpoint_json"] or "{}")
                calls = db.execute("SELECT step_key,state FROM model_calls WHERE run_id=?", (tid,)).fetchall()
                from .research_checkpoint import settled
                if settled(checkpoint, calls):
                    retry_safe = True
                if calls and all(c["state"] == "succeeded" and c["step_key"] in ("route-1","route-2")
                                 and c["step_key"] in checkpoint for c in calls):
                    retry_safe = True
            # 账号停用或模型撤销后只允许对账和收尾，避免过期任务永久占住会话。
            if kind in AGENT and not task:
                retry_safe = False
                if kind in RUNS:
                    task = db.execute("""SELECT r.*,s.user_id FROM runs r JOIN sessions s USING(session_id)
                                        WHERE r.run_id=? AND r.mode=?""", (tid,kind)).fetchone()
                else:
                    task = db.execute("""SELECT m.*,s.user_id FROM model_switches m JOIN sessions s
                                        USING(session_id) WHERE m.switch_id=?""", (tid,)).fetchone()
            if not task or task["user_id"] != row["user_id"]:
                raise LostLease()
            if kind in AGENT and not _config_valid(db, kind, task):
                retry_safe = False
            if kind == "switch_summary" and task["status"] != "generating":
                retry_safe = False
            cancelled = kind in RUNS and task["status"] == "cancel_requested"
            close(db,ident,now,cancelled=cancelled)
            if kind in AGENT:
                unknown = db.execute("""UPDATE model_calls SET state='unknown',settled_at=?
                    WHERE dispatch_id=? AND state IN ('intent','unknown')""",(now,ident)).rowcount
                if unknown:
                    if kind in RUNS:
                        status_event(db,tid,"needs_confirmation","等待费用确认",now,
                                     code="unknown_call",error="模型可能已收到请求并计费，尚未取得可核实的结果。")
                    else:
                        db.execute("""UPDATE model_switches SET status='unknown',error_code='unknown_call'
                            WHERE switch_id=? AND status='generating'""",(tid,))
                    return None
            if cancelled:
                status_event(db,tid,"cancelled","已取消",now,code="cancelled")
                return None
            deadline = row["execution_deadline"] or row["queue_deadline"]
            retry = retry_safe and row["attempt_no"] < 4 and (not deadline or deadline > now)
            if kind in RUNS:
                if retry:
                    status_event(db,tid,"recovering","准备从已核实步骤恢复",now)
                else:
                    status_event(db,tid,"interrupted","任务已中断",now,code="interrupted",
                                 error="执行期限已到或没有可安全恢复的步骤，请核对后重试。")
            elif kind == "embed":
                db.execute("""UPDATE ingestions SET embedding_status=?,embedding_claim=NULL,
                    embedding_updated_at=? WHERE ingestion_id=? AND embedding_claim=?""",
                    ("pending" if retry else "failed",now,tid,row["claim_token"]))
            elif not retry and kind == "switch_summary":
                db.execute("""UPDATE model_switches SET status='unknown',error_code='interrupted'
                              WHERE switch_id=? AND status='generating'""",(tid,))
            elif not retry:
                db.execute("""UPDATE ingestions SET status='failed',finished_at=?,error_message=?
                              WHERE ingestion_id=? AND status='processing'""",
                           (now, "多次执行中断，请检查服务后重新入库。", tid))
                db.execute("""UPDATE papers SET status='failed',updated_at=?
                              WHERE paper_id=? AND active_ingestion_id IS NULL AND status='processing'""",
                           (now, task["paper_id"]))
            if retry:
                return self._insert(db,kind,tid,row["user_id"],now,row["queue_deadline"],
                                    attempt=row["attempt_no"]+1,epoch=row["execution_epoch"]+1,
                                    execution_deadline=row["execution_deadline"])

    def commit(self, lease, write):
        """目录任务和切换摘要提交。问答必须走 ChatStore.finish 同时保存消息和事件。"""
        if lease.kind in RUNS:
            raise ValueError("对话任务应通过 ChatStore.finish 完成")
        with self.db.connection(write=True) as db:
            now = stamp(self.clock())
            task = self.check(db, lease, now)
            result = write(db, task, now)
            require(db, lease, stamp(self.clock()))
            if lease.kind in AGENT and db.execute("""SELECT 1 FROM model_calls
                    WHERE dispatch_id=? AND state IN ('intent','unknown')""",(lease.dispatch_id,)).fetchone():
                raise ValueError("模型调用尚未结算")
            updated = parent(db, lease.kind, lease.task_id)
            if not updated or updated["user_id"] != lease.owner:
                raise LostLease()
            if lease.kind == "embed":
                finished = updated["embedding_status"] in ("ready", "failed")
            else:
                finished = updated["status"] in ("ready", "failed")
            if not finished:
                raise ValueError("业务任务还未提交结果")
            close(db,lease.dispatch_id,now)
            return result
