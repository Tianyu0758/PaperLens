"""Alembic 使用迁移入口预检过的独立连接，按环境只加载当前库的元数据。"""

from alembic import context

from app.db.models.agent import AgentBase
from app.db.models.catalog import CatalogBase

config = context.config
connection = config.attributes.get("connection")
if connection is None or context.is_offline_mode():
    raise RuntimeError("请在项目根目录运行 python -m app.db.migrate status 或 upgrade")

metadata = {"agent": AgentBase.metadata, "catalog": CatalogBase.metadata}
if config.config_ini_section == "retrieval":
    from app.db.models.retrieval import RetrievalBase

    metadata["retrieval"] = RetrievalBase.metadata
target = metadata[config.config_ini_section]
context.configure(
    connection=connection,
    target_metadata=target,
    version_table_schema=target.schema,
    transactional_ddl=True,
    render_as_batch=connection.dialect.name == "sqlite",
)
with context.begin_transaction():
    context.run_migrations()
