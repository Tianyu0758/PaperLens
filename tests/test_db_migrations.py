"""在临时 SQLite 库上验证两套基线、旧数据接管、并发事务、异常回滚与启动边界。"""

import asyncio
import hashlib
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError

from app.accounts.auth import AuthError, AuthService, Cookies
from app.db.database import Database
from app.db.migrate import main
from app.db.migrations import FILES, TARGETS, SchemaError, inspect_file, prepare
from app.db.models.agent import AgentBase, User
from app.db.models.catalog import CatalogBase, Chunk
from app.main import create_app
from app.rag.store import PaperStore, Scope
from app.accounts.security import digest, new_token
from migrations import baseline

# 取自迁移前两套建表常量在内存库执行后的 sqlite_schema，保留独立于新模型的对照。
FINGERPRINTS = {
    "agent": "41fbe2f30c3e7e3e1805c3adfb1152b493926b4c72134c5a05c56911dc4fc4eb",
    "catalog": "fb7f1f0e4d481547b8a4e518b56aec6424f63d95812afd453fe35ac5b22f0a7d",
}


def command(action: str, path: Path) -> int:
    return main([action, "--data-dir", str(path)])


def legacy(path: Path, name: str):
    with closing(sqlite3.connect(path)) as db:
        db.executescript(baseline.snapshot(name))


@pytest.mark.parametrize(("name", "base"), [("agent", AgentBase), ("catalog", CatalogBase)])
def test_frozen_schema_and_all_mapped_tables(tmp_path, name, base):
    path = tmp_path / FILES[name]
    with closing(sqlite3.connect(":memory:")) as original:
        original.executescript(baseline.snapshot(name))
        initial = original.execute("SELECT type,name,sql FROM sqlite_schema WHERE sql IS NOT NULL ORDER BY type,name").fetchall()
        assert hashlib.sha256(repr(initial).encode()).hexdigest() == FINGERPRINTS[name]
    path.touch()
    assert inspect_file(path, name) == "empty"
    db = Database(path, name)
    assert prepare(db.engine, path, name) == TARGETS[name]
    with db.connection() as conn:
        rows = [tuple(r) for r in conn.execute(
            "SELECT type,name,sql FROM sqlite_schema WHERE sql IS NOT NULL "
            "AND name <> 'alembic_version' ORDER BY type,name"
        )]
        if name == "agent":
            assert "wait_for_batch" in {r[1] for r in conn.execute("PRAGMA table_info(runs)")}
            assert "batch_waiters" in {r[1] for r in conn.execute("PRAGMA index_list(runs)")}
        else:
            columns = {r[1] for r in conn.execute("PRAGMA table_info(chunks)")}
            assert "text" not in columns and "text_sha256" in columns
        assert {r[1] for r in rows if r[0] == "table"} == set(base.metadata.tables)
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
        # 只在隔离的内存库用模型建表，核对类型、默认值、生成列、外键与索引。
        engine = sa.create_engine("sqlite://")
        try:
            base.metadata.create_all(engine)
            with engine.connect() as orm:
                for table in base.metadata.tables:
                    for pragma in ("table_xinfo", "foreign_key_list", "index_list"):
                        sql = f"PRAGMA {pragma}({table})"
                        start = 0 if pragma == "table_xinfo" else 1
                        assert sorted(r[start:] for r in conn.execute(sql)) == sorted(
                            r[start:] for r in orm.exec_driver_sql(sql)
                        )
        finally:
            engine.dispose()
    db.close()


def test_unversioned_copies_preserve_sessions_active_paper_and_ids(tmp_path):
    source, copy = tmp_path / "第一阶段", tmp_path / "升级 副本"
    source.mkdir()
    copy.mkdir()
    scope = Scope(*(str(uuid4()) for _ in range(3)))
    token = new_token()
    for name, filename in FILES.items():
        legacy(source / filename, name)
        with closing(sqlite3.connect(source / filename)) as db:
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                if name == "agent":
                    db.execute("INSERT INTO users(user_id,username,display_name,password_hash,created_at,updated_at)"
                               " VALUES(?, 'Reader', '读者', 'fixture', 't', 't')", (scope.user_id,))
                    db.execute("INSERT INTO auth_sessions(auth_session_id,user_id,token_hash,created_at,"
                               "last_seen_at,expires_at) VALUES('device',?,?,'t','2090','2091')",
                               (scope.user_id, digest(token)))
                else:
                    db.execute("INSERT INTO papers VALUES(?,?,'sha','论文','t','t','processing',NULL)",
                               (scope.paper_id, scope.user_id))
                    db.execute("INSERT INTO ingestions VALUES(?,?,'ready','pypdf',NULL,1,NULL,'t','t')",
                               (scope.ingestion_id, scope.paper_id))
                    db.execute("UPDATE papers SET status='ready',active_ingestion_id=?", (scope.ingestion_id,))
                    db.execute("INSERT INTO chunks VALUES('c',?,?,'s','body','正文',1,0,'旧证据')",
                               (scope.paper_id, scope.ingestion_id))
            with closing(sqlite3.connect(copy / filename)) as dest:
                db.backup(dest)
        assert inspect_file(copy / filename, name) == "legacy"
    # 含论文的旧目录拒绝升级，两个文件均不动。演练在新空目录保留账号。
    files = {f: (copy / f).read_bytes() for f in FILES.values()}
    assert command("upgrade", copy) == 1
    assert files == {f: (copy / f).read_bytes() for f in FILES.values()}
    with closing(sqlite3.connect(copy / FILES["catalog"])) as old:
        assert old.execute("SELECT text FROM chunks").fetchone() == ("旧证据",)
        assert old.execute("SELECT active_ingestion_id FROM papers").fetchone() == (scope.ingestion_id,)
    fresh = tmp_path / "新目录"
    fresh.mkdir()
    (fresh / FILES["agent"]).write_bytes(files[FILES["agent"]])
    legacy(fresh / FILES["catalog"], "catalog")
    assert command("upgrade", fresh) == 0
    before = {f: (fresh / f).read_bytes() for f in FILES.values()}
    assert command("upgrade", fresh) == 0
    assert before == {f: (fresh / f).read_bytes() for f in FILES.values()}
    for name, filename in FILES.items():
        assert inspect_file(source / filename, name) == "legacy"
        assert inspect_file(fresh / filename, name) == TARGETS[name]

    db = Database(fresh / FILES["agent"])
    auth = AuthService(db)
    assert auth.current(token).account.user_id == scope.user_id
    with pytest.raises(IntegrityError, match="username is immutable"), db.session(write=True) as session:
        session.get(User, scope.user_id).username = "Other"
    with db.session(write=True) as session:
        account = session.get(User, scope.user_id)
        assert account.username_key == "reader"
        account.role = "admin"
    with pytest.raises(AuthError):
        auth.current(token)
    db.close()


@pytest.mark.parametrize(("name", "change", "problem"), [
    ("agent", "DROP TRIGGER prevent_username_change", "prevent_username_change"),
    ("agent", "DROP VIEW live_sessions", "live_sessions"),
    ("agent", "ALTER TABLE users ADD COLUMN unexpected TEXT", "定义不同 table users"),
    ("catalog", "DROP INDEX one_ingestion", "one_ingestion"),
    ("catalog", "CREATE TABLE unknown(id INTEGER)", "unknown"),
    ("catalog", "INSERT INTO chunks VALUES('a','p','b','s','body','t',1,0,'orphan')", "外键冲突"),
])
def test_refuse_drift_before_writing_either_file(tmp_path, name, change, problem, capsys):
    for key, filename in FILES.items():
        legacy(tmp_path / filename, key)
    with closing(sqlite3.connect(tmp_path / FILES[name])) as db:
        db.execute("PRAGMA foreign_keys=OFF")
        with db:
            db.execute(change)
    before = {p: p.read_bytes() for p in tmp_path.iterdir()}
    assert command("upgrade", tmp_path) == 1
    assert problem in capsys.readouterr().out
    assert before == {p: p.read_bytes() for p in tmp_path.iterdir()}


def test_unknown_revision_is_never_overwritten(tmp_path):
    assert command("upgrade", tmp_path) == 0
    path = tmp_path / FILES["agent"]
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE alembic_version SET version_num='future_0099'")
    assert command("upgrade", tmp_path) == 1
    with pytest.raises(SchemaError, match="版本不受支持"):
        inspect_file(path, "agent")


def test_version_alone_cannot_hide_a_broken_catalog(tmp_path):
    assert command("upgrade", tmp_path) == 0
    papers = PaperStore(tmp_path / FILES["catalog"], tmp_path / "storage")
    owner = str(uuid4())
    pid, scope = papers.begin(owner, "pypdf", None, digest="active")
    with papers.db.connection(write=True) as db:
        db.execute("DROP INDEX one_ingestion")

    async def attempt():
        app = create_app(tmp_path / FILES["agent"])
        with pytest.raises(SchemaError, match="one_ingestion"):
            async with app.router.lifespan_context(app):
                pytest.fail("结构有差异时不能恢复任务")

    asyncio.run(attempt())
    assert command("upgrade", tmp_path) == 1
    assert papers.status(owner, pid)["ingestion_status"] == "processing"
    assert papers.expected_hash(scope) == "active"
    papers.db.close()


def test_foreign_keys_enforced_and_manual_damage_detected(tmp_path):
    assert command("upgrade", tmp_path) == 0
    path = tmp_path / FILES["catalog"]
    db = Database(path, "catalog")
    with pytest.raises(IntegrityError, match="FOREIGN KEY"), db.session(write=True) as session:
        record = chunk()
        record.pop("text")
        session.add(Chunk(**record, text_sha256="0"*64, paper_id="missing", ingestion_id="missing"))
    with closing(sqlite3.connect(path)) as unsafe, unsafe:
        unsafe.execute("PRAGMA foreign_keys=OFF")
        unsafe.execute("INSERT INTO chunks VALUES('a','p','b','s','body','t',1,0,?)", ("0"*64,))
    assert command("status", tmp_path) == 1
    assert command("upgrade", tmp_path) == 1
    db.close()


def test_failed_baseline_rolls_back_all_ddl(tmp_path, monkeypatch):
    def fail(connection, name):
        connection.exec_driver_sql("CREATE TABLE half_created(id TEXT)")
        raise RuntimeError("中途失败")

    db = Database(tmp_path / FILES["agent"])
    with monkeypatch.context() as patch:
        patch.setattr(baseline, "apply_baseline", fail)
        with pytest.raises(RuntimeError, match="中途失败"):
            prepare(db.engine, db.path, db.name)
    assert inspect_file(db.path, db.name) == "empty"
    assert prepare(db.engine, db.path, db.name) == TARGETS["agent"]
    db.close()


def test_agent_0002_preserves_original_versions_waiters_and_dependencies(tmp_path):
    """旧会话、已发布文件、切换及排队记录只能继承迁移前保存的来源。"""
    path = tmp_path / FILES["agent"]
    with closing(sqlite3.connect(path)) as db:
        db.executescript(baseline.snapshot("agent"))
        db.executescript(baseline.snapshot("agent", "agent_0002.sql"))
        db.executescript("""
          PRAGMA foreign_keys=ON;
          CREATE TABLE alembic_version(version_num TEXT PRIMARY KEY);
          INSERT INTO alembic_version VALUES('agent_0002');
          INSERT INTO users(user_id,username,display_name,password_hash,created_at,updated_at)
              VALUES('u','reader','reader','test','t','t');
          INSERT INTO sessions(session_id,user_id,paper_id,title,created_at,updated_at,source_deleted_at)
              VALUES('s','u','p','chat','t','t',NULL),('gone','u',NULL,'history','t','t','d');
          INSERT INTO runs(run_id,session_id,request_id,turn_index,question,mode,model_config_id,
            model_config_revision,model_name_snapshot,context_epoch,ingestion_id,status,stage,created_at,wait_for_batch)
              VALUES('r','s','one',1,'q','agent','c',1,'model',1,'old','completed','ok','t',0),
                    ('w','s','two',2,'q','qa','c',1,'model',1,'new','queued','wait','t',1),
                    ('g','gone','three',1,'q','qa','c',1,'model',1,'missing','completed','ok','t',0);
          UPDATE runs SET result_json='{"citations":[{"paper_id":"p","ingestion_id":"old"}]}' WHERE run_id='r';
          INSERT INTO run_events VALUES('r',1,'run.completed','{}','t');
          INSERT INTO messages(message_id,session_id,run_id,sequence_index,scope,native_id,role,message_json,created_at)
              VALUES('m','s','r',0,'main','m','ai','{}','t');
          INSERT INTO artifacts(artifact_id,user_id,session_id,run_id,paper_id,ingestion_id,context_epoch,kind,
            filename,media_type,size_bytes,sha256,revision,created_at)
              VALUES('f','u','s','r','p','old',1,'html','index.html','text/html',1,'hash',1,'t');
          INSERT INTO model_switches(switch_id,session_id,request_id,source_epoch,source_config_id,source_revision,
            source_label,target_config_id,target_revision,target_label,ingestion_id,through_turn,last_turn,status,
            created_at,expires_at) VALUES('x','s','req',1,'c',1,'m','d',1,'n','old',1,1,'cancelled','t','t');
        """)
    assert inspect_file(path, "agent") == "agent_0002"
    assert command("upgrade", tmp_path) == command("upgrade", tmp_path) == 0
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT scope_mode,selected_paper_ids_json FROM live_sessions WHERE session_id='s'").fetchone() == (
            "selected", '["p"]')
        assert db.execute("SELECT scope_snapshot_json FROM runs WHERE run_id='g'").fetchone() == (None,)
        pair = {"paper_id":"p", "ingestion_id":"old"}
        answer = db.execute("SELECT scope_snapshot_json,result_json FROM runs WHERE run_id='r'").fetchone()
        assert json.loads(answer[0])["targets"] == json.loads(answer[1])["citations"] == [pair]
        queued = db.execute("SELECT scope_snapshot_json,wait_for_batch FROM runs WHERE run_id='w'").fetchone()
        assert json.loads(queued[0])["targets"] == [dict(pair, ingestion_id="new")] and queued[1] == 1
        for table in ("artifacts","model_switches"):
            assert json.loads(db.execute(f"SELECT sources_json FROM {table}").fetchone()[0]) == [pair]
        assert db.execute("SELECT count(*) FROM messages JOIN run_events USING(run_id)").fetchone()[0] == 1
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            db.execute("UPDATE runs SET scope_snapshot_json='{}'")


def test_upgrade_0003_keeps_old_files_and_last_revision(tmp_path):
    """升级前的文件路径和最高版本保留，旧账号获得默认配额。"""
    path = tmp_path / FILES["agent"]
    with closing(sqlite3.connect(path)) as db:
        db.executescript(baseline.snapshot("agent"))
        for version in ("agent_0002.sql", "agent_0003.sql"):
            db.executescript(baseline.snapshot("agent", version))
        db.executescript("""
          PRAGMA foreign_keys=ON;
          CREATE TABLE alembic_version(version_num TEXT PRIMARY KEY);
          INSERT INTO alembic_version VALUES('agent_0003');
          INSERT INTO users(user_id,username,display_name,password_hash,created_at,updated_at)
            VALUES('u','reader','reader','test','t','t');
          INSERT INTO sessions(session_id,user_id,paper_id,title,created_at,updated_at)
            VALUES('s','u','p','chat','t','t'),('empty','u','p','other','t','t');
          INSERT INTO runs(run_id,session_id,request_id,turn_index,question,mode,model_config_id,
            model_config_revision,model_name_snapshot,context_epoch,ingestion_id,status,stage,created_at)
            VALUES('r','s','one',1,'q','agent','c',1,'model',1,'old','completed','ok','t');
          INSERT INTO artifacts(artifact_id,user_id,session_id,run_id,paper_id,ingestion_id,context_epoch,kind,
            filename,media_type,size_bytes,sha256,deck_id,revision,created_at)
            VALUES('a','u','s','r','p','old',1,'html','v7.html','text/html',1,'hash','deck',7,'t'),
                  ('b','u','s','r','p','old',1,'html','v2.html','text/html',1,'hash','deck',2,'t');
        """)
    assert inspect_file(path, "agent") == "agent_0003"
    assert command("upgrade", tmp_path) == command("upgrade", tmp_path) == 0
    assert inspect_file(path, "agent") == TARGETS["agent"]
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT quota_bytes,storage_pending FROM users").fetchone() == (2 * 1024**3, None)
        assert db.execute("SELECT layout,expires_at FROM artifacts").fetchall() == [(1, None), (1, None)]
        versions = {sid: json.loads(v) for sid, v in db.execute("SELECT session_id,revisions_json FROM sessions")}
        assert versions == {"s": {"deck": 7}, "empty": {}}
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


def test_status_and_app_startup_never_create_or_stamp(tmp_path):
    async def attempt():
        app = create_app(tmp_path / FILES["agent"])
        with pytest.raises(SchemaError, match="app.db.migrate upgrade"):
            async with app.router.lifespan_context(app):
                pytest.fail("不兼容的结构不能进入服务状态")

    assert command("status", tmp_path) == 0
    asyncio.run(attempt())
    assert not list(tmp_path.iterdir())
    for name, filename in FILES.items():
        legacy(tmp_path / filename, name)
    asyncio.run(attempt())
    assert all(inspect_file(tmp_path / filename, name) == "legacy" for name, filename in FILES.items())


def chunk(index=0):
    return dict(chunk_id=str(uuid4()), section_id="s", section_type="body", section_path="正文",
                page_number=None, chunk_index=index, text="证据")


def test_reindex_rollback_and_explicit_chunk_columns(tmp_path):
    assert command("upgrade", tmp_path) == 0
    papers = PaperStore(tmp_path / FILES["catalog"], tmp_path / "storage")
    owner = str(uuid4())
    pid, first = papers.begin(owner, "pypdf", None, digest="abc", title="旧版")
    papers.finish(first, None, [chunk()])
    _, second = papers.begin(owner, "grobid", "model", paper_id=pid)
    with pytest.raises(IntegrityError):
        papers.finish(second, "新版", [chunk(), chunk()])
    assert papers.active(owner, pid) == (first, None)
    assert papers.status(owner, pid)["ingestion_status"] == "processing"
    with papers.db.session() as session:
        assert session.scalar(sa.select(sa.func.count()).select_from(Chunk)) == 1
    with papers.db.connection(write=True) as db:
        db.execute("ALTER TABLE chunks ADD COLUMN future_column TEXT")
    papers.finish(second, "新版", [dict(chunk(), paper_id="untrusted", ingestion_id="untrusted")])
    assert papers.activate(second, expected=first.ingestion_id)
    assert papers.active(owner, pid) == (second, None)
    assert papers.chunks(second)[0]["text_sha256"] == hashlib.sha256("证据".encode()).hexdigest()
    assert papers.chunks(second)[0]["paper_id"] == pid
    assert not papers.chunks(first)
    papers.db.close()


def test_wal_concurrent_writers_read_snapshot_and_connection_cleanup(tmp_path):
    assert command("upgrade", tmp_path) == 0
    db = Database(tmp_path / FILES["agent"])
    auth = AuthService(db)
    login = auth.register("Reader", "example123", Cookies())
    user_id = login.account.user_id
    auth.logout(Cookies(None, "bad"))
    assert auth.current(login.cookies.session).account.user_id == user_id
    opening = Barrier(5)

    def rename(i):
        opening.wait(timeout=10)
        return auth.rename(login.cookies.session, f"读者{i}").display_name

    with ThreadPoolExecutor(max_workers=4) as pool, db.session() as session:
        assert session.scalar(sa.text("PRAGMA foreign_keys")) == 1
        query = sa.select(User.display_name).where(User.user_id == user_id)
        assert session.scalar(query) == "Reader"
        jobs = [pool.submit(rename, i) for i in range(4)]
        opening.wait(timeout=10)
        assert [job.result(timeout=10) for job in jobs] == [f"读者{i}" for i in range(4)]
        assert session.scalar(query) == "Reader"
    assert auth.current(login.cookies.session).account.display_name.startswith("读者")
    with pytest.raises(RuntimeError), db.session(write=True) as session:
        conn = session.connection().connection.driver_connection
        session.get(User, user_id).display_name = "不会提交"
        session.flush()
        raise RuntimeError("回滚")
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")
    assert auth.current(login.cookies.session).account.display_name != "不会提交"
    with db.connection() as raw:
        raw.execute("ATTACH DATABASE ? AS library", (str(tmp_path / FILES["catalog"]),))
    with pytest.raises(sqlite3.ProgrammingError):
        raw.execute("SELECT 1")
    with db.connection() as new:
        assert "library" not in {row["name"] for row in new.execute("PRAGMA database_list")}
    db.close()
