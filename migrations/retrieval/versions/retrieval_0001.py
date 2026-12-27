"""检索库初始版本。按账号、论文和批次保存正文、可选向量与 BM25 倒排记录。"""

from alembic import op

revision = "retrieval_0001"
down_revision = None


def upgrade():
    op.execute("CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public")
    op.execute("""
        CREATE TABLE paperlens_retrieval.chunk_contents (
            chunk_id UUID PRIMARY KEY,
            user_id UUID NOT NULL,
            paper_id UUID NOT NULL,
            ingestion_id UUID NOT NULL,
            section_type TEXT NOT NULL,
            text TEXT NOT NULL,
            token_count INTEGER NOT NULL,
            embedding_model TEXT,
            embedding_dim INTEGER,
            embedding vector,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT uq_content_scope UNIQUE (user_id, paper_id, ingestion_id, chunk_id),
            CONSTRAINT ck_content_length CHECK (token_count >= 0),
            CONSTRAINT ck_content_embedding CHECK (
                (embedding IS NULL AND embedding_model IS NULL AND embedding_dim IS NULL)
                OR (embedding IS NOT NULL AND embedding_model IS NOT NULL AND btrim(embedding_model) <> ''
                    AND embedding_dim IS NOT NULL AND embedding_dim = vector_dims(embedding)
                    AND vector_norm(embedding) > 0)
            )
        )
    """)
    op.execute("""
        CREATE INDEX ix_content_section ON paperlens_retrieval.chunk_contents
            (user_id, paper_id, ingestion_id, section_type)
    """)
    op.execute("""
        CREATE INDEX ix_content_qwen_1024_cosine ON paperlens_retrieval.chunk_contents
            USING hnsw ((embedding::vector(1024)) vector_cosine_ops)
            WHERE embedding_model = 'Qwen/Qwen3-Embedding-0.6B'
                AND embedding_dim = 1024 AND embedding IS NOT NULL
    """)
    op.execute("""
        CREATE TABLE paperlens_retrieval.bm25_postings (
            chunk_id UUID NOT NULL,
            term TEXT NOT NULL,
            user_id UUID NOT NULL,
            paper_id UUID NOT NULL,
            ingestion_id UUID NOT NULL,
            tf INTEGER NOT NULL,
            PRIMARY KEY (chunk_id, term),
            CONSTRAINT fk_posting_scope FOREIGN KEY (user_id, paper_id, ingestion_id, chunk_id)
                REFERENCES paperlens_retrieval.chunk_contents (user_id, paper_id, ingestion_id, chunk_id)
                ON DELETE CASCADE,
            CONSTRAINT ck_posting_term_tf CHECK (term <> '' AND tf > 0)
        )
    """)
    op.execute("""
        CREATE INDEX ix_posting_term ON paperlens_retrieval.bm25_postings
            (user_id, term, paper_id, ingestion_id)
    """)


def downgrade():
    raise RuntimeError("检索库可能含有论文原文，不能自动删除初始结构。请使用一致性备份。")
