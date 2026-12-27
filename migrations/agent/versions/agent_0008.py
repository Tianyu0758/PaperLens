"""为对话增加跨轮目标、当前焦点及接续来源，旧轮次保留空关联。"""

from alembic import op

from migrations.baseline import apply_baseline

revision = "agent_0008"
down_revision = "agent_0007"


def upgrade():
    apply_baseline(op.get_bind(), "agent", "agent_0008.sql")


def downgrade():
    raise RuntimeError("请停服后从配套备份恢复文件和数据库。")
