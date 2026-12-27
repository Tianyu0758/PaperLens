-- 保留原任务行号、全部依赖与不可变范围。迁移入口在独立连接中核对外键后才提交。
CREATE TABLE next_runs (
    run_id TEXT PRIMARY KEY NOT NULL,
    session_id TEXT NOT NULL REFERENCES sessions(session_id),
    request_id TEXT NOT NULL,
    turn_index INTEGER NOT NULL CHECK(turn_index>0),
    question TEXT NOT NULL,
    mode TEXT NOT NULL CHECK(mode IN ('qa','agent')),
    model_config_id TEXT NOT NULL,
    model_config_revision INTEGER NOT NULL,
    model_name_snapshot TEXT NOT NULL,
    context_epoch INTEGER NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('queued','running','completed','failed','interrupted',
        'retry_wait','recovering','cancel_requested','cancelled','needs_confirmation')),
    stage TEXT NOT NULL,
    error_code TEXT,
    error TEXT,
    result_json TEXT NOT NULL DEFAULT '{}',
    retry_of TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    wait_for_batch INTEGER NOT NULL DEFAULT 0 CHECK(wait_for_batch IN (0,1) AND (wait_for_batch=0 OR status='queued')),
    ingestion_id TEXT,
    scope_snapshot_json TEXT,
    source_state_json TEXT,
    checkpoint_json TEXT CHECK(checkpoint_json IS NULL OR json_type(checkpoint_json)='object'),
    cancel_requested_at TEXT,
    UNIQUE(session_id,request_id),
    UNIQUE(session_id,turn_index),
    UNIQUE(run_id,session_id),
    UNIQUE(run_id,session_id,context_epoch),
    FOREIGN KEY(retry_of,session_id,context_epoch) REFERENCES next_runs(run_id,session_id,context_epoch)
);
INSERT INTO next_runs(rowid,run_id,session_id,request_id,turn_index,question,mode,model_config_id,
    model_config_revision,model_name_snapshot,context_epoch,status,stage,error_code,error,result_json,
    retry_of,created_at,started_at,finished_at,wait_for_batch,ingestion_id,scope_snapshot_json,source_state_json)
SELECT rowid,run_id,session_id,request_id,turn_index,question,mode,model_config_id,
    model_config_revision,model_name_snapshot,context_epoch,status,stage,error_code,error,result_json,
    retry_of,created_at,started_at,finished_at,wait_for_batch,ingestion_id,scope_snapshot_json,source_state_json
FROM runs;
DROP TABLE runs;
ALTER TABLE next_runs RENAME TO runs;
CREATE UNIQUE INDEX one_active_run ON runs(session_id)
    WHERE status IN ('running','retry_wait','recovering','cancel_requested','needs_confirmation')
    OR (status='queued' AND wait_for_batch=0);
CREATE INDEX batch_waiters ON runs(session_id,turn_index) WHERE wait_for_batch=1;
CREATE TRIGGER immutable_run_scope BEFORE UPDATE OF scope_snapshot_json,ingestion_id ON runs
WHEN NEW.scope_snapshot_json IS NOT OLD.scope_snapshot_json OR NEW.ingestion_id IS NOT OLD.ingestion_id
BEGIN
    SELECT RAISE(ABORT, 'run scope is immutable');
END;
ALTER TABLE artifacts ADD COLUMN output_key TEXT;
CREATE UNIQUE INDEX artifact_output ON artifacts(run_id,output_key) WHERE output_key IS NOT NULL;

-- 不把凭证、请求正文或推理内容写进调用台账。调度历史清理后保留调度 ID。
CREATE TABLE model_calls (
    call_id TEXT PRIMARY KEY NOT NULL,
    run_id TEXT REFERENCES runs(run_id),
    switch_id TEXT REFERENCES model_switches(switch_id),
    step_key TEXT NOT NULL,
    attempt_no INTEGER NOT NULL CHECK(attempt_no>0),
    dispatch_id TEXT NOT NULL,
    model_config_revision INTEGER NOT NULL,
    provider_request_id TEXT,
    state TEXT NOT NULL CHECK(state IN ('intent','succeeded','failed','unknown')),
    started_at TEXT NOT NULL,
    settled_at TEXT,
    result_ref TEXT,
    error_code TEXT,
    CHECK((run_id IS NULL)<>(switch_id IS NULL)),
    CHECK(state<>'succeeded' OR result_ref IS NOT NULL),
    UNIQUE(run_id,step_key,attempt_no),
    UNIQUE(switch_id,step_key,attempt_no)
);
CREATE INDEX calls_dispatch ON model_calls(dispatch_id,state);

-- 每次逻辑调度一行。网络重投沿用调度 ID，业务重试关闭旧行并创建新行。
CREATE TABLE task_outbox (
    dispatch_id TEXT PRIMARY KEY NOT NULL,
    task_kind TEXT NOT NULL CHECK(task_kind IN ('qa','agent','switch_summary')),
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
