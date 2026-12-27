"""记录自动路由的来源、接单焦点和已校验的结构化决策。"""
from alembic import op
from migrations.baseline import apply_baseline

revision = "agent_0009"
down_revision = "agent_0008"


def upgrade():
    apply_baseline(op.get_bind(), "agent", "agent_0009.sql")


def downgrade():
    raise RuntimeError("请使用升级前的备份恢复。")
