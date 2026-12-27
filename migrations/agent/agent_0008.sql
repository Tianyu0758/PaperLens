-- 只关联新受理的任务。既有消息、运行和稿件保持原样，不猜测早期对话的焦点。
CREATE TABLE conversation_tasks (
    task_id TEXT PRIMARY KEY NOT NULL,
    session_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    context_epoch INTEGER NOT NULL CHECK (context_epoch > 0),
    kind TEXT NOT NULL CHECK (kind IN ('question','presentation')),
    goal TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (session_id,user_id) REFERENCES sessions(session_id,user_id) ON DELETE CASCADE
);
CREATE INDEX conversation_tasks_session ON conversation_tasks(session_id,context_epoch);
ALTER TABLE sessions ADD COLUMN focus_task_id TEXT;
ALTER TABLE sessions ADD COLUMN focus_revision INTEGER NOT NULL DEFAULT 0 CHECK (focus_revision >= 0);
ALTER TABLE runs ADD COLUMN conversation_task_id TEXT REFERENCES conversation_tasks(task_id);
ALTER TABLE runs ADD COLUMN continued_from_run_id TEXT REFERENCES runs(run_id);
ALTER TABLE runs ADD COLUMN route_action TEXT CHECK (route_action IN ('start','resume','render','retry'));
CREATE INDEX runs_conversation_task ON runs(conversation_task_id,turn_index);
