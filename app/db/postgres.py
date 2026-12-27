"""独立管理本机 PostgreSQL 检索库。服务启动、登录和历史查询不依赖此模块。"""
# 	管理 PostgreSQL 连接及数据库结构检查
import os

import sqlalchemy as sa
from alembic import command
from alembic.script import ScriptDirectory

from .migrations import SchemaError, configuration, migration_lock
from .models.retrieval import HNSW_INDEX, HNSW_MODEL, HNSW_DIM, SCHEMA, RetrievalBase

REVISION = "retrieval_0001"


def retrieval_url() -> sa.URL:
    """检索和图进度共用同一份本机数据库配置，连接和 schema 各自独立。"""
    password = os.getenv("PAPERLENS_PG_PASSWORD")
    port = os.getenv("PAPERLENS_PG_PORT", "25432")
    if not password:
        raise SchemaError("请先设置 PAPERLENS_PG_PASSWORD")
    if not port.isdecimal() or not 1 <= int(port) <= 65535:
        raise SchemaError("PAPERLENS_PG_PORT 无效")
    return sa.URL.create("postgresql+psycopg", username="paperlens", password=password,
                        host="127.0.0.1", port=int(port), database="paperlens")


def retrieval_engine() -> sa.Engine:
    url = retrieval_url()
    return sa.create_engine(
        url, hide_parameters=True, pool_pre_ping=True, pool_size=4, max_overflow=2, pool_timeout=4,
        connect_args={"connect_timeout": 3, "application_name": "paperlens",
                      "options": "-c search_path=pg_catalog,public -c lock_timeout=5000 -c statement_timeout=60000"},
    )


def inspect_retrieval(conn: sa.Connection) -> str:
    """版本表、向量扩展、结构和可用索引都通过检查才允许使用。"""
    tables = set(sa.inspect(conn).get_table_names(schema=SCHEMA))
    if not tables:
        return "empty"
    if "alembic_version" not in tables:
        raise SchemaError("检索库存在无版本的数据表，拒绝直接接管")
    version = conn.exec_driver_sql("SELECT version_num FROM paperlens_retrieval.alembic_version").scalars().all()
    if version != [REVISION]:
        raise SchemaError("检索库版本不兼容，请检查迁移历史")
    ext = conn.exec_driver_sql("""
        SELECT extversion FROM pg_extension
        WHERE extname='vector' AND extnamespace='public'::regnamespace
    """).scalar()
    if not ext or tuple(map(int, ext.split(".")[:2])) < (0, 8):
        raise SchemaError("需要在 public 下安装 pgvector 0.8 或更高版本")
    can_embed = conn.exec_driver_sql("""
        SELECT bool_and(has_column_privilege('paperlens_retrieval.chunk_contents', col, 'UPDATE'))
        FROM unnest(ARRAY['embedding_model','embedding_dim','embedding']) AS col
    """).scalar()
    if not can_embed:
        raise SchemaError("检索库缺少向量字段的更新权限")
    for table in RetrievalBase.metadata.tables.values():
        if table.name not in tables:
            raise SchemaError(f"检索库缺少表 {table.name}")
        columns = conn.execute(sa.text("""
            SELECT attname, format_type(atttypid, atttypmod), attnotnull
            FROM pg_attribute WHERE attrelid=to_regclass(:table) AND attnum>0 AND NOT attisdropped
        """), {"table": table.fullname}).all()
        expected = [(c.name, c.type.compile(dialect=conn.dialect).lower(), not c.nullable) for c in table.c]
        if columns != expected:
            raise SchemaError(f"{table.name} 列定义与检索基线不同")
        privileges = conn.scalar(sa.text("""
            SELECT bool_and(has_table_privilege(:table, permission))
            FROM unnest(ARRAY['SELECT','INSERT','DELETE']) AS permission
        """), {"table": table.fullname})
        if not privileges:
            raise SchemaError(f"{table.name} 访问权限不足")
        constraints = set(conn.scalars(sa.text("""
            SELECT conname FROM pg_constraint WHERE conrelid=to_regclass(:table) AND convalidated
        """), {"table": table.fullname}))
        required = {c.name for c in table.constraints if c.name} | {table.name + "_pkey"}
        if missing := required - constraints:
            raise SchemaError(f"{table.name} 缺少有效约束 {sorted(missing)}")
    indexes = dict(conn.execute(sa.text("""
        SELECT ic.relname, pg_get_indexdef(ix.indexrelid)
        FROM pg_index ix JOIN pg_class ic ON ic.oid=ix.indexrelid
        WHERE ic.relnamespace=to_regnamespace(:schema) AND ix.indisvalid AND ix.indisready
    """), {"schema": SCHEMA}).all())
    for name, fields in {
        "ix_content_section": ("chunk_contents USING btree (user_id, paper_id, ingestion_id, section_type)",),
        "ix_posting_term": ("bm25_postings USING btree (user_id, term, paper_id, ingestion_id)",),
        HNSW_INDEX: ("USING hnsw", "vector_cosine_ops", f"vector({HNSW_DIM})", HNSW_MODEL, "embedding_dim"),
    }.items():
        if not all(field in indexes.get(name, "") for field in fields):
            raise SchemaError(f"检索库索引缺失或定义异常 {name}")
    return REVISION


def prepare_retrieval(engine: sa.Engine) -> str:
    """数据库事务锁串行化迁移。命名空间、扩展、两表、索引与版本号一起提交。"""
    with migration_lock, engine.begin() as conn:
        conn.exec_driver_sql("SELECT pg_advisory_xact_lock(hashtextextended('paperlens-retrieval-ddl', 0))")
        config = configuration("retrieval")
        if ScriptDirectory.from_config(config).get_current_head() != REVISION:
            raise SchemaError("检索库迁移历史与应用版本不一致")
        if inspect_retrieval(conn) == REVISION:
            return REVISION
        conn.execute(sa.schema.CreateSchema(SCHEMA, if_not_exists=True))
        config.attributes["connection"] = conn
        command.upgrade(config, REVISION)
        if inspect_retrieval(conn) != REVISION:
            raise SchemaError("检索库建表校验失败")
    return REVISION
