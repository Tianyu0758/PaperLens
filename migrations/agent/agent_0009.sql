-- 只保存用于核对的任务快照和已校验决策。历史请求不推断路由来源。
ALTER TABLE runs ADD COLUMN route_source TEXT CHECK (route_source IN ('rule','model'));
ALTER TABLE runs ADD COLUMN route_snapshot_json TEXT CHECK (route_snapshot_json IS NULL OR json_type(route_snapshot_json)='object');
ALTER TABLE runs ADD COLUMN decision_json TEXT CHECK (decision_json IS NULL OR json_type(decision_json)='object');
