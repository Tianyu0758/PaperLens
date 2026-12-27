"""为现有账号增加默认 2 GiB 额度，保留历史成果与旧版目录。"""

from alembic import op
from migrations.baseline import apply_baseline

revision = "agent_0004"
down_revision = "agent_0003"


def upgrade():
    apply_baseline(op.get_bind(), "agent", "agent_0004.sql")


def downgrade():
    raise RuntimeError("请停服后从配套备份恢复文件和数据库。")
