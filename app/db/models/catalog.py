"""论文、入库批次、切片和调度发件箱。保留论文与有效批次的联合外键。"""

import sqlalchemy as sa
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


from .dispatch import DispatchColumns, dispatch_constraints


class CatalogBase(DeclarativeBase):
    type_annotation_map = {str: sa.Text()}


class CatalogDispatch(DispatchColumns, CatalogBase):
    __tablename__ = "task_outbox"
    __table_args__ = dispatch_constraints("('ingest','embed')")


class Paper(CatalogBase):
    __tablename__ = "papers"

    paper_id: Mapped[str] = mapped_column(primary_key=True)
    user_id: Mapped[str]
    file_sha256: Mapped[str]
    title: Mapped[str]
    uploaded_at: Mapped[str]
    updated_at: Mapped[str]
    status: Mapped[str]
    active_ingestion_id: Mapped[str | None]
    pending_ingestion_id: Mapped[str | None]
    switch_mode: Mapped[str | None]

    __table_args__ = (
        sa.ForeignKeyConstraint(["paper_id", "active_ingestion_id"], ["ingestions.paper_id", "ingestions.ingestion_id"]),
        sa.ForeignKeyConstraint(["paper_id", "pending_ingestion_id"], ["ingestions.paper_id", "ingestions.ingestion_id"]),
        sa.CheckConstraint("active_ingestion_id IS NULL OR pending_ingestion_id IS NULL OR active_ingestion_id <> pending_ingestion_id"),
        sa.CheckConstraint("switch_mode IS NULL OR (switch_mode IN ('auto','keyword') AND pending_ingestion_id IS NOT NULL)"),
        sa.Index("papers_by_owner", "user_id", sa.desc("uploaded_at"), "paper_id"),
        sa.UniqueConstraint("user_id", "file_sha256"),
        sa.CheckConstraint("status IN ('processing','ready','failed','trashed')"),
    )


class Ingestion(CatalogBase):
    __tablename__ = "ingestions"

    ingestion_id: Mapped[str] = mapped_column(primary_key=True)
    paper_id: Mapped[str]
    status: Mapped[str]
    parser: Mapped[str]
    embedding_model: Mapped[str | None]
    chunk_count: Mapped[int] = mapped_column(server_default=sa.text("0"))
    error_message: Mapped[str | None]
    started_at: Mapped[str]
    finished_at: Mapped[str | None]
    title: Mapped[str | None]
    stage: Mapped[str] = mapped_column(server_default=sa.text("'registered'"))
    target_embedding_model: Mapped[str | None]
    embedding_dim: Mapped[int | None]
    embedding_status: Mapped[str] = mapped_column(server_default=sa.text("'disabled'"))
    embedding_retry_count: Mapped[int] = mapped_column(server_default=sa.text("0"))
    embedding_next_retry_at: Mapped[str | None]
    embedding_error: Mapped[str | None]
    embedding_updated_at: Mapped[str | None]
    embedding_claim: Mapped[str | None]

    __table_args__ = (
        sa.ForeignKeyConstraint(["paper_id"], ["papers.paper_id"]),
        sa.Index("one_ingestion", "paper_id", unique=True, sqlite_where=sa.text("status='processing'")),
        sa.Index("due_embeddings", "embedding_status", "embedding_next_retry_at"),
        sa.UniqueConstraint("paper_id", "ingestion_id"),
        sa.CheckConstraint("status IN ('processing','ready','failed')"),
        sa.CheckConstraint("stage IN ('registered','file_saved','parsed','chunked','indexed','completed')"),
        sa.CheckConstraint("embedding_status IN ('disabled','pending','processing','ready','failed')"),
        sa.CheckConstraint("embedding_retry_count BETWEEN 0 AND 5"),
        sa.CheckConstraint("(embedding_status='processing') = (embedding_claim IS NOT NULL)"),
        sa.CheckConstraint("embedding_next_retry_at IS NULL OR embedding_status='failed'"),
        sa.CheckConstraint("(embedding_status='ready' AND embedding_model IS NOT NULL AND target_embedding_model IS NOT NULL "
                           "AND embedding_model=target_embedding_model AND embedding_dim IS NOT NULL AND embedding_dim>0) "
                           "OR (embedding_status<>'ready' AND embedding_model IS NULL AND embedding_dim IS NULL)"),
    )


class Chunk(CatalogBase):
    __tablename__ = "chunks"

    chunk_id: Mapped[str] = mapped_column(primary_key=True)
    paper_id: Mapped[str]
    ingestion_id: Mapped[str]
    section_id: Mapped[str]
    section_type: Mapped[str]
    section_path: Mapped[str]
    page_number: Mapped[int | None]
    chunk_index: Mapped[int]
    text_sha256: Mapped[str]

    __table_args__ = (
        sa.ForeignKeyConstraint(["paper_id", "ingestion_id"], ["ingestions.paper_id", "ingestions.ingestion_id"]),
        sa.UniqueConstraint("ingestion_id", "chunk_index"),
        sa.CheckConstraint("length(text_sha256)=64 AND text_sha256 NOT GLOB '*[^0-9a-f]*'"),
    )
