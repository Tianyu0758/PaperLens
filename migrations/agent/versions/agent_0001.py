"""建立第一阶段的账号、会话、任务、成果和回收站结构。"""

from alembic import op

from migrations.baseline import apply_baseline

revision = "agent_0001"
down_revision = None


def upgrade():
    apply_baseline(op.get_bind(), "agent")


def downgrade():
    raise RuntimeError("基线包含用户数据，不支持降到空库。请使用迁移前的一致性备份。")
