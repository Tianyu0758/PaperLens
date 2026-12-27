-- 在原有 11 张 Agent 表内增加会话范围和任务快照。旧会话只继承原论文，缺失来源保持只读。
ALTER TABLE sessions ADD COLUMN scope_mode TEXT NOT NULL DEFAULT 'selected' CHECK(scope_mode IN ('auto','selected','library'));
ALTER TABLE sessions ADD COLUMN selected_paper_ids_json TEXT NOT NULL DEFAULT '[]' CHECK(json_type(selected_paper_ids_json)='array');
ALTER TABLE sessions ADD COLUMN focus_paper_id TEXT;
ALTER TABLE sessions ADD COLUMN scope_revision INTEGER NOT NULL DEFAULT 1 CHECK(scope_revision>0);
ALTER TABLE sessions ADD COLUMN summary_sources_json TEXT;
UPDATE sessions SET selected_paper_ids_json=json_array(paper_id), focus_paper_id=paper_id WHERE paper_id IS NOT NULL;

-- 仅替换原来必填的单批次列，保留原表、行号、子表外键、触发器、索引和等待队列。
ALTER TABLE runs ADD COLUMN source_batch TEXT;
UPDATE runs SET source_batch=ingestion_id;
ALTER TABLE runs DROP COLUMN ingestion_id;
ALTER TABLE runs RENAME COLUMN source_batch TO ingestion_id;
ALTER TABLE runs ADD COLUMN scope_snapshot_json TEXT;
ALTER TABLE runs ADD COLUMN source_state_json TEXT;
ALTER TABLE artifacts ADD COLUMN source_batch TEXT;
UPDATE artifacts SET source_batch=ingestion_id;
ALTER TABLE artifacts DROP COLUMN ingestion_id;
ALTER TABLE artifacts RENAME COLUMN source_batch TO ingestion_id;
ALTER TABLE artifacts ADD COLUMN sources_json TEXT;
ALTER TABLE model_switches ADD COLUMN source_batch TEXT;
UPDATE model_switches SET source_batch=ingestion_id;
ALTER TABLE model_switches DROP COLUMN ingestion_id;
ALTER TABLE model_switches RENAME COLUMN source_batch TO ingestion_id;
ALTER TABLE model_switches ADD COLUMN sources_json TEXT;

-- 不从今天的目录猜测历史批次。无法还原的历史记录留空，不授予读取权限。
UPDATE runs AS r SET scope_snapshot_json=json_object(
    'format_version',1,'scope_revision',1,'scope_mode','selected','coverage','required',
    'targets',json_array(json_object('paper_id',s.paper_id,'ingestion_id',r.ingestion_id)),
    'required_paper_ids',json_array(s.paper_id),'skipped',json_array())
FROM sessions s WHERE s.session_id=r.session_id AND s.paper_id IS NOT NULL;
UPDATE runs SET source_state_json=json_object('reading',json_array(),'used',json_extract(scope_snapshot_json,'$.targets'),
    'skipped',json_array()) WHERE scope_snapshot_json IS NOT NULL AND status='completed';
UPDATE artifacts SET sources_json=json_array(json_object('paper_id',paper_id,'ingestion_id',ingestion_id))
WHERE paper_id IS NOT NULL;
UPDATE model_switches AS m SET sources_json=json_array(json_object('paper_id',s.paper_id,'ingestion_id',m.ingestion_id))
FROM sessions s WHERE s.session_id=m.session_id AND s.paper_id IS NOT NULL;
CREATE TRIGGER immutable_run_scope BEFORE UPDATE OF scope_snapshot_json,ingestion_id ON runs
WHEN NEW.scope_snapshot_json IS NOT OLD.scope_snapshot_json OR NEW.ingestion_id IS NOT OLD.ingestion_id
BEGIN
    SELECT RAISE(ABORT, 'run scope is immutable');
END;
