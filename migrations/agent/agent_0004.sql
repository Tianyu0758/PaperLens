-- 文件配额、恢复日志、跨会话授权与版本计数。旧文件沿用原路径，不追溯设置过期时间。
ALTER TABLE users ADD COLUMN quota_bytes INTEGER NOT NULL DEFAULT 2147483648 CHECK(quota_bytes>0);
ALTER TABLE users ADD COLUMN storage_pending TEXT;
ALTER TABLE sessions ADD COLUMN imports_json TEXT NOT NULL DEFAULT '[]';
ALTER TABLE sessions ADD COLUMN revisions_json TEXT NOT NULL DEFAULT '{}';
ALTER TABLE artifacts ADD COLUMN dependencies_json TEXT;
ALTER TABLE artifacts ADD COLUMN layout INTEGER NOT NULL DEFAULT 1 CHECK(layout IN (1,2));
ALTER TABLE artifacts ADD COLUMN expires_at TEXT;
CREATE INDEX artifact_expiry ON artifacts(expires_at) WHERE expires_at IS NOT NULL;
UPDATE sessions SET revisions_json=(
 SELECT json_group_object(deck_id,latest) FROM (
   SELECT deck_id,max(revision) AS latest FROM artifacts
   WHERE session_id=sessions.session_id AND deck_id IS NOT NULL GROUP BY deck_id
 )
);
