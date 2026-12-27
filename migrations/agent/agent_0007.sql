-- 演示的正式要求随任务保存。普通对话和已有任务不补推断值。
ALTER TABLE runs ADD COLUMN presentation_spec_json TEXT
    CHECK (presentation_spec_json IS NULL OR json_type(presentation_spec_json)='object');
