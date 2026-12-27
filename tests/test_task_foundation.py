"""仅使用临时 SQLite、可控时钟和模拟投递，验证 3D-1 的故障边界。"""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import subprocess
import sys

from fastapi import HTTPException
import pytest

from app.chat.chat_schema import Question
from app.chat.chat_store import ChatStore
from app.db.database import Database
from app.db.migrate import main
from app.files.artifacts import Artifacts
from app.files.backup import create
from app.files.offline import Busy, exclusive, role_lock
from app.files.resource_locks import ResourceLocks
from app.tasks.calls import begin_call
from app.tasks.lease import LostLease, current


class Clock:
    def __init__(self):
        self.value = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += timedelta(seconds=seconds)


OWNER = "fedcba98-7654-4321-bcde-010203040506"


def seed(db):
    db.execute("""INSERT INTO users(user_id,username,display_name,password_hash,created_at,updated_at)
                  VALUES(?,'reader','reader','test','t','t')""", (OWNER,))
    seed_chat(db, OWNER)


def seed_chat(db, owner):
    db.execute("""INSERT INTO sessions(session_id,user_id,paper_id,title,created_at,updated_at)
                  VALUES('s',?,'p','chat','t','t')""", (owner,))
    db.execute("""INSERT INTO user_model_configs(config_id,user_id,config_name,base_url,model_name,
                  api_key_ciphertext,key_version,is_default,created_at,updated_at)
                  VALUES('c',?,'config','https://example.com/v1','model',X'00',1,1,'t','t')""", (owner,))


@pytest.fixture
def store(tmp_path):
    root = tmp_path / "data"
    assert main(["upgrade", "--data-dir", str(root)]) == 0
    database = Database(root / "agent.sqlite3")
    with database.connection(write=True) as db:
        seed(db)
    yield ChatStore(database, Clock(), managed_modes={"qa", "agent"})
    database.close()


def submit(store, request="one", *, mode="qa", waiting=False, retry=None, confirm=False, owner=OWNER):
    data = Question(question="论文的方法是什么？", request_id=request, model_config_id="c",
                    model_config_revision=1, context_epoch=1, mode=mode, confirm_charge=confirm)
    return store.accept(owner, "s", data, retry, data.question, mode, "p", "batch", waiting=waiting)


def dispatch(store, rid):
    with store.db.connection() as db:
        return current(db, rid)["dispatch_id"]


def take(store, rid, mode="qa"):
    ident = dispatch(store, rid)
    assert store.queue.reserve(ident)
    lease = store.queue.claim(ident, mode, rid)
    assert lease
    return lease


def test_atomic_accept_republish_and_complete(store, monkeypatch):
    q = store.queue
    with monkeypatch.context() as patch:
        def broken(*args):
            raise RuntimeError("模拟登记调度失败")
        patch.setattr(q, "enqueue", broken)
        with pytest.raises(RuntimeError):
            submit(store)
    with store.db.connection() as db:
        for table in ("runs", "messages", "run_events", "task_outbox"):
            assert not db.execute("SELECT 1 FROM "+table).fetchone()
    rid, new = submit(store)
    assert new and submit(store) == (rid, False)
    ident = dispatch(store, rid)
    assert store.start(OWNER, rid) is None
    store.interrupt_active()
    assert q.reserve(ident) and not q.reserve(ident)
    assert q.published(ident, "1-0")
    store.clock.advance(30)
    assert not q.claim(ident, "qa", rid)
    assert q.reserve(ident)
    assert not q.claim(ident, "agent", rid) and not q.claim(ident, "qa", "wrong")
    lease = q.claim(ident, "qa", rid)
    assert lease and not q.claim(ident, "qa", rid)
    assert q.published(ident, "2-0")
    assert q.renew(lease)
    call = begin_call(q, lease, "answer")
    with pytest.raises(ValueError):
        begin_call(q, lease, "answer")
    with pytest.raises(ValueError):
        store.finish(rid, answer="  ", lease=lease, call_id=call)
    assert store.finish(rid, answer="结果", lease=lease, call_id=call)
    assert not q.published(ident, "3-0") and not q.renew(lease)
    assert not store.finish(rid, answer="重复", lease=lease, call_id=call)
    assert not q.claim(ident, "qa", rid)
    with pytest.raises(HTTPException):
        store.cancel(OWNER, rid)
    events, done = store.events(OWNER, rid, 0)
    assert done and [e["event"] for e in events] == ["run.queued", "run.started", "run.completed"]
    assert "checkpoint_json" not in store.detail(OWNER, rid)
    with store.db.connection() as db:
        assert db.execute("SELECT count(*) FROM messages").fetchone()[0] == 2
        assert tuple(db.execute("SELECT state,result_ref FROM model_calls").fetchone()) == (
            "succeeded", "answer:"+rid)


def test_takeover_fences_writer_and_reuses_deadline(store):
    rid, _ = submit(store)
    old = take(store, rid)
    for wrong in [None, replace(old, token="other"), replace(old, epoch=2), replace(old, owner="other")]:
        with pytest.raises(LostLease):
            store.step(rid, "过期进度", lease=wrong)
    with store.db.connection() as db:
        deadline = current(db, rid)["execution_deadline"]
    store.clock.advance(60)
    assert not store.queue.renew(old)
    with pytest.raises(LostLease):
        store.finish(rid, lease=old, answer="迟到")
    next_id = store.queue.recover(old.dispatch_id, retry_safe=True)
    assert next_id and next_id != old.dispatch_id
    assert not store.queue.recover(old.dispatch_id, retry_safe=True)
    lease = take(store, rid)
    assert lease.epoch == old.epoch+1 and lease.token != old.token
    with store.db.connection() as db:
        assert current(db, rid)["execution_deadline"] == deadline
    with pytest.raises(LostLease):
        store.step(rid, "旧执行者", lease=old)
    store.step(rid, "新执行者", lease=lease)
    assert store.finish(rid, answer="成功", lease=lease)


@pytest.mark.parametrize("cancel", [True, False])
def test_unsettled_call_never_replayed(store, cancel):
    rid, _ = submit(store)
    lease = take(store, rid)
    begin_call(store.queue, lease, "answer")
    if cancel:
        store.cancel(OWNER, rid)
        assert store.finish(rid, lease=lease, answer="迟到")
    else:
        store.clock.advance(60)
        assert not store.queue.recover(lease.dispatch_id, retry_safe=True)
    assert store.detail(OWNER, rid)["status"] == "needs_confirmation"
    assert store.events(OWNER, rid, 0)[1]
    assert store.messages(OWNER, "s", None, 10)["messages"][0]["status"] == "needs_confirmation"
    with store.db.connection() as db:
        assert not current(db, rid)
        assert db.execute("SELECT state FROM model_calls").fetchone()[0] == "unknown"
        assert db.execute("SELECT count(*) FROM task_outbox").fetchone()[0] == 1
    with pytest.raises(HTTPException):
        store.resolve("other", rid)
    with pytest.raises(HTTPException):
        submit(store, "next")
    with pytest.raises(HTTPException):
        submit(store, "retry", retry=rid)
    if cancel:
        store.resolve(OWNER, rid)
        store.resolve(OWNER, rid)
        assert submit(store, "next")[1]
    else:
        new_id, new = submit(store, "retry", retry=rid, confirm=True)
        assert new and new_id != rid
        assert submit(store, "retry", retry=rid, confirm=True) == (new_id, False)
    assert store.detail(OWNER, rid)["status"] == "interrupted"


def test_cancel_and_waiters(store):
    rid, _ = submit(store)
    lease = take(store, rid)
    after, _ = submit(store, "second", waiting=True)
    tail, _ = submit(store, "third", waiting=True)
    assert not store.queue.reserve(dispatch(store, after))
    store.cancel_waiter(OWNER, tail)
    store.cancel(OWNER, rid)
    assert not store.queue.renew(lease)
    with pytest.raises(LostLease):
        begin_call(store.queue, lease, "answer")
    assert store.finish(rid, lease=lease, answer="已取消")
    assert store.detail(OWNER, rid)["status"] == "cancelled"
    store.cancel(OWNER, after)
    with store.db.connection() as db:
        assert not db.execute("SELECT 1 FROM task_outbox WHERE closed_at IS NULL").fetchone()
        assert not db.execute("SELECT 1 FROM messages WHERE role='ai'").fetchone()


def test_journal_and_expired_artifact_writer(store, tmp_path, monkeypatch):
    rid, _ = submit(store, mode="agent")
    lease = take(store, rid, "agent")
    (tmp_path / "storage").mkdir()
    files = Artifacts(store, tmp_path / "storage")
    job = {"run_id":rid, "user_id":OWNER, "lease":lease}
    with files.space.reserve(OWNER, 1) as operation:
        with pytest.raises(HTTPException), store.db.connection(write=True) as db:
            files.space.finish(db, OWNER, "old")
        files.space.reconcile(OWNER, "old")
        with store.db.connection() as db:
            assert db.execute("SELECT storage_pending FROM users").fetchone()[0] == operation
    original = files.space.publish
    def publish(*args):
        original(*args)
        store.clock.advance(60)
    monkeypatch.setattr(files.space, "publish", publish)
    with pytest.raises(LostLease):
        files.register(job, [("text","answer",b"draft")])
    with store.db.connection() as db:
        assert not db.execute("SELECT 1 FROM artifacts").fetchone()
        assert db.execute("SELECT storage_pending FROM users").fetchone()[0] is None
    assert not list(files.storage.rglob("*.txt"))


def child(script, *args):
    return subprocess.run([sys.executable, "-B", "-c", script, *map(str, args)],
                          cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True,
                          timeout=20, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def test_process_locks_and_maintenance(store, tmp_path):
    path = store.db.path
    locks = ResourceLocks(path.parent, "account")
    with role_lock(path, "agent"), locks.one(OWNER), locks.one(OWNER):
        child("""
from pathlib import Path
import sys
from app.files.offline import Busy, role_lock, exclusive, file_lock
path, resource = map(Path, sys.argv[1:])
with role_lock(path, 'api'), role_lock(path, 'rag'):
    pass
for lock in (role_lock(path, 'agent'), exclusive(path), file_lock(resource)):
    try:
        with lock:
            raise AssertionError('lock not held')
    except Busy:
        pass
""", path, locks.path(OWNER))
        assert main(["upgrade", "--data-dir", str(path.parent)]) == 1
        with pytest.raises(Busy):
            create(tmp_path, tmp_path.parent / "unreachable", None, None)
    with exclusive(path):
        with pytest.raises(Busy), role_lock(path, "agent"):
            pass
    assert main(["upgrade", "--data-dir", str(path.parent)]) == 0



def test_unblock_only_verified_batch_in_turn_order(store):
    from types import SimpleNamespace

    prior, _ = submit(store)
    first, _ = submit(store, "second", waiting=True)
    second, _ = submit(store, "third", waiting=True)
    papers = {"p": SimpleNamespace(active_ingestion_id="batch")}
    a, b = dispatch(store, first), dispatch(store, second)
    with store.db.connection(write=True) as db:
        assert not store.queue.unblock(db, a, papers=papers)
    store.cancel(OWNER, prior)
    with store.db.connection(write=True) as db:
        assert not store.queue.unblock(db, a)
        assert not store.queue.unblock(db, b, papers=papers)
        assert store.queue.unblock(db, a, papers=papers)
        assert not store.queue.unblock(db, b, papers=papers)
    assert store.finish(first, lease=take(store, first), answer="ok")
    with store.db.connection(write=True) as db:
        assert store.queue.unblock(db, b, papers=papers)


def test_competing_consumers(store):
    from concurrent.futures import ThreadPoolExecutor

    rid, _ = submit(store)
    ident = dispatch(store, rid)
    assert store.queue.reserve(ident)
    def contender(_):
        return child("""
from app.db.database import Database
from app.tasks.outbox import Outbox
from datetime import datetime
from pathlib import Path
import sys
path, instant, ident, rid = sys.argv[1:]
q = Outbox(Database(Path(path)), lambda: datetime.fromisoformat(instant))
print(int(q.claim(ident, "qa", rid) is not None))
""", store.db.path, store.clock().isoformat(), ident, rid).stdout.strip()
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(contender, range(2))) == ["0", "1"]
    assert sum(e["event"] == "run.started" for e in store.events(OWNER, rid, 0)[0]) == 1


def test_catalog_ownership_and_recovery(store):
    from app.rag.embedding_jobs import EmbeddingJobs
    from app.rag.store import PaperStore
    from app.tasks.outbox import Outbox

    root = store.db.path.parent
    catalog = PaperStore(root/"rag.sqlite3", root.parent/"storage")
    q = Outbox(catalog.db, store.clock)
    local = EmbeddingJobs(catalog, store.clock)
    with catalog.db.connection(write=True) as db:
        db.execute("""INSERT INTO papers(paper_id,user_id,file_sha256,title,uploaded_at,updated_at,status)
                      VALUES('p',?,'digest','title','t','t','processing')""", (OWNER,))
        db.execute("""INSERT INTO ingestions(ingestion_id,paper_id,status,parser,started_at)
                      VALUES('batch','p','processing','test','t')""")
        a = q.enqueue(db, "ingest", "batch")
        assert not q.unblock(db, a)
    assert not q.reserve(a) and not catalog.unfinished()
    with catalog.db.connection(write=True) as db:
        db.execute("UPDATE ingestions SET stage='file_saved'")
        assert q.unblock(db, a)
    assert q.reserve(a)
    lease = q.claim(a, "ingest", "batch")
    assert lease and q.renew(lease)
    with pytest.raises(ValueError):
        q.commit(lease, lambda *_: None)
    def finish_ingest(db, task, now):
        db.execute("""UPDATE ingestions SET status='ready',stage='completed',embedding_status='pending'
                      WHERE ingestion_id=?""", (task["ingestion_id"],))
        db.execute("UPDATE papers SET status='ready',active_ingestion_id='batch'")
        return q.enqueue(db, "embed", "batch")
    b = q.commit(lease, finish_ingest)
    assert q.reserve(b) and local.claim() is None
    token = q.claim(b, "embed", "batch")
    assert token
    local.recover()
    assert q.renew(token)
    store.clock.advance(60)
    c = q.recover(b, retry_safe=True)
    assert c and q.reserve(c)
    fresh = q.claim(c, "embed", "batch")
    assert fresh and fresh.epoch == 2 and not q.renew(token)
    with pytest.raises(LostLease):
        q.commit(token, lambda *_: None)
    def finish_embed(db, task, now):
        db.execute("""UPDATE ingestions SET embedding_status='ready',embedding_claim=NULL,
                      target_embedding_model='test',embedding_model='test',embedding_dim=1024
                      WHERE embedding_claim=?""", (fresh.token,))
    q.commit(fresh, finish_embed)
    assert not q.renew(fresh)
    catalog.db.close()


def test_switch_summary_intent(store):
    with store.db.connection(write=True) as db:
        db.execute("""INSERT INTO model_switches(switch_id,session_id,request_id,source_epoch,
            source_config_id,source_revision,source_label,target_config_id,target_revision,target_label,
            ingestion_id,through_turn,last_turn,status,created_at,expires_at)
            VALUES('sw','s','change',1,'c',1,'old','next',1,'new','batch',1,1,'generating','t','2030')""")
        ident = store.queue.enqueue(db, "switch_summary", "sw")
    assert store.queue.reserve(ident)
    lease = store.queue.claim(ident, "switch_summary", "sw")
    begin_call(store.queue, lease, "compress")
    store.clock.advance(60)
    assert not store.queue.recover(ident, retry_safe=True)
    with store.db.connection() as db:
        assert db.execute("SELECT status FROM model_switches").fetchone()[0] == "unknown"
        assert tuple(db.execute("SELECT run_id,switch_id,state FROM model_calls").fetchone()) == (
            None, "sw", "unknown")


def test_previous_pair_history_partial_failure_and_resume(tmp_path, monkeypatch):
    from contextlib import closing
    from app.db import migrate
    from app.db.migrations import FILES, SchemaError, require_current
    from app.files.backup import local_format, FORMAT, PREVIOUS
    from migrations.baseline import snapshot

    for name, version in PREVIOUS["sqlite"].items():
        with closing(sqlite3.connect(tmp_path/FILES[name])) as db:
            if name == "catalog":
                db.executescript(snapshot(name, "catalog_0002.sql"))
            else:
                db.executescript(snapshot(name))
                for i in range(2, 5):
                    db.executescript(snapshot(name, f"agent_{i:04}.sql"))
                seed(db)
            db.execute("CREATE TABLE alembic_version(version_num TEXT PRIMARY KEY)")
            db.execute("INSERT INTO alembic_version VALUES(?)", (version,))
            db.commit()
    assert local_format(tmp_path) == PREVIOUS
    path = tmp_path / FILES["agent"]
    local = ChatStore(Database(path), Clock())
    # 固定按 agent_0004 的结构造历史数据，不能调用依赖更新版表的当前接单入口。
    first, retry = "legacy-first", "legacy-retry"
    with local.db.connection(write=True) as db:
        for turn, rid in enumerate((first, retry, "waiting1", "waiting2"), 1):
            db.execute("""INSERT INTO runs(run_id,session_id,request_id,turn_index,question,mode,
                       model_config_id,model_config_revision,model_name_snapshot,context_epoch,
                       ingestion_id,status,stage,created_at,retry_of,wait_for_batch)
                       VALUES(?,'s',?,?,'旧提问','qa','c',1,'demo',1,'batch',?,'旧进度','t',?,?)""",
                       (rid, rid, turn, "failed" if turn == 1 else "queued", first if turn == 2 else None, turn > 2))
            db.execute("""INSERT INTO messages(message_id,session_id,run_id,sequence_index,scope,native_id,
                       role,message_json,visible,created_at)
                       VALUES(?,'s',?,0,'main',?,'human','{"content":"旧提问"}',1,'t')""", (rid, rid, rid))
            db.execute("INSERT INTO run_events VALUES(?,1,'run.queued','{}','t')", (rid,))
        db.execute("""INSERT INTO artifacts(artifact_id,user_id,session_id,run_id,ingestion_id,
                    context_epoch,kind,filename,media_type,size_bytes,sha256,revision,created_at)
                    VALUES('a',?,'s',?,'batch',1,'text','note.txt','text/plain',1,'digest',1,'t')""",
                   (OWNER, first))
        history = [tuple(r) for r in db.execute("SELECT rowid,run_id,retry_of FROM runs ORDER BY rowid")]
    original = migrate.prepare_locked
    def injected(engine, path, name):
        if name == "catalog":
            raise sqlite3.OperationalError("模拟第二库失败")
        return original(engine, path, name)
    args = ["upgrade", "--data-dir", str(tmp_path)]
    with monkeypatch.context() as patch:
        patch.setattr(migrate, "prepare_locked", injected)
        assert main(args) == 1
    with pytest.raises(SchemaError):
        require_current(tmp_path/FILES["catalog"], "catalog")
    with pytest.raises(ValueError):
        local_format(tmp_path)
    assert main(args) == main(args) == 0
    assert local_format(tmp_path) == FORMAT
    with local.db.connection(write=True) as db:
        assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert history == [tuple(r) for r in db.execute("SELECT rowid,run_id,retry_of FROM runs ORDER BY rowid")]
        assert db.execute("SELECT retry_of FROM runs WHERE run_id=?", (retry,)).fetchone()[0] == first
        assert db.execute("SELECT count(*) FROM run_events").fetchone()[0] == 4
        assert db.execute("SELECT count(*) FROM messages").fetchone()[0] == 4
        assert db.execute("SELECT run_id FROM artifacts").fetchone()[0] == first
        assert db.execute("SELECT count(*) FROM runs WHERE conversation_task_id IS NOT NULL").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM runs WHERE wait_for_batch=1").fetchone()[0] == 2
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE runs SET ingestion_id='other'")
    local.db.close()


def test_refresh_sse_and_user_decision(tmp_path):
    import asyncio
    from tests.test_papers import running, register, browser

    async def scenario():
        async with running(tmp_path) as (app, client), browser(app) as other:
            uid = await register(client)
            await register(other, "readerB")
            # 通过应用的真实鉴权和事件流读取模拟调度的结果。
            store = app.state.chat.store
            store.managed_modes = frozenset({"qa"})
            with store.db.connection(write=True) as db:
                seed_chat(db, uid)
            rid, _ = submit(store, owner=uid)
            path = "/runs/" + rid
            lease = take(store, rid)
            begin_call(store.queue, lease, "external")
            assert (await other.post(path+"/cancel")).status_code == 404
            assert (await client.post(path+"/cancel")).json()["status"] == "cancel_requested"
            store.finish(rid, lease=lease, interrupted=True)
            assert not store.busy(uid, "p", "batch")
            for _ in range(2):
                data = (await client.get("/sessions/s/messages")).json()["messages"]
                assert len(data) == 1 and data[0]["status"] == "needs_confirmation"
                detail = (await client.get(path)).json()
                assert "checkpoint_json" not in detail
                last = detail["last_event_seq"]
                replay = await client.get(path+"/events?after="+str(last-1))
                assert replay.headers["content-type"].startswith("text/event-stream")
                assert replay.text.count("event: ") == 1 and "event: run.needs_confirmation" in replay.text
                assert lease.token not in replay.text
                assert (await client.get(path+"/events?after="+str(last))).status_code == 204
            assert (await other.post(path+"/resolve")).status_code == 404
            assert (await client.post(path+"/resolve")).json()["status"] == "interrupted"
            assert (await client.post(path+"/resolve")).json()["last_event_seq"] == last+1
            with store.db.connection() as db:
                assert db.execute("SELECT count(*) FROM model_calls").fetchone()[0] == 1

    asyncio.run(scenario())


def test_expiry_before_start_and_no_billing(store):
    rid, _ = submit(store)
    ident = dispatch(store, rid)
    store.clock.advance(300)
    assert not store.queue.reserve(ident)
    assert store.queue.recover(ident, retry_safe=True) is None
    assert store.detail(OWNER, rid)["status"] == "interrupted"
    with store.db.connection() as db:
        assert not db.execute("SELECT 1 FROM model_calls").fetchone()


def test_quota_under_concurrent_publish(store, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    root = tmp_path/"storage"
    root.mkdir()
    files = Artifacts(store, root)
    rid, _ = submit(store, mode="agent")
    lease = take(store, rid, "agent")
    job = {"run_id":rid, "user_id":OWNER, "lease":lease}
    with store.db.connection(write=True) as db:
        db.execute("UPDATE users SET quota_bytes=5")
    barrier = Barrier(2)
    def write(index):
        barrier.wait(timeout=5)
        try:
            files.register(job, [("text", "note"+str(index), b"note")])
            return 200
        except HTTPException as error:
            return error.status_code
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(write, range(2))) == [200, 507]
    assert files.space.usage(OWNER)["used_bytes"] == 4
    with store.db.connection() as db:
        assert db.execute("SELECT count(*) FROM artifacts").fetchone()[0] == 1


def test_revoked_model_stops_new_calls_and_recovery(store):
    rid, _ = submit(store)
    lease = take(store, rid)
    with store.db.connection(write=True) as db:
        db.execute("UPDATE user_model_configs SET revision=revision+1")
    with pytest.raises(LostLease):
        begin_call(store.queue, lease, "answer")
    assert not store.queue.renew(lease)
    store.clock.advance(60)
    assert store.queue.recover(lease.dispatch_id, retry_safe=True) is None
    assert store.detail(OWNER, rid)["status"] == "interrupted"


def test_expiry_during_commit_rolls_back(store, monkeypatch):
    import app.chat.chat_store as chat_store

    rid, _ = submit(store)
    lease = take(store, rid)
    call = begin_call(store.queue, lease, "answer")
    original = chat_store.status_event

    def delay(*args, **kwargs):
        original(*args, **kwargs)
        store.clock.advance(60)

    with monkeypatch.context() as patch:
        patch.setattr(chat_store, "status_event", delay)
        with pytest.raises(LostLease):
            store.finish(rid, lease=lease, call_id=call, answer="迟到")
    assert not store.queue.recover(lease.dispatch_id, retry_safe=True)
    assert store.detail(OWNER, rid)["status"] == "needs_confirmation"
    assert all(event["event"] != "run.completed" for event in store.events(OWNER, rid, 0)[0])
    assert len(store.messages(OWNER, "s", None, 10)["messages"]) == 1


def test_purge_removes_call_and_dispatch_history(store):
    from app.files.trash_cleanup import Cleanup

    rid, _ = submit(store)
    lease = take(store, rid)
    call = begin_call(store.queue, lease, "answer")
    store.finish(rid, lease=lease, call_id=call, answer="结果")
    with store.db.connection(write=True) as db:
        Cleanup.remove_records(db, {"resource_type":"session", "user_id":OWNER, "resource_id":"s"})
        for table in ("sessions", "runs", "run_events", "model_calls", "messages", "task_outbox"):
            assert not db.execute("SELECT 1 FROM "+table).fetchone()
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
