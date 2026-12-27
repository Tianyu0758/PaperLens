"""Q2、H1 的断网演练。走真实数据库和文件版本，模拟服务商，核验收费出口、截图与中断。"""

import json

import pytest

from app.agents.agent import MAIN
from app.llm import provider
from tests.phase4_tasks import LIMIT, TaskProbe, batch, prior_budget, write_report
from tests.pilot_fixtures import CASES, reply
from tests.test_chat import CONFIG
from tests.test_phase4_pilot import fake_response


@pytest.fixture
def anyio_backend():
    return "asyncio"


def test_batch_limits():
    probe = TaskProbe("not-real", lambda *args: pytest.fail("禁止请求"), prior_cost=LIMIT)
    probe.begin("Q2", 1)
    payload = dict(messages=[dict(role="system", content=MAIN), dict(role="user", content=CASES["Q2"][0])],
                   model="deepseek-flash", thinking={"type":"disabled"}, max_tokens=3000)
    with pytest.raises(provider.ProviderError):
        probe.request("api.deepseek.com", 443, "/chat/completions", CONFIG["api_key"], payload)
    assert not probe.calls and "余额" in probe.stop_reason


def test_budget_unknown_stops(tmp_path):
    (tmp_path/"q1.json").write_text(json.dumps(dict(case="Q1",model="deepseek-flash",requests=[{}])))
    with pytest.raises(ValueError):
        prior_budget(tmp_path)
    with pytest.raises(ValueError):
        write_report(tmp_path, {"answer":"sensitive-for-test"}, "sensitive-for-test")
    assert not (tmp_path/"report.json").exists()


@pytest.mark.anyio
@pytest.mark.parametrize("reject", [False, True])
async def test_synthetic_tasks(paper_db, tmp_path, monkeypatch, reject):
    monkeypatch.setenv("PAPERLENS_QA_QUEUE","local")
    monkeypatch.setenv("PAPERLENS_RAG_QUEUE","local")
    monkeypatch.setattr(provider, "_resolve", lambda *_: pytest.fail("禁止联网"))
    folder = tmp_path / "out"
    folder.mkdir()
    def fake(host, port, path, key, payload):
        assert key == "local-only-secret"
        assert all(t["function"]["name"] != "execute_python" for t in payload.get("tools",[]))
        if reject and probe.case == "H1":
            return 402, b""
        return fake_response(reply(probe.case, probe.turn, payload), {"prompt_tokens":100,"completion_tokens":20})

    probe = TaskProbe("local-only-secret", fake)
    report = await batch(tmp_path/"app", folder, probe)
    raw = (folder/"report.json").read_text(encoding="utf8")
    assert json.loads(raw) == report and "local-only-secret" not in raw
    q2, h1 = report["cases"]
    assert q2["status"] == "pending_review" and "85%" in q2["turns"][0]["sources"][0]["text"]
    if reject:
        assert len(h1["turns"]) == 1 and h1["status"] == "failed"
        assert "402" in h1["turns"][0]["error"] and len(probe.calls) == 3
    else:
        assert h1["status"] == "pending_review", h1["turns"][-1]
        assert h1["turns"][1]["requests"] == 0 and h1["turns"][2]["page_2_title"] == "实验设计"
        assert len(list(folder.glob("*.html"))) == 2 and len(list(folder.glob("*.png"))) == 8
        assert any(c["stage"] == "plan_json" for c in probe.calls)
