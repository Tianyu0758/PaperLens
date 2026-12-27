"""用独立内存库验证版本冲突、重复提案、重规划上限和删除。"""

import sqlite3
from contextlib import closing

import pytest

from app.llm.provider import ProviderError
from app.tasks import plans
from migrations.baseline import snapshot


def test_plan_version_guard():
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript("PRAGMA foreign_keys=ON; CREATE TABLE runs(run_id TEXT PRIMARY KEY);"
                         "CREATE TABLE run_events(run_id TEXT REFERENCES runs ON DELETE CASCADE,"
                         "seq INTEGER,event_type TEXT,payload_json TEXT,created_at TEXT);"
                         "INSERT INTO runs VALUES('r');" + snapshot("agent", "agent_0010.sql"))

        def write(path, expected):
            with db:
                return plans.append(db, "r", "now", "汇报", path, "executor",
                                    expected=expected, reason="调整执行顺序" if expected else None)

        assert write("outline", 0) == 1
        assert write("html", 1) == 2
        assert write("html", 2) == 2
        with pytest.raises(ProviderError, match="route_changed"):
            write("outline", 1)
        assert write("render", 2) == 3
        assert write("html", 3) == 4
        with pytest.raises(ProviderError, match="replan_limit"):
            write("outline", 4)
        assert write("html", 4) == 4
        plan = plans.summary(db, "r")
        assert [s["depends_on"] for s in plan["stages"]] == [None, "draft", "render"]
        assert plan["stages"][0]["status"] == "running"
        assert db.execute("SELECT count(*) FROM run_plans").fetchone()[0] == 4
        versions = db.execute("""SELECT json_extract(payload_json,'$.version') FROM run_events
                                 WHERE event_type='plan.updated' ORDER BY seq""")
        assert [row[0] for row in versions] == [1,2,3,4]
        db.execute("DELETE FROM runs")
        assert not db.execute("SELECT * FROM run_events").fetchall()
        assert not db.execute("SELECT * FROM run_stages").fetchall()
