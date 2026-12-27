"""增加执行计划和阶段表。"""
from alembic import op
from migrations.baseline import apply_baseline

revision = "agent_0010"
down_revision = "agent_0009"


def upgrade():
    apply_baseline(op.get_bind(), "agent", "agent_0010.sql")


def downgrade():
    raise RuntimeError("请使用升级前的备份恢复。")
