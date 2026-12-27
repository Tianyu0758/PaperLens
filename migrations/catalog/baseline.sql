-- PaperLens 2.0 第一阶段 SQLite 结构快照。未来的结构变更请新增修订。

CREATE TABLE IF NOT EXISTS papers (
    paper_id TEXT PRIMARY KEY NOT NULL, user_id TEXT NOT NULL, file_sha256 TEXT NOT NULL,
    title TEXT NOT NULL, uploaded_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('processing','ready','failed','trashed')),
    active_ingestion_id TEXT,
    UNIQUE(user_id, file_sha256),
    FOREIGN KEY (paper_id, active_ingestion_id) REFERENCES ingestions(paper_id, ingestion_id)
);
CREATE INDEX IF NOT EXISTS papers_by_owner ON papers(user_id, uploaded_at DESC, paper_id);
CREATE TABLE IF NOT EXISTS ingestions (
    ingestion_id TEXT PRIMARY KEY NOT NULL, paper_id TEXT NOT NULL REFERENCES papers(paper_id),
    status TEXT NOT NULL CHECK(status IN ('processing','ready','failed')),
    parser TEXT NOT NULL, embedding_model TEXT, chunk_count INTEGER NOT NULL DEFAULT 0,
    error_message TEXT, started_at TEXT NOT NULL, finished_at TEXT,
    UNIQUE(paper_id, ingestion_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_ingestion ON ingestions(paper_id) WHERE status='processing';
CREATE TABLE IF NOT EXISTS chunks (
    chunk_id TEXT PRIMARY KEY NOT NULL, paper_id TEXT NOT NULL, ingestion_id TEXT NOT NULL,
    section_id TEXT NOT NULL, section_type TEXT NOT NULL, section_path TEXT NOT NULL,
    page_number INTEGER, chunk_index INTEGER NOT NULL, text TEXT NOT NULL,
    UNIQUE(ingestion_id, chunk_index),
    FOREIGN KEY (paper_id, ingestion_id) REFERENCES ingestions(paper_id, ingestion_id)
);
