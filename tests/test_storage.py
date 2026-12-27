"""在临时账号库和检索库验证配额、授权、清理、版本与断电恢复。"""

import asyncio
import hashlib
import json
from datetime import timedelta
from uuid import uuid4

import pytest

from app.files import lifecycle
from app.files.paths import artifact
from app.presentation import presentation_service
from tests.test_agent import live, simulated_inspection, file_list, find
from tests.test_chat import done, send
from tests.test_papers import register, running, browser, pdf, upload
from tests.test_trash import move, change

pytestmark = [pytest.mark.anyio,pytest.mark.usefixtures("paper_db")]


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def test_admin_limits_and_concurrent_upload(tmp_path):
    async with running(tmp_path) as (app,c), browser(app) as admin:
        await register(c)
        assert (await c.get("/storage")).json()["quota_bytes"] == 2**31
        url = "/admin/storage/readerA"
        assert (await c.put(url, json={"quota_bytes":5})).status_code == 403
        uid = await register(admin, "operator")
        with app.state.chat.store.db.connection(write=True) as db:
            db.execute("UPDATE users SET role='admin' WHERE user_id=?", (uid,))
        # 角色变更会吊销全部登录态，必须用新身份重新登录。
        assert (await admin.get("/storage")).status_code == 401
        assert (await admin.post("/auth/login",json={"username":"operator","password":"sample-secret"})).is_success
        docs = [pdf("cedar study alpha"), pdf("cedar study bravo")]
        budget = max(map(len,docs))
        assert (await admin.put(url,json={"quota_bytes":budget})).status_code == 200
        assert (await admin.get("/storage")).json()["quota_bytes"] == 2**31
        res = await asyncio.gather(*(c.post("/papers/upload",files={"file":("x.pdf",d,"application/pdf")}) for d in docs))
        assert sorted(r.status_code for r in res) == [202,507]
        assert (await c.get("/storage")).json()["used_bytes"] <= budget
        assert (await admin.put(url,json={"quota_bytes":1})).is_success
        assert (await c.get("/storage")).json()["free_bytes"] == 0
        assert (await admin.put(url,json={"quota_bytes":None})).json()["quota_bytes"] == 2**31


async def test_cache_pin_expiry_and_trash(live,monkeypatch):
    app,c,uid,pid,chat,data,_ = live
    def check(raw):
        report,_ = simulated_inspection(raw)
        report["pages"] = [{"screenshot":"p1.png"}]
        return report,[("p1.png",b"demo")]
    monkeypatch.setattr(presentation_service,"_inspect",check)
    await done(c,await send(c,chat,data))
    space = (await c.get("/storage")).json()
    assert space["categories"]["cache"]==4
    ident = space["cache_ids"][0]
    path = "/artifacts/"+ident
    # 另一账号不能把截图另存为成果，也不能借用本人的清单清缓存。
    async with browser(app) as other:
        await register(other, "readerB")
        assert (await other.post(path + "/pin")).status_code == 404
        assert (await other.post("/storage/clear-cache", json={"ids": [ident]})).status_code == 409
        assert (await other.get("/artifacts")).json()["artifacts"] == []
    assert (await c.get("/storage")).json()["cache_ids"] == [ident]
    assert (await c.get(path)).content == b"demo"
    res = await c.post(path+"/pin")
    assert res.status_code == 201,res.text
    saved = "/artifacts/"+res.json()["artifact_id"]
    assert (await c.get(saved)).content == b"demo"
    assert (await c.post("/storage/clear-cache",json={"ids":[]})).status_code==409
    store = app.state.chat.store
    now = store.clock()
    monkeypatch.setattr(store,"clock",lambda: now+timedelta(hours=168))
    assert (await c.get(path)).status_code == 404
    lifecycle.sweep(app.state.trash)
    lifecycle.sweep(app.state.trash)
    assert (await c.get(saved)).content == b"demo"
    before=(await c.get("/storage")).json()
    assert before["categories"]["cache"]==0 and before["used_bytes"]==space["used_bytes"]
    moved,_ = await move(c,saved)
    after=(await c.get("/storage")).json()
    assert after["categories"]["trash"]==4 and after["used_bytes"]==before["used_bytes"]
    await change(c,*moved["items"],purge=True)
    assert (await c.get("/storage")).json()["used_bytes"]==before["used_bytes"]-4


async def test_scoped_import_revision_and_revoke(live,monkeypatch):
    app,c,uid,pid,chat,data,_=live
    monkeypatch.setattr(presentation_service,"_inspect",simulated_inspection)
    await done(c,await send(c,chat,data))
    plan = find(await file_list(c,chat),"plan")
    ident=plan["artifact_id"]
    assert app.state.artifacts._path(uid,ident).parent.name=="plans"
    def grant(rev=1):
        return dict(artifact_id=ident,revision=rev,context_epoch=1,scope_revision=1,allow=True)
    _,other=await upload(c,pdf("independent"))
    async def create(pid):
        return "/sessions/"+(await c.post("/sessions",json={"paper_id":pid})).json()["session_id"]
    bad = await create(other["paper_id"])
    assert (await c.put(bad+"/imports",json=grant())).status_code==409
    second=await create(pid)
    route=second+"/imports"
    assert (await c.put(route,json=grant(2))).status_code==404
    assert (await c.put(route,json=grant())).status_code==200
    async with browser(app) as other:
        await register(other,"readerB")
        assert (await other.get(route)).status_code==404
    assert [r["artifact_id"] for r in (await c.get(route)).json()["items"] if r["authorized"]]==[ident]
    unclear = await done(c,await send(c,second,{**data,"question":"修改第2页","request_id":"unspecified"}))
    assert unclear["result"]["kind"] == "clarification" and not await file_list(c,second)
    await done(c,await send(c,second,{**data,"question":"修改第2页，并生成 HTML","request_id":"imported"}))
    new = find(await file_list(c,second),"plan")
    assert new["deck_id"]!=plan["deck_id"] and new["revision"]==1
    assert (await c.get("/artifacts/"+new["artifact_id"])).json()["parent_artifact_id"]==ident
    assert (await c.put(route,json=dict(grant(),allow=False))).is_success
    assert not any(r["authorized"] for r in (await c.get(route)).json()["items"])
    assert (await c.get("/artifacts/"+ident)).status_code==200


async def test_rollback_unpublished_files_and_limits(tmp_path):
    async with running(tmp_path) as (app,c):
        owner=await register(c)
        files=app.state.artifacts
        key=str(uuid4())
        digest=hashlib.sha256(b"test").hexdigest()
        path=artifact(files.storage,owner,key,"text")
        files.space.publish(path,b"test",digest)
        with files.store.db.connection(write=True) as db:
            db.execute("UPDATE users SET storage_pending=? WHERE user_id=?",
                       (json.dumps({"entries":[(key,"text",digest)]}),owner))
        files.space.recover()
        files.space.recover()
        assert not path.exists()
        with files.store.db.connection(write=True) as db:
            db.execute("UPDATE users SET quota_bytes=4 WHERE user_id=?",(owner,))
        files.space.check(owner,4)
        from fastapi import HTTPException
        with pytest.raises(HTTPException) as error:
            files.space.check(owner,5)
        assert error.value.status_code==507


async def test_existing_layout_and_quota_reuse(live,monkeypatch):
    app,c,uid,pid,chat,data,_=live
    files=app.state.artifacts
    monkeypatch.setattr(presentation_service,"_inspect",simulated_inspection)
    await done(c,await send(c,chat,data))
    html=find(await file_list(c,chat),"html")
    ident=html["artifact_id"]
    path=files._path(uid,ident)
    original=path.read_bytes()
    legacy=files.storage/"users"/uid/"artifacts"/ident
    legacy.write_bytes(original)
    with files.store.db.connection(write=True) as db:
        db.execute("UPDATE artifacts SET layout=1 WHERE artifact_id=?",(ident,))
        db.execute("UPDATE users SET quota_bytes=1 WHERE user_id=?",(uid,))
    assert files._path(uid,ident)==legacy
    assert (await c.get("/artifacts/"+ident)).content==original
    source=files.storage/"users"/uid/"papers"/pid/"source.pdf"
    result=await c.post("/papers/upload",files={"file":("copy.pdf",source.read_bytes(),"application/pdf")})
    assert result.status_code==202 and result.json()["duplicate"]


async def test_cache_confirm_and_stale_upload(live,monkeypatch):
    import os
    app,c,uid,pid,chat,data,_=live
    def check(raw):
        report,_=simulated_inspection(raw)
        report["pages"]=[{"screenshot":"p1.png"}]
        return report,[("p1.png",b"preview")]
    monkeypatch.setattr(presentation_service,"_inspect",check)
    await done(c,await send(c,chat,data))
    files=app.state.artifacts
    current=(await c.get("/storage")).json()
    payload={"ids":current["cache_ids"]}
    result=await c.post("/storage/clear-cache",json=payload)
    assert result.json()==dict(removed=1,released_bytes=7,failed=0)
    assert (await c.post("/storage/clear-cache",json=payload)).status_code==409
    temp=files.storage/"users"/uid/"temp"/"uploads"
    stale=temp/"pl-1234abcd.part"
    unknown=temp/"draft.json"
    for path in (stale,unknown):
        path.write_bytes(b"temp")
        os.utime(path,(1,1))
    lifecycle.sweep(app.state.trash)
    assert not stale.exists() and unknown.exists()


async def test_revision_counter_and_replay(live,monkeypatch):
    app,c,uid,pid,chat,data,_=live
    files = app.state.artifacts
    monkeypatch.setattr(presentation_service,"_inspect",simulated_inspection)
    rid = await send(c,chat,data)
    await done(c,rid)
    rows = await file_list(c,chat)
    plan,outline = find(rows,"plan"),find(rows,"outline")
    sid = chat.split("/")[-1]
    with files.store.db.connection() as db:
        assert db.execute("SELECT source_artifact_id FROM artifacts WHERE artifact_id=?",
                          (outline["artifact_id"],)).fetchone()[0] == plan["artifact_id"]
    for item in rows:
        moved,_=await move(c,"/artifacts/"+item["artifact_id"])
        await change(c,*moved["items"],purge=True)
    assert files.next_revision({"user_id":uid,"session_id":sid},plan["deck_id"])==2

    # 模拟发布前掉电，文件已在磁盘，任务和预留记录仍在。
    key = str(uuid4())
    payload = b"interrupted output"
    digest = hashlib.sha256(payload).hexdigest()
    files.space.publish(artifact(files.storage,uid,key,"text"),payload,digest)
    info = dict(rid=rid.split("/")[-1],deck=None,revision=1,created=files.store.now(),
                saved=[[key,"text","test.txt","text/plain",len(payload),digest,None,"[]"]])
    with files.store.db.connection(write=True) as db:
        db.execute("UPDATE runs SET status='running' WHERE run_id=?",(info["rid"],))
        db.execute("UPDATE users SET storage_pending=? WHERE user_id=?",
                   (json.dumps({"entries":[[key,"text",digest]],"publish":info}),uid))
    files.space.recover(files.replay)
    files.space.recover(files.replay)
    assert (await c.get("/artifacts/"+key)).content==payload
    assert len(await file_list(c,chat))==1


async def test_first_admin_and_restore_guard(tmp_path):
    from app.accounts.admin import initialize
    from tests.app_fixture import initialized_app
    db=tmp_path/"agent.sqlite3"
    async with running(tmp_path) as (_,client):
        await register(client)
        with pytest.raises(RuntimeError,match="正在使用"):
            initialize(db,"readerA")
    initialize(db,"readerA")
    with pytest.raises(RuntimeError,match="已有管理员"):
        initialize(db,"readerA")
    (tmp_path/"restore.pending").touch()
    app=initialized_app(db)
    with pytest.raises(RuntimeError,match="恢复未完成"):
        async with app.router.lifespan_context(app):
            pytest.fail("未完成的副本不能启动")


async def test_same_chart_in_single_and_mixed_plans(live,monkeypatch):
    app,c,uid,pid,chat,data,_=live
    monkeypatch.setattr(presentation_service,"_inspect",simulated_inspection)
    await done(c,await send(c,chat,data))
    rows=await file_list(c,chat)
    chart=find(rows,"report")["artifact_id"]
    with app.state.chat.store.db.connection(write=True) as db:
        db.execute("UPDATE artifacts SET kind='chart' WHERE artifact_id=?",(chart,))
        db.execute("UPDATE artifacts SET dependencies_json=? WHERE kind='plan'",
                   (json.dumps([{"artifact_id":chart,"page":3}]),))
        db.execute("UPDATE artifacts SET kind='plan',paper_id=NULL,deck_id='multi',dependencies_json=? WHERE kind='outline'",
                   (json.dumps([{"artifact_id":chart,"page":5}]),))
    result = (await c.get("/artifacts/"+chart+"/deletion-preview")).json()
    assert len(result["target"]["dependents"])==2
    assert all(f"第{n}页" in str(result) for n in (3,5))
