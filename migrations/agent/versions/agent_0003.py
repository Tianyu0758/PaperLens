"""给会话、任务、文件和模型交接增加版本化来源，保留历史单篇限制。"""

from alembic import op

from migrations.baseline import apply_baseline

revision = "agent_0003"
down_revision = "agent_0002"


def upgrade():
    apply_baseline(op.get_bind(), "agent", "agent_0003.sql")


def downgrade():
    raise RuntimeError("单篇结构无法表达多篇任务，请停服后从配套备份恢复。")
