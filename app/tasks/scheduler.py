"""API 内的对话调度器。先在本地数据库预留名额，再投递消息，定期核实丢失和过期的任务。"""

import asyncio
import json
import logging
from datetime import datetime
from time import monotonic, time

from fastapi import HTTPException

from app.chat.run_scope import Snapshot
from .lease import close
from .states import status_event
from .streams import STREAM, GROUP, RESEARCH_GROUP, RESEARCH_STREAM, connect, ensure_group, envelope

logger = logging.getLogger(__name__)


async def trim_confirmed(client, stream):
    """仅清理保留期外且所有消费组均已确认的消息。"""
    cutoff = str(int((time()-86400)*1000)) + "-0"
    return await client.execute_command("XTRIM", stream, "MINID", cutoff, "ACKED")


class Scheduler:
    kind, stream, group = "qa", STREAM, GROUP
    _waiting = False

    def __init__(self, chat):
        self.store = chat.store
        self.queue = chat.store.queue
        self.papers = chat.rag.service
        self.client = connect()
        self.last_owner = None

    def candidates(self):
        now = self.store.now()
        with self.store.db.connection() as db:
            rows = db.execute("""SELECT o.*, r.scope_snapshot_json, r.checkpoint_json FROM task_outbox o
                LEFT JOIN runs r ON r.run_id=o.task_id AND r.mode=o.task_kind
                WHERE o.stream=? AND o.closed_at IS NULL
                ORDER BY o.created_at, o.rowid""", (self.kind,)).fetchall()
        owners = {}
        for row in rows:
            ident = row["dispatch_id"]
            deadline = row["execution_deadline"] or row["queue_deadline"]
            if (deadline and deadline <= now) or (row["lease_until"] and row["lease_until"] <= now):
                # 只有尚未发出的请求，或无需模型即可核实的已登记成果，可以自动接管。
                field = "switch_id" if row["task_kind"] == "switch_summary" else "run_id"
                with self.store.db.connection() as db:
                    billed = db.execute(f"SELECT 1 FROM model_calls WHERE {field}=?", (row["task_id"],)).fetchone()
                resume = row["task_kind"] == "agent" and json.loads(row["checkpoint_json"] or "{}").get("delivery")
                self.queue.recover(ident, retry_safe=not billed or bool(resume))
                continue
            if row["claim_token"] or row["available_at"] > now:
                continue
            if row["delivery_state"] == "blocked" and not self.release(row):
                continue
            owners.setdefault(row["user_id"], []).append(row)
        return self.ordered(owners)

    def release(self, row):
        snap = Snapshot.model_validate_json(row["scope_snapshot_json"])
        owner = row["user_id"]
        with self.papers.batch_guard(owner, snap.required_paper_ids):
            papers = self.papers.store.available(owner, snap.required_paper_ids)
            with self.store.db.connection(write=True) as db:
                try:
                    return self.queue.unblock(db, row["dispatch_id"], papers=papers)
                except HTTPException:
                    close(db, row["dispatch_id"], self.store.now())
                    status_event(db, row["task_id"], "interrupted", "原定论文批次不可用",
                                 self.store.now(), code="paper_changed", error="论文已更新，请重新提问。")
                    return False

    def ordered(self, owners):
        # 每个账号每轮选一个任务，下一次从上次成功投递的账号之后开始。
        order = list(owners)
        if self.last_owner in owners:
            pivot = order.index(self.last_owner) + 1
            order = order[pivot:] + order[:pivot]
        return [owners[owner][i] for i in range(max(map(len, owners.values()), default=0))
                for owner in order if i < len(owners[owner])]

    def check_wait(self, rows):
        """每次巡检只在积压状态切换时记录汇总，避免重复告警和输出用户内容。"""
        now = datetime.fromisoformat(self.store.now())
        delayed = [(now-datetime.fromisoformat(r["available_at"])).total_seconds()
                   for r in rows if r["delivery_state"] != "blocked"]
        overdue = [age for age in delayed if age >= 60]
        if bool(overdue) != self._waiting:
            self._waiting = bool(overdue)
            if overdue:
                logger.warning("queue_wait kind=%s overdue=%d oldest_seconds=%d",
                               self.kind, len(overdue), max(overdue))
            else:
                logger.info("queue_wait_cleared kind=%s", self.kind)

    async def tick(self, *, reconcile=False):
        rows = await asyncio.to_thread(self.candidates)
        if reconcile:
            self.check_wait(rows)
        for row in rows:
            ident, sid = row["dispatch_id"], row["stream_id"]
            fields = envelope(ident, row["task_id"], row["task_kind"])
            active = row["reserve_until"] and row["reserve_until"] > self.store.now()
            if active and not (reconcile and sid and row["delivery_state"] == "published"):
                continue
            if not active and not await asyncio.to_thread(self.queue.reserve, ident):
                continue
            self.last_owner = row["user_id"]
            # 发布回写中断时允许同一调度重投。已知道消息 ID 时先核实消息是否还在。
            present = sid and await self.client.xrange(self.stream, min=sid, max=sid, count=1)
            if not present or present[0][1] != fields:
                sid = await self.client.xadd(self.stream, fields)
            if active:
                await asyncio.to_thread(self._repair, ident, row["stream_id"], sid)
            else:
                await asyncio.to_thread(self.queue.published, ident, sid)

    def _repair(self, ident, previous, sid):
        if sid == previous:
            return
        with self.store.db.connection(write=True) as db:
            db.execute("""UPDATE task_outbox SET stream_id=?,published_at=?
                WHERE dispatch_id=? AND stream_id=? AND closed_at IS NULL AND claim_token IS NULL""",
                       (sid, self.store.now(), ident, previous))

    async def run(self):
        next_check = next_trim = 0
        try:
            while True:
                try:
                    check = monotonic() >= next_check
                    # 即使队列离线，SQLite 中的取消与超时仍然生效。
                    await self.tick(reconcile=check)
                    if check:
                        await ensure_group(self.client, self.stream, self.group)
                        next_check = monotonic() + 30
                    if monotonic() >= next_trim:
                        await trim_confirmed(self.client, self.stream)
                        next_trim = monotonic() + 3600
                    await asyncio.sleep(.5)
                except Exception as exc:
                    logger.warning("scheduler_retry kind=%s type=%s", self.kind, type(exc).__name__)
                    next_check = 0
                    await asyncio.sleep(2)
        finally:
            await self.client.aclose()


class ResearchScheduler(Scheduler):
    """研究助手与旧模型摘要共用流，投递时仍保留各自的任务类别。"""
    kind, stream, group = "agent", RESEARCH_STREAM, RESEARCH_GROUP
