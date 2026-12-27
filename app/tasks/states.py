"""会话顺序、批次占用和 SSE 结束分别判断。SQL 片段只由固定枚举组成。"""

import json

IN_FLIGHT = ("queued", "running", "retry_wait", "recovering", "cancel_requested")
BLOCKING = (*IN_FLIGHT, "needs_confirmation")
TERMINAL = frozenset(("completed", "failed", "interrupted", "cancelled", "needs_confirmation"))


def event(db, rid, kind, now, **payload):
    db.execute("""INSERT INTO run_events
               SELECT ?,COALESCE(max(seq),0)+1,?,?,? FROM run_events WHERE run_id=?""",
               (rid, kind, json.dumps(payload, ensure_ascii=False), now, rid))


def status_event(db, rid, status, stage, now, *, code=None, error=None):
    """由持有写事务的调度器或用户处置入口调用。"""
    db.execute("""UPDATE runs SET status=?,stage=?,wait_for_batch=0,error_code=?,error=?,finished_at=?
                  WHERE run_id=?""", (status, stage, code, error, now if status in TERMINAL else None, rid))
    if status in TERMINAL:
        from app.tasks.plans import finish
        finish(db, rid, status)
    event(db, rid, "run."+status, now, stage=stage, error_code=code)
