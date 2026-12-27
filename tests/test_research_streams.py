"""用独立进程验证真实流上的研究任务、模型切换、进程退出与按成果续办。"""

import asyncio

import pytest

from tests.test_agent import file_list
from tests.test_chat import CONFIG, ROOT, done, send, setup
from tests.test_qa_streams import api, count, pytestmark, queue_env, worker
from tests.test_switches import begin, confirm

MODULE = "tests.research_worker_fixture"


@pytest.mark.parametrize("scenario_name", ["normal","inspect_only","multiple","position","ledger"])
def test_resume_after_evidence(queue_env, tmp_path, scenario_name):
    """主助手完成查证即退出，接管时只回读定位，不能重跑已完成阶段。"""
    import json
    async def scenario():
        async with api(tmp_path) as (app, client):
            _, _, chat, data = await setup(client)
            data.pop("mode")
            for marker in ("outline_only","structured","lose_evidence",scenario_name):
                (tmp_path/marker).touch()
            async with worker(tmp_path,MODULE) as proc:
                path = await send(client,chat,dict(data,question="先查看论文结构并查证方法，再做组会汇报大纲"))
                assert await asyncio.to_thread(proc.wait,timeout=25)==28
            (tmp_path/"lose_evidence").unlink()
            before = count(tmp_path)
            with app.state.chat.store.db.connection(write=True) as db:
                raw = db.execute("SELECT checkpoint_json FROM runs").fetchone()[0]
                snapshot = json.loads(raw)["research"]
                assert "cedar" not in raw and snapshot["models"] == before
                if scenario_name == "position":
                    db.execute("UPDATE runs SET checkpoint_json=json_set(checkpoint_json,'$.research.hits.evidence[0].offset',1)")
                if scenario_name == "ledger":
                    db.execute("UPDATE model_calls SET step_key='agent-42' WHERE step_key='agent-3'")
                db.execute("UPDATE task_outbox SET lease_until='2000' WHERE closed_at IS NULL")
            async with worker(tmp_path,MODULE):
                expected = {"position":"failed","ledger":"interrupted"}.get(scenario_name,"completed")
                result = await done(client,path,expected)
                if expected != "completed":
                    assert count(tmp_path) == before and not await file_list(client,chat)
                    return
                assert result["result"]["citations"]
                total = 4 if scenario_name=="multiple" else 3
                assert [s["status"] for s in result["plan"]["stages"]] == ["passed"]*total
                assert (tmp_path/"routes").read_text().splitlines() == ["route"]
                steps = (tmp_path/"main_steps").read_text().splitlines()
                assert len(steps)==total and steps[-1]=="plan_presentation"
                assert sorted(f["kind"] for f in await file_list(client,chat))==["outline","plan"]
    asyncio.run(scenario())


def test_resume_after_route_commit(queue_env, tmp_path, paper_db):
    """路由已写入、尚未执行模型工具时崩溃，接管原 Run 不得重复路由。"""
    async def scenario():
        async with api(tmp_path) as (app, client):
            _, _, chat, data = await setup(client)
            data.pop("mode")
            for marker in ("outline_only","lose_decision","reject_route_setup"):
                (tmp_path/marker).touch()
            async with worker(tmp_path, MODULE) as proc:
                prev = await done(client,await send(client,chat,dict(data,question="请做一份组会汇报，生成 HTML")),"failed")
                (tmp_path/"reject_route_setup").unlink()
                body = dict(data,request_id="resume",question="继续，但这次只交大纲")
                path = await send(client,chat,body)
                assert await asyncio.to_thread(proc.wait,timeout=25)==25
            (tmp_path/"lose_decision").unlink()
            with app.state.chat.store.db.connection(write=True) as db:
                import json
                row = db.execute("SELECT checkpoint_json FROM runs WHERE run_id=?",(path.split("/")[-1],)).fetchone()
                cursor = json.loads(row[0])["graph_cursor"]
                assert cursor["epoch"] == 1
                db.execute("UPDATE task_outbox SET lease_until='2000' WHERE closed_at IS NULL")
            async with worker(tmp_path,MODULE):
                result = await done(client,path)
                assert result["continued_from_run_id"]==prev["run_id"]
                with paper_db.connect() as conn:
                    rows = conn.exec_driver_sql("""SELECT checkpoint_ns,checkpoint_id,checkpoint
                        FROM paperlens_graph.checkpoints WHERE thread_id=%s""",(result["run_id"],)).all()
                assert any(row[1] == cursor["id"] for row in rows)
                assert any(row[0] for row in rows)
                assert any(row[2]["channel_values"].get("epoch")==2 for row in rows)
                assert "only-a-test-key" not in str(rows)
                assert body["question"] not in str(rows)
                assert (tmp_path/"routes").read_text().splitlines()==["route"]
                assert sorted(f["kind"] for f in await file_list(client,chat))==["outline","plan"]
                assert await send(client,chat,body)==path
                from tests.test_trash import change, move
                batch, _ = await move(client,chat)
                def counts():
                    with paper_db.connect() as conn:
                        return [conn.exec_driver_sql(
                            f"SELECT count(*) FROM paperlens_graph.{table} WHERE thread_id=%s",
                            (result["run_id"],)).scalar_one() for table in
                            ("checkpoints","checkpoint_blobs","checkpoint_writes")]
                assert counts()[0] > 0
                removed = await change(client,batch["items"][0],purge=True)
                assert removed["items"][0]["status"] == "purged"
                assert counts() == [0,0,0]
    asyncio.run(scenario())


def test_confirmed_outline_resumes_without_model(queue_env, tmp_path):
    """确认原稿后落盘 HTML 时退出。接管只补检查，不能再次调模型或增加源稿版本。"""
    async def scenario():
        async with api(tmp_path) as (app, client):
            _, _, chat, data = await setup(client)
            (tmp_path/"outline_only").touch()
            async with worker(tmp_path, MODULE) as proc:
                first = await done(client, await send(client, chat, dict(data, mode="agent", question="帮我做一份组会汇报")))
                offer = first["result"]["next_action"]
                calls = count(tmp_path)
                assert calls > 0
                (tmp_path/"lose_html").touch()
                confirm = dict(data, mode="agent", request_id="confirm", question="可以")
                path = await send(client, chat, confirm)
                assert await asyncio.to_thread(proc.wait, timeout=20) == 23
            (tmp_path/"lose_html").unlink()
            with app.state.chat.store.db.connection(write=True) as db:
                db.execute("UPDATE task_outbox SET lease_until='2000' WHERE closed_at IS NULL")
            async with worker(tmp_path, MODULE):
                result = await done(client, path)
                assert result["result"]["kind"] == "html"
                assert result["plan"]["version"] == 1
                assert [s["id"] for s in result["plan"]["stages"]] == ["source", "render", "preview"]
                assert all(s["status"] == "passed" for s in result["plan"]["stages"])
                assert count(tmp_path) == calls
                assert (tmp_path/"checks").read_text().splitlines() == ["check"]
                assert await send(client, chat, confirm) == path
                files = await file_list(client, chat)
                assert sorted(f["kind"] for f in files) == ["html","outline","plan","report"]
                assert {f["revision"] for f in files} == {offer["revision"]}
                assert {f["deck_id"] for f in files} == {offer["deck_id"]}
    asyncio.run(scenario())


def test_research_and_switch(queue_env, tmp_path):
    async def scenario():
        async with api(tmp_path) as (app, client), worker(tmp_path, MODULE):
            _, _, chat, data = await setup(client)
            path = await send(client, chat, dict(data, mode="agent", question="制作组会 HTML"))
            result = await done(client, path)
            assert result["result"]["citations"]
            config = await client.post(ROOT, json={**CONFIG, "config_name":"第二套", "model_name":"demo-b",
                                       "api_key":"test-key-b", "base_url":"https://other.example.com/v1"})
            request = {"request_id":"swap", "context_epoch":1, "source_revision":1,
                       "target_config_id":config.json()["config_id"], "target_revision":1}
            url, current = await begin(client, chat, request)
            assert current["summary"] == "旧模型生成的交接摘要"
            assert (await begin(client, chat, request))[0] == url
            await confirm(client, url)
            with app.state.chat.store.db.connection() as db:
                calls = db.execute("SELECT step_key,state FROM model_calls").fetchall()
                assert len(calls) == count(tmp_path) == len({r[0] for r in calls})
                assert all(r[1] == "succeeded" for r in calls)
                assert any(r[0] == "switch-summary" for r in calls)
                assert not db.execute("SELECT 1 FROM task_outbox WHERE closed_at IS NULL").fetchone()
    asyncio.run(scenario())


@pytest.mark.parametrize("stage,exit_code", [("call",22), ("html",23), ("report",24), ("revoked",23),
                                            ("draft",26), ("outline",26), ("stale",26), ("missing",26),
                                            ("render",27)])
def test_resume_without_rebilling(queue_env, tmp_path, stage, exit_code):
    async def scenario():
        async with api(tmp_path) as (app, client):
            _, _, chat, data = await setup(client)
            flag = tmp_path/("lose_"+("draft" if exit_code == 26 else "html" if stage == "revoked" else stage))
            question = "制作组会 HTML"
            if stage == "outline":
                (tmp_path/"outline_only").touch()
                question = "帮我做一份组会汇报"
            flag.touch()
            async with worker(tmp_path, MODULE) as proc:
                path = await send(client, chat, dict(data, mode="agent", question=question))
                assert await asyncio.to_thread(proc.wait, timeout=18) == exit_code
            flag.unlink()
            before = count(tmp_path)
            first = await file_list(client, chat)
            if exit_code in (26,27):
                assert sorted(r["kind"] for r in first) == ["outline","plan"]
            with app.state.chat.store.db.connection(write=True) as db:
                if exit_code in (26,27):
                    draft = db.execute("SELECT status FROM run_stages WHERE stage_id='draft' ORDER BY version DESC LIMIT 1").fetchone()
                    assert draft[0] == ("passed" if stage == "render" else "running")
                if stage == "stale":
                    db.execute("UPDATE runs SET checkpoint_json=json_set(checkpoint_json,'$.delivery.version',999)")
                if stage == "missing":
                    db.execute("UPDATE artifacts SET status='trashed' WHERE kind='outline'")
                if stage == "revoked":
                    db.execute("UPDATE artifacts SET status='trashed' WHERE kind='plan'")
                db.execute("UPDATE task_outbox SET lease_until='2000' WHERE closed_at IS NULL")
            async with worker(tmp_path, MODULE):
                expected = {"call":"needs_confirmation", "revoked":"failed", "stale":"failed", "missing":"failed"}.get(stage, "completed")
                item = await done(client, path, expected)
                if stage in ("stale","missing"):
                    assert count(tmp_path) == before
                    assert not any(r["kind"] in ("html","report") for r in await file_list(client, chat))
                    return
                if stage == "revoked":
                    assert not (tmp_path/"checks").exists() and before == count(tmp_path)
                    assert not any(r["kind"]=="report" for r in await file_list(client, chat))
                    return
                assert count(tmp_path) == before > 0
                if stage == "call":
                    assert not first and before == 1
                    return
                if exit_code in (26,27):
                    with app.state.chat.store.db.connection() as db:
                        stages = db.execute("""SELECT stage_id,status,result_ref FROM run_stages
                            WHERE version=(SELECT max(version) FROM run_plans)""").fetchall()
                    refs = {s["stage_id"]:s["result_ref"] for s in stages if s["status"]=="passed"}
                    assert refs["draft"] == next(r["artifact_id"] for r in first if r["kind"]=="plan")
                    if stage != "outline":
                        assert refs["render"] and refs["preview"]
                assert item["result"]["citations"]
                rows = await file_list(client, chat)
                assert {r["artifact_id"] for r in first} <= {r["artifact_id"] for r in rows}
                if stage == "outline":
                    assert len(rows) == 2 and not (tmp_path/"checks").exists()
                    assert item["result"]["next_action"]["plan_id"] == next(r["artifact_id"] for r in first if r["kind"]=="plan")
                    return
                assert sorted(r["kind"] for r in rows) == ["html", "outline", "plan", "report"]
                assert {r["revision"] for r in rows} == {1}
                assert (tmp_path/"checks").read_text().splitlines() == ["check"]
    asyncio.run(scenario())
