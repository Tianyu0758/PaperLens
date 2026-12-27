-- 只为已确认为空的目录创建新结构，正文由 PostgreSQL 唯一保存。
CREATE TABLE papers (
    paper_id TEXT PRIMARY KEY NOT NULL, user_id TEXT NOT NULL, file_sha256 TEXT NOT NULL,
    title TEXT NOT NULL, uploaded_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('processing','ready','failed','trashed')),
    active_ingestion_id TEXT, pending_ingestion_id TEXT, switch_mode TEXT,
    CHECK(switch_mode IS NULL OR (switch_mode IN ('auto','keyword') AND pending_ingestion_id IS NOT NULL)),
    UNIQUE(user_id, file_sha256),
    CHECK(active_ingestion_id IS NULL OR pending_ingestion_id IS NULL OR active_ingestion_id <> pending_ingestion_id),
    FOREIGN KEY (paper_id, active_ingestion_id) REFERENCES ingestions(paper_id, ingestion_id),
    FOREIGN KEY (paper_id, pending_ingestion_id) REFERENCES ingestions(paper_id, ingestion_id)
);
CREATE INDEX papers_by_owner ON papers(user_id, uploaded_at DESC, paper_id);
CREATE TABLE ingestions (
    ingestion_id TEXT PRIMARY KEY NOT NULL, paper_id TEXT NOT NULL REFERENCES papers(paper_id),
    status TEXT NOT NULL CHECK(status IN ('processing','ready','failed')),
    parser TEXT NOT NULL, embedding_model TEXT, chunk_count INTEGER NOT NULL DEFAULT 0,
    error_message TEXT, started_at TEXT NOT NULL, finished_at TEXT,
    title TEXT, stage TEXT NOT NULL DEFAULT 'registered',
    target_embedding_model TEXT, embedding_dim INTEGER, embedding_status TEXT NOT NULL DEFAULT 'disabled',
    embedding_retry_count INTEGER NOT NULL DEFAULT 0, embedding_next_retry_at TEXT,
    embedding_error TEXT, embedding_updated_at TEXT, embedding_claim TEXT,
    UNIQUE(paper_id, ingestion_id),
    CHECK(stage IN ('registered','file_saved','parsed','chunked','indexed','completed')),
    CHECK(embedding_status IN ('disabled','pending','processing','ready','failed')),
    CHECK(embedding_retry_count BETWEEN 0 AND 5),
    CHECK((embedding_status='processing') = (embedding_claim IS NOT NULL)),
    CHECK(embedding_next_retry_at IS NULL OR embedding_status='failed'),
    CHECK((embedding_status='ready' AND embedding_model IS NOT NULL AND target_embedding_model IS NOT NULL
           AND embedding_model=target_embedding_model AND embedding_dim IS NOT NULL AND embedding_dim>0)
       OR (embedding_status<>'ready' AND embedding_model IS NULL AND embedding_dim IS NULL))
);
CREATE UNIQUE INDEX one_ingestion ON ingestions(paper_id) WHERE status='processing';
CREATE INDEX due_embeddings ON ingestions(embedding_status,embedding_next_retry_at);
CREATE TABLE chunks (
    chunk_id TEXT PRIMARY KEY NOT NULL, paper_id TEXT NOT NULL, ingestion_id TEXT NOT NULL,
    section_id TEXT NOT NULL, section_type TEXT NOT NULL, section_path TEXT NOT NULL,
    page_number INTEGER, chunk_index INTEGER NOT NULL,
    text_sha256 TEXT NOT NULL CHECK(length(text_sha256)=64 AND text_sha256 NOT GLOB '*[^0-9a-f]*'),
    UNIQUE(ingestion_id, chunk_index),
    FOREIGN KEY (paper_id, ingestion_id) REFERENCES ingestions(paper_id, ingestion_id)
);
