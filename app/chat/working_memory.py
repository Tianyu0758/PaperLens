"""演示工作记忆仅记录用户明确要求。当前稿件信息始终从同范围、同模型阶段的可用源稿读取。"""

import hashlib
import json
import re

from fastapi import HTTPException

from app.presentation.presentation_schema import Presentation
from app.presentation.requirements import PresentationSpec, explicit_goals as goals
from app.tasks.lease import guard_run


def scope(row):
    snap = json.loads(row["scope_snapshot_json"])
    ids = sorted((p["paper_id"], p["ingestion_id"]) for p in snap["targets"])
    key = hashlib.sha256(json.dumps([snap["scope_mode"], ids]).encode()).hexdigest()
    return row["user_id"], row["session_id"], row["context_epoch"], key


def clear(store, job):
    """仅清除当前会话、当前论文范围内的要求，不删除稿件或历史消息。"""
    with store.db.connection(write=True) as db:
        now = store.now()
        guard_run(db, job["run_id"], now, job.get("lease"))
        active = db.execute("SELECT 1 FROM runs WHERE run_id=? AND status='running'", (job["run_id"],)).fetchone()
        if not active:
            raise HTTPException(409, "任务已结束。")
        db.execute("""UPDATE working_memories SET version=version+1,goal_json='{}',source_run_id=?,updated_at=?
                      WHERE user_id=? AND session_id=? AND context_epoch=? AND scope_hash=?""",
                   (job["run_id"], now, *scope(job)))


def write(db, task, deck, plan_id, now):
    """在写事务中按来源轮次和版本更新。相同要求只在实际源稿变化时更新关联。"""
    raw = dict(task).get("presentation_spec_json")
    update = PresentationSpec.model_validate_json(raw).goals.model_dump(exclude_none=True) if raw else {}
    key = (*scope(task), deck)
    previous = db.execute("""SELECT w.*, r.turn_index FROM working_memories w JOIN runs r ON r.run_id=w.source_run_id
        WHERE w.user_id=? AND w.session_id=? AND w.context_epoch=? AND w.scope_hash=? AND w.deck_id=?""",
        key).fetchone()
    if previous and previous["turn_index"] > task["turn_index"]:
        return
    version = previous["version"] if previous else 0
    current = json.loads(previous["goal_json"]) if previous else {}
    goal = {} if update.get("clear") else {**current, **update}
    if previous and previous["plan_id"] == plan_id and current == goal:
        return
    source = task["run_id"] if update or not previous else previous["source_run_id"]
    db.execute("""INSERT INTO working_memories
        (user_id,session_id,context_epoch,scope_hash,deck_id,source_run_id,plan_id,goal_json,version,updated_at)
        VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT DO UPDATE SET source_run_id=excluded.source_run_id,
        plan_id=excluded.plan_id,goal_json=excluded.goal_json,version=excluded.version,updated_at=excluded.updated_at
        WHERE working_memories.version=?""",
        (*key, source, plan_id, json.dumps(goal, ensure_ascii=False), version+1, now, version))


def remember_revision(store, job, deck, plan_id):
    """用户选中已有稿件后先记明确要求，即使后续生成失败也不把要求误报为已交付。"""
    if not goals(job["question"]):
        return
    with store.db.connection(write=True) as db:
        now = store.now()
        guard_run(db, job["run_id"], now, job.get("lease"))
        row = db.execute("""SELECT a.revision,s.revisions_json FROM artifacts a JOIN live_sessions s USING(session_id)
            JOIN runs r ON r.session_id=s.session_id WHERE a.artifact_id=? AND a.user_id=? AND a.session_id=?
            AND a.context_epoch=? AND a.deck_id=? AND a.kind='plan' AND a.status='available'
            AND r.run_id=? AND r.status='running' AND s.context_epoch=a.context_epoch""",
            (plan_id, job["user_id"], job["session_id"], job["context_epoch"], deck, job["run_id"])).fetchone()
        if row and json.loads(row["revisions_json"]).get(deck) == row["revision"]:
            write(db, job, deck, plan_id, now)


def read(files, job):
    """仅在同一模型阶段读取本对话的单一明确对象。多份稿件时由用户和工具定位，不猜测。"""
    if not re.search(r"演示|汇报|大纲|稿件|这版|分钟|听众|继续|第.{1,4}页|HTML", job["question"], re.I):
        return None
    owner, sid, epoch, key = scope(job)
    with files.store.db.connection() as db:
        rows = db.execute("""SELECT w.*, a.revision, s.revisions_json FROM working_memories w
            JOIN live_sessions s USING(session_id,user_id,context_epoch)
            JOIN artifacts a ON a.artifact_id=w.plan_id AND a.user_id=w.user_id AND a.session_id=w.session_id
                AND a.context_epoch=w.context_epoch AND a.deck_id=w.deck_id
            JOIN runs r ON r.run_id=a.run_id
            WHERE w.user_id=? AND w.session_id=? AND w.context_epoch=? AND w.scope_hash=?
            AND s.source_deleted_at IS NULL AND a.status='available' AND a.kind='plan'
            AND r.status='completed' LIMIT 2""", (owner, sid, epoch, key)).fetchall()
    if len(rows) != 1:
        return None
    row = rows[0]
    if json.loads(row["revisions_json"]).get(row["deck_id"]) != row["revision"]:
        return None
    sources = job["sources"]
    if set(sources.active()) != set(sources.pairs):
        return None
    try:
        meta, raw = files.read(owner, row["plan_id"], kind="plan")
        plan = Presentation.model_validate_json(raw)
    except (ValueError, HTTPException):
        return None
    if (plan.deck_id, plan.revision) != (meta["deck_id"], meta["revision"]):
        return None
    ids = {e.paper_id for e in plan.evidence}
    if not ids or any(sources.pairs.get(e.paper_id) != e.ingestion_id for e in plan.evidence):
        return None
    sources.begin(ids)
    sources.end(ids)
    return {"用户要求":json.loads(row["goal_json"]),
            "可用源稿":{"版本":plan.revision, "时长分钟":plan.duration_minutes, "听众":plan.audience}}
