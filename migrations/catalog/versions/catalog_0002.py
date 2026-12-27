"""为新目录启用入库进度、向量任务和切片哈希。禁止自动转换已有论文。"""

from alembic import op

from migrations.baseline import apply_baseline

revision = "catalog_0002"
down_revision = "catalog_0001"


def upgrade():
    conn = op.get_bind()
    # 与建表共用 BEGIN IMMEDIATE。即使跳过命令行预检，也不能删除有数据的表。
    tables = ("chunks", "ingestions", "papers")
    if any(conn.exec_driver_sql(f"SELECT 1 FROM {t} LIMIT 1").first() for t in tables):
        raise RuntimeError("目录有旧论文，停止升级。请保留原库并在新目录初始化。")
    for table in tables:
        conn.exec_driver_sql(f"DROP TABLE {table}")
    apply_baseline(conn, "catalog", "catalog_0002.sql")


def downgrade():
    raise RuntimeError("旧结构需要切片正文，不能自动降级。请使用配套备份。")
