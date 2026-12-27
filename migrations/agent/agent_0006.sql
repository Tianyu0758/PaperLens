-- 仅保存有明确来源的演示要求。实际稿件内容及其版本仍由成果表管理。
CREATE TABLE working_memories (
    user_id TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
    context_epoch INTEGER NOT NULL,
    scope_hash TEXT NOT NULL,
    deck_id TEXT NOT NULL,
    source_run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    plan_id TEXT NOT NULL REFERENCES artifacts(artifact_id) ON DELETE CASCADE,
    goal_json TEXT NOT NULL,
    version INTEGER NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (user_id,session_id,context_epoch,scope_hash,deck_id),
    CHECK (context_epoch>0 AND version>0)
);
