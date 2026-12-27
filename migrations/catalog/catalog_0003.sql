-- 每次逻辑调度一行。网络重投沿用调度 ID，业务重试关闭旧行并创建新行。
CREATE TABLE task_outbox (
    dispatch_id TEXT PRIMARY KEY NOT NULL,
    task_kind TEXT NOT NULL CHECK(task_kind IN ('ingest','embed')),
    task_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    attempt_no INTEGER NOT NULL,
    stream TEXT NOT NULL CHECK(stream = CASE WHEN task_kind='switch_summary' THEN 'agent' ELSE task_kind END),
    delivery_state TEXT NOT NULL CHECK(delivery_state IN ('blocked','pending','publishing','published','cancelled','dead')),
    available_at TEXT NOT NULL,
    published_at TEXT,
    stream_id TEXT,
    publish_attempts INTEGER NOT NULL DEFAULT 0,
    last_error_code TEXT,
    reserved_at TEXT,
    reserve_until TEXT,
    claim_token TEXT,
    execution_epoch INTEGER NOT NULL,
    lease_until TEXT,
    created_at TEXT NOT NULL,
    queue_deadline TEXT,
    execution_deadline TEXT,
    closed_at TEXT,
    CHECK(attempt_no>0 AND execution_epoch>0 AND publish_attempts>=0),
    CHECK((reserved_at IS NULL)=(reserve_until IS NULL)),
    CHECK((claim_token IS NULL)=(lease_until IS NULL)),
    CHECK(reserve_until IS NULL OR claim_token IS NULL),
    CHECK(closed_at IS NULL OR (reserve_until IS NULL AND claim_token IS NULL)),
    UNIQUE(task_kind,task_id,attempt_no)
);
CREATE UNIQUE INDEX one_open_dispatch ON task_outbox(task_kind,task_id) WHERE closed_at IS NULL;
CREATE INDEX dispatch_ready ON task_outbox(delivery_state,available_at);
CREATE INDEX dispatch_owner ON task_outbox(user_id,stream,available_at);
CREATE INDEX dispatch_lease ON task_outbox(lease_until);
