-- 允许同一对话排队等待新批次，仍由唯一索引限制同一时刻只能执行一个任务。
ALTER TABLE runs ADD COLUMN wait_for_batch INTEGER NOT NULL DEFAULT 0 CHECK(wait_for_batch IN (0,1) AND (wait_for_batch=0 OR status='queued'));
DROP INDEX one_active_run;
CREATE UNIQUE INDEX one_active_run ON runs(session_id) WHERE status='running' OR (status='queued' AND wait_for_batch=0);
CREATE INDEX batch_waiters ON runs(session_id, turn_index) WHERE wait_for_batch=1;
