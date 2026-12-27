"""保留目录和已有向量补全状态，新增调度发件箱。"""

from alembic import op

from migrations.baseline import apply_baseline

revision = "catalog_0003"
down_revision = "catalog_0002"


def upgrade():
    apply_baseline(op.get_bind(), "catalog", "catalog_0003.sql")


def downgrade():
    raise RuntimeError("请停服后从配套备份恢复文件和数据库。")
