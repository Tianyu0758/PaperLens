"""同一任务每次领取只有一份有效凭证。所有检查与业务写回共用 BEGIN IMMEDIATE。"""

from dataclasses import dataclass, field

from fastapi import HTTPException


@dataclass(frozen=True)
class Lease:
    dispatch_id: str
    kind: str
    task_id: str
    owner: str
    epoch: int
    token: str = field(repr=False)


class LostLease(HTTPException):
    def __init__(self):
        super().__init__(409, "当前任务的执行权已失效。")


def require(db, lease, now):
    row = db.execute("""SELECT * FROM task_outbox WHERE dispatch_id=? AND task_kind=? AND task_id=?
            AND user_id=? AND execution_epoch=? AND claim_token=? AND closed_at IS NULL
            AND lease_until>? AND (execution_deadline IS NULL OR execution_deadline>?)""",
            (lease.dispatch_id, lease.kind, lease.task_id, lease.owner, lease.epoch, lease.token,
             now, now)).fetchone()
    if not row:
        raise LostLease()
    return row


def current(db, rid):
    return db.execute("""SELECT * FROM task_outbox WHERE task_id=? AND task_kind IN ('qa','agent')
                      AND closed_at IS NULL""", (rid,)).fetchone()


def guard_run(db, rid, now, lease=None):
    """本地执行器没有凭证，绝不能写入已经交给新执行器的任务。"""
    if lease is None:
        if current(db, rid):
            raise LostLease()
    elif lease.task_id != rid or lease.kind not in ("qa", "agent"):
        raise LostLease()
    else:
        require(db, lease, now)


def close(db, dispatch_id, now, *, cancelled=False):
    result = db.execute("""UPDATE task_outbox SET closed_at=?,reserved_at=NULL,reserve_until=NULL,
                          claim_token=NULL,lease_until=NULL,
                          delivery_state=CASE WHEN ? THEN 'cancelled' ELSE delivery_state END
                          WHERE dispatch_id=? AND closed_at IS NULL""", (now, cancelled, dispatch_id))
    if not result.rowcount:
        raise LostLease()
