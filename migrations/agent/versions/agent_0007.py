"""将任务的交付要求与可清理的执行检查点分开保存。"""

from alembic import op

from migrations.baseline import apply_baseline

revision = "agent_0007"
down_revision = "agent_0006"


def upgrade():
    apply_baseline(op.get_bind(), "agent", "agent_0007.sql")


def downgrade():
    raise RuntimeError("请停服后从配套备份恢复文件和数据库。")
