-- 保存每轮执行的计划版本和串行阶段。
CREATE TABLE run_plans (
	run_id TEXT NOT NULL, 
	version INTEGER NOT NULL, 
	goal TEXT NOT NULL, 
	delivery TEXT NOT NULL, 
	source TEXT NOT NULL, 
	reason TEXT, 
	created_at TEXT NOT NULL, 
	PRIMARY KEY (run_id, version), 
	CHECK (version BETWEEN 1 AND 4), 
	FOREIGN KEY(run_id) REFERENCES runs (run_id) ON DELETE CASCADE
);
CREATE TABLE run_stages (
	run_id TEXT NOT NULL, 
	version INTEGER NOT NULL, 
	stage_id TEXT NOT NULL, 
	position INTEGER NOT NULL, 
	goal TEXT NOT NULL, 
	depends_on TEXT, 
	check_name TEXT NOT NULL, 
	status TEXT NOT NULL, 
	result_ref TEXT, 
	gap TEXT, 
	PRIMARY KEY (run_id, version, stage_id), 
	FOREIGN KEY(run_id, version) REFERENCES run_plans (run_id, version) ON DELETE CASCADE, 
	UNIQUE (run_id, version, position), 
	CHECK (status IN ('pending','running','passed','blocked','failed','superseded'))
);
