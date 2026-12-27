"""建立第一阶段的论文、入库批次和切片结构，保留 SQLite 正文。"""

from alembic import op

from migrations.baseline import apply_baseline

revision = "catalog_0001"
down_revision = None


def upgrade():
    apply_baseline(op.get_bind(), "catalog")


def downgrade():
    raise RuntimeError("基线包含论文数据，不支持降到空库。请使用迁移前的一致性备份。")
