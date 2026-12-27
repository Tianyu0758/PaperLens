"""两个业务库复用的调度表结构。任务类别由各自的表级约束限制。"""

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column


class DispatchColumns:
    dispatch_id: Mapped[str] = mapped_column(primary_key=True)
    task_kind: Mapped[str]
    task_id: Mapped[str]
    user_id: Mapped[str]
    attempt_no: Mapped[int]
    stream: Mapped[str]
    delivery_state: Mapped[str]
    available_at: Mapped[str]
    published_at: Mapped[str | None]
    stream_id: Mapped[str | None]
    publish_attempts: Mapped[int] = mapped_column(server_default=sa.text("0"))
    last_error_code: Mapped[str | None]
    reserved_at: Mapped[str | None]
    reserve_until: Mapped[str | None]
    claim_token: Mapped[str | None]
    execution_epoch: Mapped[int]
    lease_until: Mapped[str | None]
    created_at: Mapped[str]
    queue_deadline: Mapped[str | None]
    execution_deadline: Mapped[str | None]
    closed_at: Mapped[str | None]


def dispatch_constraints(kinds):
    return (
        sa.CheckConstraint("task_kind IN " + kinds),
        sa.CheckConstraint("stream = CASE WHEN task_kind='switch_summary' THEN 'agent' ELSE task_kind END"),
        sa.CheckConstraint("attempt_no>0 AND execution_epoch>0 AND publish_attempts>=0"),
        sa.CheckConstraint("delivery_state IN ('blocked','pending','publishing','published','cancelled','dead')"),
        sa.CheckConstraint("(reserved_at IS NULL)=(reserve_until IS NULL)"),
        sa.CheckConstraint("(claim_token IS NULL)=(lease_until IS NULL)"),
        sa.CheckConstraint("reserve_until IS NULL OR claim_token IS NULL"),
        sa.CheckConstraint("closed_at IS NULL OR (reserve_until IS NULL AND claim_token IS NULL)"),
        sa.UniqueConstraint("task_kind", "task_id", "attempt_no"),
        sa.Index("one_open_dispatch", "task_kind", "task_id", unique=True,
                 sqlite_where=sa.text("closed_at IS NULL")),
        sa.Index("dispatch_ready", "delivery_state", "available_at"),
        sa.Index("dispatch_owner", "user_id", "stream", "available_at"),
        sa.Index("dispatch_lease", "lease_until"),
    )
