"""在 Agent 库写事务内给本地任务与队列任务共用名额，同一个任务只计一次。"""

from fastapi import HTTPException
from .states import IN_FLIGHT


def available(db, owner, mode, now):
    rows = db.execute("""SELECT s.user_id,r.mode FROM runs r JOIN sessions s USING(session_id)
        WHERE r.status IN ('running','cancel_requested') OR EXISTS (
            SELECT 1 FROM task_outbox o WHERE o.task_id=r.run_id AND o.task_kind=r.mode
            AND o.closed_at IS NULL AND o.reserve_until>?)
        UNION ALL SELECT s.user_id,'agent' FROM model_switches m JOIN sessions s USING(session_id)
        WHERE m.status='generating' AND m.expires_at>?""", (now, now)).fetchall()
    if len(rows) >= 3 or sum(uid == owner for uid, _ in rows) >= 2:
        return False
    agents = [uid for uid, kind in rows if kind == "agent"]
    return mode == "qa" or (len(agents) < 2 and owner not in agents)


def check_backlog(db, owner, mode, now):
    personal, total = (3, 15) if mode == "qa" else (2, 10)
    rows = db.execute(f"""SELECT s.user_id FROM runs r JOIN sessions s USING(session_id)
        WHERE r.mode=? AND r.status IN {IN_FLIGHT}
        UNION ALL SELECT s.user_id FROM model_switches m JOIN sessions s USING(session_id)
        WHERE ?='agent' AND m.status='generating' AND m.expires_at>?""", (mode, mode, now)).fetchall()
    if len(rows) >= total:
        raise HTTPException(503, "服务繁忙，请稍后再试。")
    if sum(row[0] == owner for row in rows) >= personal:
        raise HTTPException(429, "待处理任务已达上限，请在已有任务结束后再试。")
