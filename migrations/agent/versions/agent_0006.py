"""给研究助手增加按账号、对话、模型阶段与论文批次隔离的演示要求。"""

from alembic import op

from migrations.baseline import apply_baseline

revision = "agent_0006"
down_revision = "agent_0005"


def upgrade():
    apply_baseline(op.get_bind(), "agent", "agent_0006.sql")


def downgrade():
    raise RuntimeError("请停服后从配套备份恢复文件和数据库。")
