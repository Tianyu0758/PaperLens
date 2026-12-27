"""在接单事务中绑定会话目标。短回复只接续已定位的汇报，保留用户消息原文。"""

import json
import re
from uuid import uuid4

from fastapi import HTTPException

from app.presentation.contracts import available_offer, bind_submission, same_scope
from app.presentation.requirements import intent
from app.tasks.states import IN_FLIGHT


def _current(db, chat):
    """从最近关联的执行推导进度，队列异常、取消和本机执行共用同一份状态。"""
    if not chat["focus_task_id"]:
        return None
    return db.execute("""
        SELECT t.task_id,t.kind,t.goal,r.run_id,r.status,r.error_code,r.result_json,
               r.scope_snapshot_json,r.turn_index,r.model_config_id,r.model_config_revision
        FROM conversation_tasks t JOIN runs r ON r.conversation_task_id=t.task_id
          AND r.session_id=t.session_id AND r.context_epoch=t.context_epoch
        WHERE t.task_id=? AND t.user_id=? AND t.session_id=? AND t.context_epoch=?
        ORDER BY r.turn_index DESC LIMIT 1
    """, (chat["focus_task_id"], chat["user_id"], chat["session_id"], chat["context_epoch"])).fetchone()


def _state(row):
    if row["status"] in IN_FLIGHT:
        return "active"
    if row["status"] == "needs_confirmation" or row["error_code"] == "charge_acknowledged":
        return "blocked"
    if row["status"] == "completed":
        result = json.loads(row["result_json"])
        return "waiting_input" if result.get("next_action") else "completed"
    return "paused"


def _before_draft(db, row):
    return intent(row["goal"]).mode == "make" and not db.execute("""
        SELECT 1 FROM artifacts a JOIN runs r ON r.run_id=a.run_id
        WHERE r.conversation_task_id=? AND a.kind IN ('plan','outline','html') LIMIT 1
    """, (row["task_id"],)).fetchone()


def _only_asides(db, sid, previous, before=None):
    """只跨过同一论文范围、同一模型的已完成问答。"""
    rows = db.execute("""SELECT mode,status,model_config_id,model_config_revision,scope_snapshot_json
        FROM runs WHERE session_id=? AND turn_index>? AND (? IS NULL OR turn_index<?)""",
        (sid, previous["turn_index"], before, before))
    return all(r["mode"]=="qa" and r["status"]=="completed"
               and r["model_config_id"]==previous["model_config_id"]
               and r["model_config_revision"]==previous["model_config_revision"]
               and same_scope(r["scope_snapshot_json"],previous["scope_snapshot_json"]) for r in rows)


def describe(db, chat, now):
    row = _current(db, chat)
    if not row:
        return None
    status = _state(row)
    can_continue = False
    if row["kind"] == "presentation" and status == "paused":
        can_continue = _before_draft(db, row)
    elif row["kind"] == "presentation" and status == "waiting_input":
        can_continue = _only_asides(db, chat["session_id"], row) and available_offer(db, row, now) is not None
    return {"task_id": row["task_id"], "kind": row["kind"], "status": status, "can_continue": can_continue,
            "last_run_id": row["run_id"], "goal": row["goal"], "revision": chat["focus_revision"]}


def _resume(db, previous, row, now, expected_run_id):
    """允许重做尚无成品的首次汇报。确认已有大纲必须复用原有的版本检查。"""
    if not previous or previous["kind"] != "presentation" or _state(previous) not in ("paused", "waiting_input"):
        raise HTTPException(409, "没有可直接继续的汇报，请说明目标或指定稿件。")
    if row["mode"] != "agent":
        raise HTTPException(409, "继续组会汇报需要使用研究助手。")
    if not same_scope(previous["scope_snapshot_json"], row["scope_snapshot_json"]):
        raise HTTPException(409, "论文范围或批次已变更，请重新指定汇报目标。")
    if (previous["model_config_id"], previous["model_config_revision"]) != (
            row["model_config_id"], row["model_config_revision"]):
        raise HTTPException(409, "模型配置已变化，请重新指定汇报目标。")
    if _state(previous) == "waiting_input":
        if previous["turn_index"] + 1 != row["turn_index"] and (
                expected_run_id != previous["run_id"] or
                not _only_asides(db, row["session_id"], previous, row["turn_index"])):
            raise HTTPException(409, "请明确要生成 HTML 的大纲版本。")
        bind_submission(db, row, now, confirm_offer=True, offer_turn=previous["turn_index"])
        if not db.execute("SELECT presentation_spec_json FROM runs WHERE run_id=?", (row["run_id"],)).fetchone()[0]:
            raise HTTPException(409, "原大纲已不可用，请核对稿件版本。")
        return "render"
    if not _before_draft(db, previous):
        raise HTTPException(409, "需要核对已有稿件，请指定要继续的版本。")
    return "resume"


def bind(db, chat, row, now, retry, expected_run_id=None):
    """与 Run、消息、发件箱一起提交，拒绝时一并回滚，不把迟到的问答当作新焦点。"""
    current = _current(db, chat)
    action, task_id, source = "start", None, None
    if retry:
        if row["mode"] == "agent":
            bind_submission(db, row, now)
        prior = db.execute("""SELECT conversation_task_id,continued_from_run_id,scope_snapshot_json FROM runs
            WHERE run_id=? AND session_id=? AND context_epoch=?""",
            (retry, row["session_id"], row["context_epoch"])).fetchone()
        if not prior:
            raise HTTPException(409, "原执行已不可用，请刷新。")
        task_id, source = prior["conversation_task_id"], prior["continued_from_run_id"]
        if source and not same_scope(prior["scope_snapshot_json"], row["scope_snapshot_json"]):
            raise HTTPException(409, "论文范围或批次已变更，请重新指定汇报目标。")
        action = "retry"
    elif re.fullmatch(r"(?:请\s*)?继续[。！! ]*", row["question"].strip()):
        if expected_run_id and (not current or current["run_id"] != expected_run_id):
            raise HTTPException(409, "当前任务已变化，请刷新后核对要继续的汇报。")
        action = _resume(db, current, row, now, expected_run_id)
        task_id, source = current["task_id"], current["run_id"]
    elif row["mode"] == "agent":
        bind_submission(db, row, now)
        # 已有的“可以”仅在接单时确实绑定了上一版时才关联到该任务。
        spec = db.execute("SELECT presentation_spec_json FROM runs WHERE run_id=?", (row["run_id"],)).fetchone()[0]
        if spec and current and json.loads(spec)["delivery"].get("from_run_id") == current["run_id"]:
            task_id, source, action = current["task_id"], current["run_id"], "render"

    if not task_id:
        task_id = str(uuid4())
        request = intent(row["question"])
        kind = ("presentation" if row["mode"] == "agent" and request.mode in ("make", "edit", "render")
                else "question")
        db.execute("""INSERT INTO conversation_tasks
            (task_id,session_id,user_id,context_epoch,kind,goal,created_at) VALUES(?,?,?,?,?,?,?)""",
            (task_id, row["session_id"], row["user_id"], row["context_epoch"], kind, row["question"], now))
        keep = (current and current["kind"] == "presentation" and _state(current) != "completed"
                and kind == "question")
        if not keep:
            db.execute("""UPDATE sessions SET focus_task_id=?,focus_revision=focus_revision+1
                          WHERE session_id=? AND user_id=?""", (task_id, row["session_id"], row["user_id"]))
    db.execute("""UPDATE runs SET conversation_task_id=?,continued_from_run_id=?,route_action=?
                  WHERE run_id=?""", (task_id, source, action, row["run_id"]))


def freeze_route(db, chat, rid, source, expected_run_id):
    """排队时只冻结本轮看到的版本，待 Worker 确认任务归属。"""
    current = _current(db, chat)
    last = current["run_id"] if current else None
    if expected_run_id and expected_run_id != last:
        raise HTTPException(409, "当前任务已变化，请刷新后重试。")
    snapshot = {"revision":chat["focus_revision"], "run_id":last}
    db.execute("UPDATE runs SET route_source=?,route_snapshot_json=? WHERE run_id=?",
               (source, json.dumps(snapshot), rid))


def retry_route(db, chat, prior, row, now):
    """用户显式重试仍要核对原始范围，不能把旧的带指代请求指向其他任务。"""
    if (row["turn_index"] != prior["turn_index"]+1
            or not same_scope(prior["scope_snapshot_json"],row["scope_snapshot_json"])
            or prior["model_config_revision"] != row["model_config_revision"]):
        raise HTTPException(409,"重试的上下文已变化，请重新说明目标。")
    if prior["decision_json"]:
        if prior["continued_from_run_id"]:
            current = _current(db,chat)
            if not current or current["run_id"] != prior["run_id"]:
                raise HTTPException(409,"原汇报已不在当前焦点。")
            bind_submission(db,row,now)
        db.execute("""UPDATE runs SET route_source=?,route_snapshot_json=?,decision_json=?,
            conversation_task_id=?,continued_from_run_id=?,route_action='retry' WHERE run_id=?""",
            (prior["route_source"],prior["route_snapshot_json"],prior["decision_json"],
             prior["conversation_task_id"],prior["continued_from_run_id"],row["run_id"]))
    else:
        route_target(db,prior)
        db.execute("UPDATE runs SET route_source=?,route_snapshot_json=? WHERE run_id=?",
                   (prior["route_source"],prior["route_snapshot_json"],row["run_id"]))


def route_target(db, row):
    """模型调用之前和提交决定之前都要验证，不能把旧标签的指代换成后来任务。"""
    chat = db.execute("SELECT * FROM live_sessions WHERE user_id=? AND session_id=?",
                      (row["user_id"],row["session_id"])).fetchone()
    snap = json.loads(row["route_snapshot_json"])
    if not chat or chat["context_epoch"] != row["context_epoch"] or chat["focus_revision"] != snap["revision"]:
        raise HTTPException(409, "会话焦点已变化。")
    current = _current(db,chat)
    if (current["run_id"] if current else None) != snap["run_id"]:
        raise HTTPException(409, "任务有新进度，请刷新。")
    if current and (not same_scope(current["scope_snapshot_json"], row["scope_snapshot_json"])
                    or current["model_config_id"] != row["model_config_id"]
                    or current["model_config_revision"] != row["model_config_revision"]):
        raise HTTPException(409, "论文或模型已变化。")
    return current


def bind_outline(db, previous, row, now):
    """限定接续只能重做尚未写稿的汇报，不能把 HTML 邀请当成制作授权。"""
    if not previous or _state(previous) != "paused" or _resume(db,previous,row,now) != "resume":
        raise HTTPException(409, "原汇报暂不可直接接续。")
    db.execute("""UPDATE runs SET conversation_task_id=?,continued_from_run_id=?,route_action='resume'
                  WHERE run_id=?""", (previous["task_id"],previous["run_id"],row["run_id"]))


def execution_job(db, row):
    """只给执行器解析原目标。会话消息、请求去重及 GET Run 均保留真实用户输入。"""
    job = dict(row)
    if (job["continued_from_run_id"] and job["route_action"] in ("resume", "retry")
            and json.loads(job["presentation_spec_json"] or "{}").get("action") != "render_existing"):
        target = db.execute("""SELECT t.goal FROM conversation_tasks t JOIN runs prev
            ON prev.conversation_task_id=t.task_id AND prev.session_id=t.session_id
            AND prev.context_epoch=t.context_epoch
            WHERE t.task_id=? AND t.session_id=? AND t.user_id=? AND t.context_epoch=?
              AND prev.run_id=?""", (job["conversation_task_id"], job["session_id"], job["user_id"],
                                     job["context_epoch"], job["continued_from_run_id"])).fetchone()
        if not target:
            raise HTTPException(409, "原任务已不可用。")
        job["question"] = target["goal"]
    return job
