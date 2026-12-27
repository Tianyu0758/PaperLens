"""PostgreSQL 检索表。正文与向量按切片存储，倒排记录用联合外键绑定同一账号、论文和批次。"""
# 	定义数据库表、字段、主键、外键、索引和检查约束
from datetime import datetime

import sqlalchemy as sa
from pgvector.sqlalchemy import VECTOR
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

SCHEMA = "paperlens_retrieval"
HNSW_MODEL = "Qwen/Qwen3-Embedding-0.6B"
HNSW_DIM = 1024
HNSW_INDEX = "ix_content_qwen_1024_cosine"
SCOPE_KEY = ("user_id", "paper_id", "ingestion_id", "chunk_id")


class RetrievalBase(DeclarativeBase):
    metadata = sa.MetaData(schema=SCHEMA)
    type_annotation_map = {str: sa.Text()}


class ChunkContent(RetrievalBase):
    __tablename__ = "chunk_contents"

    chunk_id: Mapped[str] = mapped_column(sa.Uuid(as_uuid=False), primary_key=True)
    user_id: Mapped[str] = mapped_column(sa.Uuid(as_uuid=False))
    paper_id: Mapped[str] = mapped_column(sa.Uuid(as_uuid=False))
    ingestion_id: Mapped[str] = mapped_column(sa.Uuid(as_uuid=False))
    section_type: Mapped[str]
    text: Mapped[str]
    token_count: Mapped[int]
    embedding_model: Mapped[str | None]
    embedding_dim: Mapped[int | None]
    embedding: Mapped[list[float] | None] = mapped_column(VECTOR())
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), server_default=sa.func.now())

    __table_args__ = (
        sa.UniqueConstraint(*SCOPE_KEY, name="uq_content_scope"),
        sa.Index("ix_content_section", "user_id", "paper_id", "ingestion_id", "section_type"),
        sa.CheckConstraint("token_count >= 0", name="ck_content_length"),
        sa.CheckConstraint(
            "(embedding IS NULL AND embedding_model IS NULL AND embedding_dim IS NULL) OR "
            "(embedding IS NOT NULL AND embedding_model IS NOT NULL AND btrim(embedding_model) <> '' "
            "AND embedding_dim IS NOT NULL AND embedding_dim = vector_dims(embedding) "
            "AND vector_norm(embedding) > 0)", name="ck_content_embedding"
        ),
    )


# 向量列允许其他维度。仅该模型的 1024 维向量进入此图，其他模型走精确检索。
sa.Index(
    HNSW_INDEX, sa.cast(ChunkContent.embedding, VECTOR(HNSW_DIM)).label("indexed_vector"),
    postgresql_using="hnsw", postgresql_ops={"indexed_vector": "vector_cosine_ops"},
    postgresql_where=sa.and_(ChunkContent.embedding_model == HNSW_MODEL,
                             ChunkContent.embedding_dim == HNSW_DIM, ChunkContent.embedding.is_not(None)),
)


class BM25Posting(RetrievalBase):
    __tablename__ = "bm25_postings"

    chunk_id: Mapped[str] = mapped_column(sa.Uuid(as_uuid=False), primary_key=True)
    term: Mapped[str] = mapped_column(primary_key=True)
    user_id: Mapped[str] = mapped_column(sa.Uuid(as_uuid=False))
    paper_id: Mapped[str] = mapped_column(sa.Uuid(as_uuid=False))
    ingestion_id: Mapped[str] = mapped_column(sa.Uuid(as_uuid=False))
    tf: Mapped[int]

    __table_args__ = (
        sa.ForeignKeyConstraint(SCOPE_KEY, [f"{SCHEMA}.chunk_contents.{key}" for key in SCOPE_KEY],
                                ondelete="CASCADE", name="fk_posting_scope"),
        sa.Index("ix_posting_term", "user_id", "term", "paper_id", "ingestion_id"),
        sa.CheckConstraint("term <> '' AND tf > 0", name="ck_posting_term_tf"),
    )
