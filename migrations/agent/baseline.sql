-- PaperLens 2.0 第一阶段 SQLite 结构快照。未来的结构变更请新增修订。

CREATE TABLE IF NOT EXISTS users (
    user_id TEXT PRIMARY KEY NOT NULL,
    username TEXT NOT NULL CHECK (length(username) BETWEEN 3 AND 24
        AND username NOT GLOB '*[^A-Za-z0-9_]*'),
    username_key TEXT GENERATED ALWAYS AS (lower(username)) STORED NOT NULL UNIQUE,
    display_name TEXT NOT NULL CHECK (length(trim(display_name)) BETWEEN 1 AND 32),
    password_hash TEXT NOT NULL CHECK (length(password_hash) > 0),
    role TEXT NOT NULL DEFAULT 'user' CHECK (role IN ('user','admin')),
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','disabled')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS auth_sessions (
    auth_session_id TEXT PRIMARY KEY NOT NULL,
    user_id TEXT NOT NULL REFERENCES users(user_id),
    token_hash TEXT NOT NULL UNIQUE,
    remember_token_hash TEXT UNIQUE,
    previous_remember_hash TEXT,
    created_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    remember_expires_at TEXT,
    revoked_at TEXT,
    CHECK ((remember_token_hash IS NULL) = (remember_expires_at IS NULL))
);
CREATE INDEX IF NOT EXISTS auth_by_user ON auth_sessions(user_id);
CREATE INDEX IF NOT EXISTS auth_previous ON auth_sessions(previous_remember_hash)
    WHERE previous_remember_hash IS NOT NULL;

CREATE TABLE IF NOT EXISTS user_model_configs (
    config_id TEXT PRIMARY KEY NOT NULL,
    user_id TEXT NOT NULL REFERENCES users(user_id),
    config_name TEXT NOT NULL CHECK(length(trim(config_name)) BETWEEN 1 AND 40),
    base_url TEXT NOT NULL,
    model_name TEXT NOT NULL,
    api_key_ciphertext BLOB NOT NULL,
    key_version INTEGER NOT NULL CHECK(key_version > 0),
    is_default INTEGER NOT NULL CHECK(is_default IN (0,1)),
    revision INTEGER NOT NULL DEFAULT 1 CHECK(revision > 0),
    last_test_at TEXT,
    last_test_result TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(user_id, config_name),
    CHECK((last_test_at IS NULL) = (last_test_result IS NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS one_default_model_per_user
    ON user_model_configs(user_id) WHERE is_default=1;

CREATE TRIGGER IF NOT EXISTS prevent_username_change
BEFORE UPDATE OF username ON users WHEN NEW.username <> OLD.username
BEGIN
    SELECT RAISE(ABORT, 'username is immutable');
END;

-- 维护者通过本机维护账号时也要使旧登录失效，重新启用不能复活旧凭证。
CREATE TRIGGER IF NOT EXISTS revoke_after_user_change
AFTER UPDATE OF password_hash, status, role ON users
WHEN NEW.password_hash <> OLD.password_hash OR NEW.role <> OLD.role OR NEW.status <> OLD.status
BEGIN
    UPDATE auth_sessions SET revoked_at = strftime('%Y-%m-%dT%H:%M:%f000Z', 'now')
    WHERE user_id = NEW.user_id AND revoked_at IS NULL;
END;

CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY NOT NULL,
    user_id TEXT NOT NULL REFERENCES users(user_id),
    paper_id TEXT,
    source_deleted_at TEXT,
    title TEXT NOT NULL,
    custom_title INTEGER NOT NULL DEFAULT 0 CHECK(custom_title IN (0,1)),
    model_config_id TEXT,
    model_config_revision INTEGER,
    model_binding_hash TEXT,
    context_epoch INTEGER NOT NULL DEFAULT 1 CHECK(context_epoch>0),
    context_summary TEXT NOT NULL DEFAULT '',
    summary_through_turn INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK ((model_config_id IS NULL) = (model_config_revision IS NULL)),
    CHECK ((model_config_id IS NULL) = (model_binding_hash IS NULL))
);
CREATE INDEX IF NOT EXISTS sessions_recent ON sessions(user_id,updated_at DESC,session_id);
CREATE INDEX IF NOT EXISTS sessions_paper ON sessions(user_id,paper_id);

CREATE TABLE IF NOT EXISTS runs (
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
    ingestion_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('queued','running','completed','failed','interrupted')),
    stage TEXT NOT NULL,
    error_code TEXT,
    error TEXT,
    result_json TEXT NOT NULL DEFAULT '{}',
    retry_of TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    UNIQUE(session_id, request_id),
    UNIQUE(session_id, turn_index),
    UNIQUE(run_id,session_id),
    UNIQUE(run_id,session_id,context_epoch),
    FOREIGN KEY(retry_of,session_id,context_epoch) REFERENCES runs(run_id,session_id,context_epoch)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_run ON runs(session_id) WHERE status IN ('queued','running');
CREATE TABLE IF NOT EXISTS messages (
    message_id TEXT PRIMARY KEY NOT NULL,
    session_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    sequence_index INTEGER NOT NULL,
    scope TEXT NOT NULL,
    parent_call_id TEXT,
    native_id TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('human','ai','tool')),
    message_json TEXT NOT NULL,
    visible INTEGER NOT NULL DEFAULT 0 CHECK(visible IN (0,1)),
    created_at TEXT NOT NULL,
    UNIQUE(run_id,sequence_index),
    UNIQUE(run_id,scope,native_id),
    FOREIGN KEY(run_id,session_id) REFERENCES runs(run_id,session_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_visible_role ON messages(run_id,role) WHERE visible=1;
CREATE TABLE IF NOT EXISTS run_events (
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    seq INTEGER NOT NULL CHECK(seq>0),
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(run_id,seq)
);

CREATE UNIQUE INDEX IF NOT EXISTS session_owner ON sessions(session_id,user_id);
CREATE TABLE IF NOT EXISTS artifacts (
    artifact_id TEXT PRIMARY KEY NOT NULL,
    user_id TEXT NOT NULL REFERENCES users(user_id),
    session_id TEXT,
    run_id TEXT,
    paper_id TEXT,
    ingestion_id TEXT NOT NULL,
    context_epoch INTEGER NOT NULL CHECK(context_epoch>0),
    kind TEXT NOT NULL,
    filename TEXT NOT NULL,
    media_type TEXT NOT NULL,
    size_bytes INTEGER NOT NULL CHECK(size_bytes>0),
    sha256 TEXT NOT NULL,
    deck_id TEXT,
    revision INTEGER NOT NULL CHECK(revision>0),
    source_artifact_id TEXT,
    status TEXT NOT NULL DEFAULT 'available' CHECK(status IN ('available','trashed')),
    created_at TEXT NOT NULL,
    CHECK ((session_id IS NULL) = (run_id IS NULL)),
    FOREIGN KEY(session_id,user_id) REFERENCES sessions(session_id,user_id),
    FOREIGN KEY(run_id,session_id,context_epoch) REFERENCES runs(run_id,session_id,context_epoch)
);
CREATE INDEX IF NOT EXISTS artifacts_by_owner ON artifacts(user_id,created_at DESC);
CREATE INDEX IF NOT EXISTS artifacts_by_session ON artifacts(session_id,context_epoch,created_at DESC);
CREATE INDEX IF NOT EXISTS artifacts_by_run ON artifacts(run_id);
CREATE UNIQUE INDEX IF NOT EXISTS deck_version ON artifacts(user_id,deck_id,revision) WHERE kind='plan';
CREATE TRIGGER IF NOT EXISTS immutable_artifact_owner
BEFORE UPDATE OF user_id ON artifacts WHEN NEW.user_id<>OLD.user_id
BEGIN
    SELECT RAISE(ABORT, 'artifact owner is immutable');
END;

CREATE TABLE IF NOT EXISTS model_switches (
    switch_id TEXT PRIMARY KEY NOT NULL,
    session_id TEXT NOT NULL REFERENCES sessions(session_id),
    request_id TEXT NOT NULL,
    source_epoch INTEGER NOT NULL,
    source_config_id TEXT NOT NULL,
    source_revision INTEGER NOT NULL,
    source_label TEXT NOT NULL,
    target_config_id TEXT NOT NULL,
    target_revision INTEGER NOT NULL,
    target_label TEXT NOT NULL,
    ingestion_id TEXT NOT NULL,
    through_turn INTEGER NOT NULL,
    last_turn INTEGER NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('generating','ready','confirmed','cancelled','failed','expired','unknown')),
    summary TEXT NOT NULL DEFAULT '',
    authorized_artifacts TEXT NOT NULL DEFAULT '[]',
    error_code TEXT,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    confirmed_at TEXT,
    UNIQUE(session_id,request_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_pending_switch ON model_switches(session_id)
    WHERE status IN ('generating','ready');
CREATE UNIQUE INDEX IF NOT EXISTS one_confirmed_switch ON model_switches(session_id,source_epoch)
    WHERE status='confirmed';

CREATE TABLE IF NOT EXISTS deletion_batches (
    deletion_id TEXT PRIMARY KEY NOT NULL,
    user_id TEXT NOT NULL REFERENCES users(user_id),
    request_id TEXT NOT NULL,
    target_type TEXT NOT NULL,
    target_id TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    preview_version TEXT NOT NULL,
    kept_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(user_id,request_id),
    UNIQUE(deletion_id,user_id)
);
CREATE TABLE IF NOT EXISTS trash_items (
    trash_id TEXT PRIMARY KEY NOT NULL,
    deletion_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    resource_type TEXT NOT NULL CHECK(resource_type IN ('paper','session','artifact')),
    resource_id TEXT NOT NULL,
    display_json TEXT NOT NULL,
    trashed_at TEXT NOT NULL,
    purge_after TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('trashed','restoring','restored','purging','purged')),
    action_id TEXT,
    error TEXT,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(deletion_id,user_id) REFERENCES deletion_batches(deletion_id,user_id),
    UNIQUE(deletion_id,resource_type,resource_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_open_item ON trash_items(user_id,resource_type,resource_id)
    WHERE status IN ('trashed','restoring','purging');
CREATE INDEX IF NOT EXISTS trash_expiry ON trash_items(status,purge_after);
CREATE INDEX IF NOT EXISTS trash_actions ON trash_items(user_id,action_id);
CREATE INDEX IF NOT EXISTS trash_owner ON trash_items(user_id,trashed_at DESC);
CREATE VIEW IF NOT EXISTS live_sessions AS SELECT s.* FROM sessions s WHERE NOT EXISTS (
    SELECT 1 FROM trash_items t WHERE t.user_id=s.user_id AND t.resource_type='session'
      AND t.resource_id=s.session_id AND t.status IN ('trashed','restoring','purging'));
