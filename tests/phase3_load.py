"""3D-5 显式运行的混合负载实验。使用隔离的两套数据库、真实 Redis 和两个独立子进程。"""

import asyncio
from collections import Counter, defaultdict
from contextlib import AsyncExitStack
from datetime import datetime
import json
import os
from pathlib import Path
import time

import pytest

from app.accounts.auth import stamp, utcnow
from tests.app_fixture import initialized_app
from tests.load_worker import SETTINGS
from tests.load_metrics import export
from tests.test_chat import CONFIG, ROOT
from tests.test_papers import browser, pdf, register, submit, wait
from tests.test_qa_streams import queue_env, worker

MODULE = "tests.load_worker"
TRACES = ("repeat", "extend", "plan", "distinct")
GROUPS = ("off", "on", "upload-off", "upload-on")


async def post(client, path, data, status):
    res = await client.post(path, json=data)
    assert res.status_code == status, (path, res.status_code, res.text[:200])
    return res.json()


async def init(client, i):
    await register(client, "load"+str(i))
    item = await submit(client, pdf())
    config = await post(client, ROOT, CONFIG, 201)
    return client, item["paper_id"], dict(context_epoch=1, model_config_id=config["config_id"],
                                        model_config_revision=1, request_id="one")


async def session(account):
    c, pid, _ = account
    response = await post(c, "/sessions", {"paper_id":pid}, 201)
    return "/sessions/"+response["session_id"]


async def ask(account, path, trace="qa", expected=202):
    c, _, config = account
    data = dict(config, mode="qa" if trace=="qa" else "agent",
                question={"qa":"cedar growth", "plan":"只要大纲"}.get(trace, trace))
    res = await post(c, path+"/runs", data, expected)
    return res.get("run_id")


def dispatch(app):
    data = {}
    for store in (app.state.chat.store, app.state.rag.service.store):
        with store.db.connection() as db:
            for row in db.execute("""SELECT dispatch_id,task_id,task_kind,user_id,available_at,created_at,
                                     closed_at FROM task_outbox"""):
                data[row["dispatch_id"]] = dict(row)
    return data


async def drain(app, root, limit=55):
    deadline = time.monotonic()+limit
    while time.monotonic() < deadline:
        rows = await asyncio.to_thread(dispatch, app)
        if all(r["closed_at"] for r in rows.values()):
            return rows
        await asyncio.sleep(.08)
    log = (root/"worker.log").read_text("utf-8", errors="replace")
    raise AssertionError(log[-1100:])


def check_results(app, batch):
    """确认所有已接收的任务实际交付，统计提醒次数；拒绝请求不能被当成快速完成。"""
    run_ids = {r["task_id"] for r in batch.values() if r["task_kind"] in ("qa","agent")}
    marks = Counter()
    with app.state.chat.store.db.connection() as db:
        for task in run_ids:
            row = db.execute("SELECT status,question,result_json,error_code FROM runs WHERE run_id=?", (task,)).fetchone()
            assert row[0] == "completed", (row[1], row[0], row[3])
            assert json.loads(row[2])["citations"], row[1]
            if row[1] == "只要大纲":
                assert db.execute("SELECT count(*) FROM artifacts WHERE run_id=? AND kind IN ('plan','outline')",
                                  (task,)).fetchone()[0] == 2
            marks[task] = db.execute("SELECT count(*) FROM run_events WHERE run_id=? AND event_type='agent.repetition'",
                                     (task,)).fetchone()[0]
            assert marks[task] == int(row[1] == "repeat"), (row[1], marks[task])
        for r in batch.values():
            if r["task_kind"] == "switch_summary":
                assert db.execute("SELECT status FROM model_switches WHERE switch_id=?",
                                  (r["task_id"],)).fetchone()[0] == "ready"
            if r["task_kind"] in ("agent","qa","switch_summary"):
                calls = db.execute("SELECT state FROM model_calls WHERE dispatch_id=?", (r["dispatch_id"],)).fetchall()
                assert calls and all(c[0]=="succeeded" for c in calls)
                r["calls"] = len(calls)
    with app.state.rag.service.store.db.connection() as db:
        for r in batch.values():
            if r["task_kind"] == "ingest":
                state = db.execute("SELECT status,embedding_status FROM ingestions WHERE ingestion_id=?",
                                   (r["task_id"],)).fetchone()
                assert tuple(state) == ("ready","ready")
    return marks


def elapsed(a, b):
    return round((datetime.fromisoformat(b)-datetime.fromisoformat(a)).total_seconds()*1000, 3)


def collect(root, app, rows, unblocked, labels):
    events = defaultdict(list)
    for role in ("chat", "rag"):
        for line in (root/(role+".jsonl")).read_text("utf-8").splitlines():
            event = json.loads(line)
            events[event["id"]].append(event)
    marks = check_results(app, rows)
    tasks = []
    for ident, row in rows.items():
        kind = row["task_kind"]
        trace = events[ident]
        starts = [e["at"] for e in trace if e["event"] == "start"]
        assert len(starts)==1, (kind, len(starts))
        opened = unblocked[ident] if kind=="ingest" else row["available_at"]
        end = row["closed_at"]
        assert opened <= starts[0] <= end
        models = [e for e in trace if e["event"]=="model"]
        assert len(models) == row.get("calls",0)
        reads = [e for e in trace if e["event"]=="read"]
        hits = [r["ms"] for r in reads if r["hit"]]
        backend = sum(e["event"]=="backend" for e in trace)
        if kind == "agent":
            assert len(reads)-len(hits) == backend
        tasks.append(dict(kind=kind, owner=row["user_id"], trace=labels.get(row["task_id"],kind),
                          created=row["created_at"], ready=opened, start=starts[0], end=end,
                          wait=elapsed(opened,starts[0]), total=elapsed(row["created_at"],end),
                          calls=len(models), prompt=sum(m["prompt"] for m in models),
                          output=sum(m["completion"] for m in models), requests=len(reads), hits=hits,
                          backend=backend, alerts=marks[row["task_id"]],
                          vectors=[e for e in trace if e["event"]=="vector"]))
    return tasks


async def wave(app, root, accounts, other, unblocked, group, number):
    off = root/"cache-off"
    if group.endswith("off"):
        off.touch()
    else:
        off.unlink(missing_ok=True)
    # 每个问题使用独立会话，避免上个请求的历史和串行等待影响本次延迟。
    questions = [(account, await session(account), trace) for i,account in enumerate(accounts[:4])
                 for trace in ("qa","qa", TRACES[(i+number)%4])]
    old = accounts[4]
    path = await session(old)
    await ask(old,path)
    before = await drain(app,root)
    swap = dict(request_id="swap", context_epoch=1, source_revision=1,
                target_config_id=other, target_revision=1)
    switch = await post(old[0], path+"/model-switches", swap, 202)
    uploads = 6 if group.startswith("upload") else 0
    work = [ask(*q) for q in questions]
    for j in range(uploads):
        work.append(submit(accounts[5][0], pdf(f"cedar tree trial {number} {int(group.endswith('off'))} {j}")))
    result = await asyncio.gather(*work)
    labels = {rid:q[2] for rid,q in zip(result[:len(questions)], questions, strict=True)}
    after = await drain(app,root)
    batch = {k:v for k,v in after.items() if k not in before}
    assert switch["switch_id"] in {r["task_id"] for r in batch.values()}
    assert len(batch) == 13+2*uploads, len(batch)
    tasks = collect(root,app,batch,unblocked,labels)
    print("wave",number,group,len(tasks),"tasks",sum(len(t["hits"]) for t in tasks),"hits",flush=True)
    return tasks

async def exercise(root, cycles):
    (root/"load-test").touch()
    app = initialized_app(root/"agent.sqlite3", qa_queue=True, rag_queue=True, rag_settings=SETTINGS)
    unblocked = {}
    queue = app.state.rag.service.store.queue
    original = queue.unblock

    def unblock(db, ident, **options):
        released = original(db, ident, **options)
        if released:
            unblocked[ident] = stamp(utcnow())
        return released

    queue.unblock = unblock
    results = []
    async with AsyncExitStack() as stack:
        await stack.enter_async_context(app.router.lifespan_context(app))
        await stack.enter_async_context(worker(root,MODULE,"rag"))
        accounts = [await init(await stack.enter_async_context(browser(app)),i) for i in range(6)]
        second = await post(accounts[4][0], ROOT, dict(CONFIG,config_name="second",model_name="backup"),201)
        async with worker(root,MODULE,"chat"):
            await drain(app,root)
            for c,pid,_ in accounts:
                assert (await wait(c,"/papers/"+pid))["embedding_status"] == "ready"
            # 先跑一次相同的混合场景预热，不纳入报告。
            await wave(app, root, accounts, second["config_id"], unblocked, "on", -1)
            for n in range(cycles):
                # 每四轮中四个条件各占一次首位和末位，避免只让某一组享受预热收益。
                order = ((0,1,3,2),(1,2,0,3),(2,3,1,0),(3,0,2,1))
                ordered = [GROUPS[i] for i in order[n%4]]
                for group in ordered:
                    tasks = await wave(app, root, accounts, second["config_id"], unblocked, group, n)
                    results.append((group,n,tasks))
        return results


@pytest.mark.usefixtures("paper_db","queue_env")
def test_mixed(tmp_path):
    assert os.getenv("PAPERLENS_TEST_REDIS") == "1"
    cycles = int(os.getenv("PAPERLENS_LOAD_CYCLES","4"))
    assert 1 <= cycles <= 16
    results = asyncio.run(exercise(tmp_path,cycles))
    (tmp_path/"measurements.json").write_text(json.dumps(results),encoding="utf-8")
    report = os.getenv("PAPERLENS_LOAD_REPORT")
    if report:
        export(results, Path(report))
    print(tmp_path/"measurements.json", flush=True)
