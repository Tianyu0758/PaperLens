"""升级任务状态、执行检查点、成果去重、模型调用记录与调度发件箱。"""

from alembic import op

from migrations.baseline import apply_baseline

revision = "agent_0005"
down_revision = "agent_0004"


def upgrade():
    apply_baseline(op.get_bind(), "agent", "agent_0005.sql")


def downgrade():
    raise RuntimeError("请停服后从配套备份恢复文件和数据库。")
