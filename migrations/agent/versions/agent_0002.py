"""保留历史任务，为批次切换增加可恢复的等待状态和同一会话的执行约束。"""

from alembic import op

from migrations.baseline import apply_baseline

revision = "agent_0002"
down_revision = "agent_0001"


def upgrade():
    apply_baseline(op.get_bind(), "agent", "agent_0002.sql")


def downgrade():
    raise RuntimeError("旧版不支持等待切换的任务，请停服并从配套备份恢复。")
