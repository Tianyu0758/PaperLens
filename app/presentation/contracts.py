"""接单时绑定确认对象，执行时验证可见版本。正式要求只写一次，检查点不能代替授权。"""

import json
import re

from fastapi import HTTPException

from app.presentation.requirements import Delivery, PresentationSpec, Source, intent, number, separate_values
from app.tasks.lease import guard_run


def same_scope(left, right):
    if not left or not right:
        return False

    def key(s):
        return (s["scope_revision"], s["scope_mode"],
                sorted((t["paper_id"], t["ingestion_id"]) for t in s["targets"]))
    return key(json.loads(left)) == key(json.loads(right))


def available_offer(db, prior, now):
    """工作台提示与实际接单共用同一套源稿归属、版本和有效期检查。"""
    offer = json.loads(prior["result_json"]).get("next_action")
    if not isinstance(offer, dict) or offer.get("kind") != "render_existing":
        return None
    try:
        source = Source.model_validate({k:v for k,v in offer.items() if k != "kind"})
    except ValueError:
        return None
    row = db.execute("""SELECT s.revisions_json FROM artifacts a JOIN live_sessions s USING(session_id,user_id,context_epoch)
         WHERE a.run_id=? AND a.artifact_id=? AND a.status='available' AND a.kind='plan'
         AND a.deck_id=? AND a.revision=? AND (a.expires_at IS NULL OR a.expires_at>?)""",
         (prior["run_id"], source.plan_id, source.deck_id, source.revision, now)).fetchone()
    if not row or json.loads(row[0]).get(source.deck_id) != source.revision:
        return None
    return source


def bind_submission(db, job, now, *, confirm_offer=False, offer_turn=None):
    """普通确认只认上一轮。任务接续可指定服务端已核对的目标轮次。"""
    if job["mode"] != "agent":
        return
    if job["retry_of"]:
        prior = db.execute("SELECT * FROM runs WHERE run_id=? AND session_id=? AND context_epoch=?",
                           (job["retry_of"], job["session_id"], job["context_epoch"])).fetchone()
        if not prior or not prior["presentation_spec_json"]:
            return
        if not same_scope(prior["scope_snapshot_json"], job["scope_snapshot_json"]):
            raise HTTPException(409, "原稿的论文范围或批次已改变，请重新指定版本。")
        spec = PresentationSpec.model_validate_json(prior["presentation_spec_json"])
    elif confirm_offer or intent(job["question"]).mode == "confirm":
        prior = db.execute("""SELECT * FROM runs WHERE session_id=? AND context_epoch=? AND turn_index=?
                              AND status='completed' AND mode='agent'""",
                           (job["session_id"], job["context_epoch"], offer_turn if confirm_offer and offer_turn is not None
                            else job["turn_index"]-1)).fetchone()
        if not prior or not same_scope(prior["scope_snapshot_json"], job["scope_snapshot_json"]):
            return
        source = available_offer(db, prior, now)
        if not source:
            return
        spec = PresentationSpec(schema_version=1, action="render_existing", source=source,
                                delivery=Delivery(kind="html", basis="confirmed", from_run_id=prior["run_id"]))
    else:
        return
    db.execute("UPDATE runs SET presentation_spec_json=? WHERE run_id=? AND presentation_spec_json IS NULL",
               (spec.model_dump_json(exclude_none=True), job["run_id"]))


def freeze(files, job, spec):
    """在短事务内重新验证执行权和来源。相同提议可重用，不同提议不能覆盖。"""
    store = files.store
    raw = spec.model_dump_json(exclude_none=True)
    with store.db.connection(write=True) as db:
        now = store.now()
        lease = job.get("lease")
        guard_run(db, job["run_id"], now, lease)
        if lease:
            store.queue.check(db, lease, now)
        query, params = files._query(db, job["user_id"], job=job)
        if spec.source:
            s = spec.source
            if not db.execute(query + " AND a.kind='plan' AND a.artifact_id=? AND a.deck_id=? AND a.revision=?",
                              (*params, s.plan_id, s.deck_id, s.revision)).fetchone():
                raise HTTPException(404, "指定版本已不可用。")
        changed = db.execute("""UPDATE runs SET presentation_spec_json=?
            WHERE run_id=? AND status='running' AND presentation_spec_json IS NULL""", (raw, job["run_id"]))
        if not changed.rowcount:
            existing = db.execute("SELECT presentation_spec_json FROM runs WHERE run_id=?", (job["run_id"],)).fetchone()
            if not existing or existing[0] != raw:
                raise ValueError("不能改变已确定的要求")
    job["presentation_spec_json"] = raw


def select_source(files, job, proposal):
    """只在授权集合内选择明确版本。没有指定版次时使用唯一稿件的最新版本。"""
    instruction, _ = separate_values(job["question"])
    match = re.search(r"第\s*([0-9一二三四五六七八九十]+)\s*版|[vV]\s*([0-9]+)", instruction)
    revision = number(match[1] or match[2]) if match else None
    with files.store.db.connection() as db:
        db.execute("BEGIN")
        query, params = files._query(db, job["user_id"], job=job)
        query += " AND a.kind='plan' AND r.status='completed'"
        if revision is not None:
            query += " AND a.revision=?"
            params.append(revision)
        rows = db.execute(query + " ORDER BY a.revision DESC", params).fetchall()
    if not rows or len({r["deck_id"] for r in rows}) != 1:
        return None
    row = rows[0]
    if proposal and proposal != row["artifact_id"]:
        return None
    return Source(plan_id=row["artifact_id"], deck_id=row["deck_id"], revision=row["revision"])


def inherited_kind(files, job, source):
    """仅同一源稿关联且可读取的 HTML 才能决定继承。外部只授权源稿时请用户指定形式。"""
    with files.store.db.connection() as db:
        db.execute("BEGIN")
        query, params = files._query(db, job["user_id"], job=job)
        rows = db.execute(query + """ AND a.kind='html' AND a.source_artifact_id=? AND a.deck_id=?
                          AND a.revision=? AND r.status='completed' ORDER BY a.created_at DESC""",
                          (*params, source.plan_id, source.deck_id, source.revision)).fetchall()
        local = db.execute(query + " AND a.artifact_id=? AND a.session_id=? AND a.context_epoch=?",
                           (*params, source.plan_id, job["session_id"], job["context_epoch"])).fetchone()
    for row in rows:
        try:
            files.read(job["user_id"], row["artifact_id"], kind="html", job=job)
            return "html"
        except HTTPException as exc:
            if exc.status_code != 404:
                raise
    return "outline" if local else None
