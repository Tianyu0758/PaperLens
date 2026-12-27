"""在隔离的 Redis、pgvector 与两个独立 Worker 进程间核对 HTML 中断接管的调用树。"""

import asyncio
import json

import pytest

from app import observability as obs
from tests.test_chat import done, send, setup
from tests.test_qa_streams import api, count, pytestmark, queue_env, worker
from tests.test_research_streams import MODULE


@pytest.mark.parametrize("stage,exit_code", [("html", 23), ("report", 24)])
def test_worker_trace_recovery(queue_env, tmp_path, monkeypatch, stage, exit_code):
    sink = obs.MemoryCollector()
    monkeypatch.setenv("PAPERLENS_TEST_TRACE_NAMESPACE", sink.namespace.hex())
    log = tmp_path / "observations.jsonl"

    def worker_records():
        return [json.loads(l) for l in log.read_text(encoding="utf-8").splitlines() if l.endswith("}")]

    async def scenario():
        async with api(tmp_path) as (app, client):
            app.state.chat.observations = sink
            _, _, chat, data = await setup(client)
            flag = tmp_path / ("lose_" + stage)
            flag.touch()
            async with worker(tmp_path, MODULE) as proc:
                path = await send(client, chat, dict(data, mode="agent", question="制作组会 HTML"))
                assert await asyncio.to_thread(proc.wait, timeout=24) == exit_code
            flag.unlink()
            before = worker_records()
            assert count(tmp_path) == 9 == obs.summarize(before)["model_calls"]
            with app.state.chat.store.db.connection(write=True) as db:
                db.execute("UPDATE task_outbox SET lease_until='2000' WHERE closed_at IS NULL")
            async with worker(tmp_path, MODULE):
                await done(client, path)
                for _ in range(100):
                    rows = worker_records()
                    if any(r["status"] == "completed" for r in rows):
                        break
                    await asyncio.sleep(.025)
                assert count(tmp_path) == 9
                assert (tmp_path / "checks").read_text().splitlines() == ["check"]
            root, = sink.snapshot()
            summary = obs.summarize([root, *rows])
            print("recovery", stage, summary)
            assert summary["traces"] == 1 and summary["executions"] == 2
            assert summary["unfinished_executions"] == 1 and summary["model_calls"] == 9
            assert summary["missing_parents"] == 0
            assert obs.summarize(reversed([root, *rows])) == summary
            executions = {r["epoch"]: r for r in rows if r["kind"] == "execution"}
            assert executions[1]["status"] == "unknown" and executions[2]["status"] == "completed"
            assert all(r["parent_id"] == root["span_id"] for r in executions.values())
            after = rows[len(before):]
            assert not any(r["kind"] == "generation" for r in after)
            resumed, = [r for r in after if r["name"] == "resume" and r["duration_ns"] is not None]
            assert resumed["reused"] == (stage == "report")
            recovery, = [r for r in after if r["kind"]=="recovery" and r["name"]==stage and r["status"]=="ok"]
            assert recovery["parent_id"] == executions[2]["span_id"]
            assert resumed["parent_id"] == recovery["span_id"]
            assert any(r["kind"]=="recovery" and r["name"]=="checkpoint" and r["status"]=="ok" for r in after)
            assert summary["recovery_attempts"] == summary["recovered_runs"] == 1
            assert summary["timed_runs"] == 1 and summary["mean_run_ms"] > 0
            completed = [r for r in rows if r["name"] == "inspect" and r["status"] == "ok"]
            assert len(completed) == 1 and (completed[0] in after) == (stage == "html")
            assert sum(r["name"] == "inspect" and r["status"] == "unknown" for r in before) == 1
            assert path.split("/")[-1] not in log.read_text()

    asyncio.run(scenario())
