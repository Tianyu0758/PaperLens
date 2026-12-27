"""区分新库、第一阶段旧库和已登记的数据库。仅为符合对应基线的旧库登记版本。"""

import sqlite3
from contextlib import closing
from functools import lru_cache
from pathlib import Path
from threading import Lock

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Engine

from migrations.baseline import snapshot
from app.files.offline import exclusive

ROOT = Path(__file__).resolve().parents[2]
FILES = {"agent": "agent.sqlite3", "catalog": "rag.sqlite3"}
BASELINES = {"agent": "agent_0001", "catalog": "catalog_0001"}
# 运行版本随应用发布固定。后续迁移需同时提供目标结构检查，旧库始终只登记到初始版本。
REVISIONS = {"agent": ("agent_0001", "agent_0002", "agent_0003", "agent_0004", "agent_0005", "agent_0006", "agent_0007", "agent_0008", "agent_0009", "agent_0010"),
             "catalog": ("catalog_0001", "catalog_0002", "catalog_0003")}
TARGETS = {name: revisions[-1] for name, revisions in REVISIONS.items()}
migration_lock = Lock()  # 三套迁移环境在同一进程中共用 Alembic 代理。


class SchemaError(RuntimeError):
    """记录版本或表结构与当前程序不匹配。"""


def configuration(name: str) -> Config:
    if name not in FILES and name != "retrieval":
        raise ValueError("未知数据库")
    return Config(ROOT / "alembic.ini", ini_section=name)


def _objects(db: sqlite3.Connection) -> dict[tuple[str, str], str]:
    # 表定义包括生成列、约束和外键。单独比较索引、触发器、视图，不比较内部自动索引。
    return {(kind, name): sql.replace("\r\n", "\n") for kind, name, sql in db.execute(
        "SELECT type,name,sql FROM sqlite_schema WHERE sql IS NOT NULL AND name NOT GLOB 'sqlite_*'"
    )}


@lru_cache(maxsize=8)
def _baseline(name: str, revision: str) -> dict[tuple[str, str], str]:
    with closing(sqlite3.connect(":memory:")) as expected:
        # catalog_0002 是整库快照，其余新版本按顺序叠加增量。
        versions = REVISIONS[name]
        end = versions.index(revision) if revision in versions else 0
        start = 1 if name == "catalog" and end >= 1 else 0
        expected.executescript(snapshot(name, versions[start]+".sql" if start else "baseline.sql"))
        for step in versions[start+1:end+1]:
            expected.executescript(snapshot(name, step+".sql"))
        return _objects(expected)


def _inspect(db: sqlite3.Connection, name: str, *, check_data: bool = False) -> str:
    actual = _objects(db)
    if not actual:
        return "empty"
    versioned = actual.pop(("table", "alembic_version"), None) is not None
    revision = "legacy"
    if versioned:
        versions = [r[0] for r in db.execute("SELECT version_num FROM alembic_version")]
        if len(versions) != 1 or versions[0] not in REVISIONS[name]:
            raise SchemaError(f"{name} 版本表为空、存在多条记录或版本不受支持，未执行升级")
        revision = versions[0]

    expected = _baseline(name, revision)
    differences = []
    for key in sorted(actual.keys() | expected.keys()):
        if actual.get(key) != expected.get(key):
            reason = "缺少" if key not in actual else "多出" if key not in expected else "定义不同"
            differences.append(f"{reason} {key[0]} {key[1]}")
    if differences:
        raise SchemaError(f"{name} 与对应结构不符，未修改该库。" + "，".join(differences))
    if (check_data or not versioned) and db.execute("PRAGMA foreign_key_check").fetchone():
        raise SchemaError(f"{name} 存在外键冲突，请在副本上核对数据")
    return revision


def _check_upgrade(db: sqlite3.Connection, name: str, state: str) -> None:
    if name == "catalog" and state in ("legacy", "catalog_0001"):
        if db.execute("SELECT 1 FROM papers LIMIT 1").fetchone():
            raise SchemaError("目录有旧论文，停止升级。请保留原库并在新目录初始化。")


def inspect_file(path: Path, name: str, *, check_data: bool = False, upgrading: bool = False) -> str:
    """只读检查不会因文件不存在而创建新库。"""
    if not path.exists():
        return "missing"
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        state = _inspect(db, name, check_data=check_data)
        if upgrading:
            _check_upgrade(db, name, state)
        return state


def require_current(path: Path, name: str) -> None:
    """正常启动只读检查，避免在应用进程中对用户库执行结构变更。"""
    state = inspect_file(path, name)
    if state != TARGETS[name]:
        raise SchemaError(
            f"{name} 当前状态为 {state}。已有数据请先备份，再运行 python -m app.db.migrate upgrade"
        )


def prepare(engine: Engine, path: Path, name: str) -> str:
    """在同一个写事务内重查结构、建立或登记基线并核验结果。"""
    with exclusive(path.with_name(FILES["agent"])):
        return prepare_locked(engine, path, name)


def prepare_locked(engine: Engine, path: Path, name: str) -> str:
    """调用方持有维护锁。重建 runs 使用独立短连接，提交前必须通过整库外键检查。"""
    with migration_lock:
        initial = inspect_file(path, name, check_data=True, upgrading=True)
        config = configuration(name)
        head = ScriptDirectory.from_config(config).get_current_head()
        if head != TARGETS[name]:
            raise SchemaError(f"{name} 的迁移历史与当前支持的版本不一致")
        if initial == head:
            return head
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(engine.raw_connection()) as raw:
            if raw.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                raise SchemaError(f"{name} 无法启用 WAL")
        with engine.connect().execution_options(immediate=True, rebuild_runs=name == "agent") as connection, connection.begin():
            db = connection.connection.driver_connection
            state = _inspect(db, name)
            _check_upgrade(db, name, state)
            config.attributes["connection"] = connection
            if state == "legacy":
                command.stamp(config, BASELINES[name])
                state = BASELINES[name]
            if state != head:
                command.upgrade(config, head)
            if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise SchemaError(f"{name} 完整性检查失败")
            if _inspect(db, name, check_data=True) != head:
                raise SchemaError(f"{name} 基线核验未通过，已中止事务")
        return head
