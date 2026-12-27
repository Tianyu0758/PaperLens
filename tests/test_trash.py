"""回收站回归测试。全部数据、文件、向量和时钟都在临时环境内，绝不操作工作台真实记录。"""

import asyncio
from datetime import datetime, timedelta
from threading import Event
from uuid import uuid4

import pytest

from app.llm import provider
from app.accounts.auth import utcnow
from app.rag.settings import RagSettings
from app.rag.store import Scope
from tests.agent_fixtures import DemoModel
from tests.test_agent import simulated_inspection
from tests.test_chat import done, send, setup
from tests.test_papers import browser, pdf, register, running, upload, wait

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("paper_db")]


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def env(tmp_path, monkeypatch):
    from app.presentation import presentation_service
    monkeypatch.setattr(presentation_service, "_inspect", simulated_inspection)
    monkeypatch.setattr(provider, "post_message", DemoModel())
    async with running(tmp_path) as (app, c):
        uid, pid, chat, data = await setup(c)
        path = await send(c, chat, {**data, "mode":"agent", "question":"生成组会 HTML"})
        await done(c, path)
        files = {r["kind"]:r["artifact_id"] for r in (await c.get("/artifacts")).json()["artifacts"]}
        yield app, c, "/papers/"+pid, chat, files, path, data


def key():
    return str(uuid4())


async def preview(c, path):
    result = await c.get(path+"/deletion-preview")
    assert result.status_code == 200, result.text
    return result.json()


async def move(c, path, sessions=(), files=(), request_id=None):
    body = {"request_id": request_id or key(), "preview_version":(await preview(c,path))["preview_version"],
            "session_ids":list(sessions), "artifact_ids":list(files)}
    result = await c.post(path+"/deletions",json=body)
    assert result.status_code == 200, result.text
    return result.json(), body


async def change(c, *items, purge=False, expected=200, request_id=None):
    body = {"request_id":request_id or key(), "trash_ids":[item["trash_id"] for item in items]}
    if purge:
        body["confirm"] = True
    result = await c.post("/trash/"+("purge" if purge else "restore"), json=body)
    assert result.status_code == expected, result.text
    return result.json()


async def test_partial_restore_and_same_request(env):
    app, c, paper, chat, files, run, data = env
    name = "/artifacts/"+files["html"]
    first = (await c.get(name)).content
    batch, body = await move(c, paper, [chat.split("/")[-1]], [files["html"]])
    assert len(batch["items"]) == 3 and len(batch["kept"]) == 3
    assert (await c.post(paper+"/deletions",json=body)).json() == batch
    assert (await c.post(paper+"/deletions",json={**body,"artifact_ids":[]})).status_code == 409
    assert (await c.get("/sessions")).json()["sessions"] == []
    for url in (paper+"/status",paper+"/inspect",chat,chat+"/messages",chat+"/artifacts",
                run,run+"/events",chat+"/model-switches",name,name+"/preview"):
        assert (await c.get(url)).status_code == 404, url
    assert (await c.get("/papers")).json() == []
    assert (await c.post(paper+"/search",json={"query":"cedar"})).status_code == 404
    assert (await c.post(paper+"/reindex")).status_code == 404
    assert (await c.get("/artifacts/"+files["plan"])).status_code == 200
    duplicate = await c.post("/papers/upload",files={"file":("test.pdf",pdf(),"application/pdf")})
    assert duplicate.status_code == 409 and duplicate.json()["detail"]["code"] == "paper_trashed"
    entries = {i["resource_type"]:i for i in batch["items"]}
    req = key()
    result = await change(c, entries["artifact"], request_id=req)
    assert await change(c, entries["artifact"], request_id=req) == result
    assert (await c.get(name+"/preview")).content == first
    await change(c, entries["session"])
    assert (await c.get(chat)).json()["source_deleted_at"]
    assert (await c.get(run)).status_code == 200
    assert (await c.post(chat+"/runs",json={**data,"request_id":"later"})).status_code == 409
    rest = (await c.get("/trash")).json()["items"]
    assert len(rest)==1 and rest[0]["purge_after"]==entries["paper"]["purge_after"]
    await change(c, entries["paper"])
    assert not (await c.get(chat)).json()["source_deleted_at"]
    assert (await c.post(paper+"/search",json={"query":"cedar"})).json()["results"]
    assert (await c.get("/trash")).json()["items"]==[]
    assert (await c.get("/deletions/"+batch["deletion_id"])).json()["items"][0]["status"]=="restored"


async def test_purge_session_keeps_detached_artifacts(env):
    app, c, paper, chat, files, run, data = env
    view = await preview(c, chat)
    assert len(view["related"]) == 4
    batch, _ = await move(c, chat, files=[files["plan"]])
    session, plan = batch["items"]
    assert session["resource_type"]=="session"
    outcome = await change(c, session, purge=True)
    assert outcome["items"][0]["status"]=="purged"
    assert (await c.get(run)).status_code == 404
    assert (await c.get("/artifacts/"+files["html"]+"/preview")).status_code == 200
    view = await preview(c, paper)
    assert len(view["related"])==3 and len(view["already_trashed"])==1
    await change(c, plan)
    assert all(r["session_id"] is None and r["run_id"] is None
               for r in (await c.get("/artifacts")).json()["artifacts"])
    assert len((await preview(c,paper))["related"]) == 4
    with app.state.chat.store.db.connection() as db:
        for table in ("messages","runs","run_events","model_switches","sessions"):
            assert not db.execute(f"SELECT * FROM {table}").fetchall()
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


async def test_stale_preview_and_other_owner(env):
    app, c, paper, chat, files, run, data = env
    view = await preview(c, paper)
    wrong = {"request_id":key(), "preview_version":view["preview_version"],"artifact_ids":[], "session_ids":[]}
    async with browser(app) as b:
        await register(b,"readerB")
        second, _ = await upload(b,pdf())
        assert (await b.get(paper+"/deletion-preview")).status_code == 404
        assert (await b.post(paper+"/deletions",json=wrong)).status_code == 404
        assert (await c.post(paper+"/deletions",json={**wrong,"artifact_ids":[key()]})).status_code == 404
        await c.patch(chat,json={"title":"已经改名"})
        assert (await c.post(paper+"/deletions",json=wrong)).status_code == 409
        own, _ = await move(c,paper)
        other, _ = await move(b,second)
        assert (await b.get("/deletions/"+own["deletion_id"])).status_code == 404
        for purge in (False,True):
            await change(c, own["items"][0], other["items"][0], purge=purge, expected=404)
        assert len((await c.get("/trash")).json()["items"])==1
        assert len((await b.get("/trash")).json()["items"])==1


async def test_independent_deadlines_and_restart(env, monkeypatch):
    app, c, paper, chat, files, run, data = env
    start = utcnow()
    clock = [start]
    monkeypatch.setattr(app.state.chat.store,"clock",lambda: clock[0])
    batch, _ = await move(c,paper,files=[files["plan"]])
    original, plan = batch["items"]
    assert datetime.fromisoformat(original["purge_after"]) == start+timedelta(hours=168)
    clock[0] += timedelta(hours=4)
    session = (await move(c,chat))[0]["items"][0]
    clock[0] = start + timedelta(hours=168, seconds=-1)
    await change(c,plan)
    clock[0] += timedelta(seconds=1)
    await change(c,original,expected=409)
    assert not next(r for r in (await c.get("/trash")).json()["items"] if r["resource_type"]=="paper")["can_restore"]
    app.state.trash.cleanup.recover()
    assert (await c.get("/trash")).json()["items"][0]["trash_id"]==session["trash_id"]
    await change(c,session)
    current = (await c.get(chat)).json()
    assert current["paper_id"] is None and current["source_deleted_at"]
    assert (await c.get("/artifacts/"+files["plan"])).status_code == 200
    new, _ = await upload(c,pdf())
    assert new != paper and (await c.get(chat)).json()["paper_id"] is None


async def test_single_immutable_file_and_cleanup_retry(env, monkeypatch):
    app,c,paper,chat,files,run,data = env
    url = "/artifacts/"+files["html"]
    headers = {"Idempotency-Key":key()}
    response = await c.delete(url,headers=headers)
    assert response.status_code == 200
    assert (await c.delete(url,headers=headers)).json() == response.json()
    item = response.json()["items"][0]
    assert files["html"] not in (await c.get(run+"/events")).text
    assert (await c.post("/trash/purge",json={"trash_ids":[item["trash_id"]],"request_id":key()})).status_code == 422
    assert (await c.post("/trash/purge",json={"trash_ids":[],"request_id":key(),"confirm":True})).status_code == 422
    cleanup = app.state.trash.cleanup
    with monkeypatch.context() as patch:
        def denied(row):
            raise PermissionError("模拟文件占用")
        patch.setattr(cleanup,"remove_data",denied)
        result = await change(c,item,purge=True)
        assert result["items"][0]["status"] == "purging" and result["items"][0]["error"]
        await change(c,item,expected=409)
    cleanup.sweep()
    assert (await c.get("/trash")).json()["items"] == []
    assert (await c.get(url)).status_code == 404
    assert (await c.get("/artifacts/"+files["outline"])).status_code == 200


async def test_missing_file_blocks_entire_restore(env):
    app,c,paper,chat,files,run,data=env
    batch, _ = await move(c,paper,files=[files["html"]])
    owner=(await c.get("/auth/me")).json()["user_id"]
    app.state.artifacts._path(owner,files["html"]).write_bytes(b"modified")
    await change(c,*batch["items"],expected=409)
    assert (await c.get(paper+"/status")).status_code == 404
    assert len((await c.get("/trash")).json()["items"]) == 2


async def test_busy_run_blocks_move(env,monkeypatch):
    app,c,paper,chat,files,run,data=env
    entered,gate=Event(),Event()
    def blocked(*args):
        entered.set()
        gate.wait(6)
        return {"content":"完成"}
    monkeypatch.setattr(provider,"post_message",blocked)
    path = await send(c,chat,{**data,"request_id":"busy"})
    try:
        assert await asyncio.to_thread(entered.wait,3)
        for url in (paper,chat,"/artifacts/"+files["html"]):
            view=await preview(c,url)
            assert view["blockers"]
            resp=await c.post(url+"/deletions",json={"preview_version":view["preview_version"],"request_id":key(),
                                                       "session_ids":[],"artifact_ids":[]})
            assert resp.status_code==409
    finally:
        gate.set()
    await done(c,path)


async def test_postgres_physical_cleanup_separate_owners(tmp_path,monkeypatch):
    settings=RagSettings(embedding_url="http://127.0.0.1:8003")
    async with running(tmp_path,settings) as (app,a),browser(app) as b:
        rag=app.state.rag.service
        monkeypatch.setattr(rag.processor,"embed",lambda texts:[[1.,0.] for _ in texts])
        uid=await register(a)
        uid2=await register(b,"second_reader")
        path,first=await upload(a,pdf())
        other,second=await upload(b,pdf())
        await a.post(path+"/reindex")
        latest=await wait(a,path)
        batch,_=await move(a,path)
        await change(a,*batch["items"])
        batch,_=await move(a,path)
        result=await change(a,*batch["items"],purge=True)
        assert result["items"][0]["status"] == "purged"
        for record in (first,latest):
            scope=Scope(uid,record["paper_id"],record["active_ingestion_id"])
            with rag.engine.connect() as conn:
                for table in ("chunk_contents", "bm25_postings"):
                    assert conn.exec_driver_sql(f"SELECT count(*) FROM paperlens_retrieval.{table} WHERE ingestion_id=%s",
                                                (scope.ingestion_id,)).scalar_one() == 0
            assert not rag.store.folder(scope).parent.exists()
        kept=Scope(uid2,second["paper_id"],second["active_ingestion_id"])
        directory = rag.store.chunks(kept)
        assert len(directory) == second["chunk_count"]
        assert rag.retrieval().batch_data(uid2, kept, directory, verify_index=True)[1:] == (settings.embedding_model, 2)
        assert rag.store.folder(kept).exists() and (await b.get(other+"/status")).is_success
        with rag.store.db.connection() as db:
            assert not db.execute("PRAGMA foreign_key_check").fetchall()
            assert db.execute("SELECT count(*) FROM papers").fetchone()[0]==1


async def test_restore_claimed_before_deadline_wins_against_sweep(env,monkeypatch):
    app,c,paper,chat,files,run,data=env
    clock=[utcnow()]
    monkeypatch.setattr(app.state.chat.store,"clock",lambda:clock[0])
    entry=(await move(c,paper))[0]["items"][0]
    cleanup=app.state.trash.cleanup
    verify=cleanup.verify
    held, release, scanning = Event(), Event(), Event()

    def slower(item):
        held.set()
        release.wait(8)
        verify(item)

    def sweep():
        scanning.set()
        cleanup.sweep()

    monkeypatch.setattr(cleanup,"verify",slower)
    clock[0] += timedelta(hours=168,seconds=-1)
    restoring=asyncio.create_task(change(c,entry))
    try:
        assert await asyncio.to_thread(held.wait,3)
        clock[0] += timedelta(seconds=1)
        cleaning=asyncio.create_task(asyncio.to_thread(sweep))
        assert await asyncio.to_thread(scanning.wait,3)
    finally:
        release.set()
    await asyncio.gather(restoring,cleaning)
    assert (await c.get(paper+"/status")).json()["status"]=="ready"
    assert (await c.get("/trash")).json()["items"]==[]


async def test_pending_switch_blocks_delete_and_approval_filters_trashed_files(env, monkeypatch):
    from tests.test_chat import CONFIG, ROOT
    from tests.test_switches import begin, confirm
    app,c,paper,chat,files,run,data=env
    config=(await c.post(ROOT,json={**CONFIG,"config_name":"另一套","model_name":"demo2"})).json()
    req={"request_id":key(),"context_epoch":1,"source_revision":1,
         "target_config_id":config["config_id"],"target_revision":1}
    monkeypatch.setattr(provider,"post_message",lambda *args:{"content":"切换摘要"})
    url,_=await begin(c,chat,req)
    old="/artifacts/"+files["plan"]
    for scope in (paper,chat,old):
        assert (await preview(c,scope))["blockers"]
    await confirm(c,url,{"artifact_id":files["plan"],"revision":1})
    await move(c,old)
    recorded=[]
    from tests.agent_fixtures import tool
    def ask(url,key,payload):
        recorded.append(payload["messages"][-1]["content"])
        if len(recorded)==1:
            return tool("list_artifacts")
        if len(recorded)==2:
            return tool("read_artifact",artifact_id=files["plan"])
        return {"content":"旧文件不可用。"}
    monkeypatch.setattr(provider,"post_message",ask)
    await done(c,await send(c,chat,{**data,"request_id":key(),"context_epoch":2,
                  "mode":"agent","model_config_id":config["config_id"]}))
    import json
    assert json.loads(recorded[1])["files"]==[]
    assert not json.loads(recorded[2])["ok"]


async def test_purge_only_one_version_and_keep_next_revision_unique(env,monkeypatch):
    app,c,paper,chat,files,run,data=env
    await done(c,await send(c,chat,{**data,"request_id":key(),"mode":"agent","question":"修改第2页并生成 HTML"}))
    entries=(await c.get("/artifacts")).json()["artifacts"]
    source=next(r for r in entries if r["kind"]=="plan" and r["revision"]==2)
    html=next(r for r in entries if r["kind"]=="html" and r["revision"]==2)
    batch,_=await move(c,"/artifacts/"+source["artifact_id"])
    await change(c,*batch["items"],purge=True)
    assert (await c.get("/artifacts/"+html["artifact_id"]+"/preview")).status_code==200
    assert (await c.get("/artifacts/"+files["plan"])).status_code==200
    await done(c,await send(c,chat,{**data,"request_id":key(),"mode":"agent","question":"修改第2页并生成 HTML"}))
    entries=(await c.get("/artifacts")).json()["artifacts"]
    assert {r["revision"] for r in entries if r["kind"]=="plan"}=={1,3}


@pytest.mark.parametrize("purge", [True, False])
async def test_late_embedding_cannot_reactivate_trashed_paper(tmp_path, monkeypatch, purge):
    from tests.test_papers import submit
    settings = RagSettings(embedding_url="http://127.0.0.1:8003")
    async with running(tmp_path, settings) as (app, client):
        rag = app.state.rag.service
        uid = await register(client)
        entered, release, returned = Event(), Event(), Event()

        def pause(texts):
            entered.set()
            release.wait(12)
            returned.set()
            return [[1., 0.] for _ in texts]

        monkeypatch.setattr(rag.processor, "embed", pause)
        paper = await submit(client, pdf())
        pid = paper["paper_id"]
        path = "/papers/" + pid
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            batch, _ = await move(client, path)
            if purge:
                result = await change(client, *batch["items"], purge=True)
                assert result["items"][0]["status"] == "purged"
        finally:
            release.set()
        assert await asyncio.to_thread(returned.wait, 5)
        assert (await client.get(path + "/status")).status_code == 404
        if purge:
            with rag.engine.connect() as conn:
                assert conn.exec_driver_sql("SELECT count(*) FROM paperlens_retrieval.chunk_contents "
                                            "WHERE paper_id=%s AND user_id=%s", (pid, uid)).scalar_one() == 0
        else:
            await change(client, *batch["items"])
            rag.flow.wake.set()
            assert (await wait(client, path))["embedding_status"] == "ready"
