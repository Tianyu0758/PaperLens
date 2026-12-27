"""为每个 SQLite 库提供独立的同步会话工厂，兼容尚未迁移的原生 SQL 事务。"""

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from sqlalchemy.orm import Session, sessionmaker

from app.db.engines import sqlite_engine
from app.db.migrations import require_current


class Database:
    def __init__(self, path: Path, name: str = "agent"):
        self.path = path
        self.name = name
        self.engine = sqlite_engine(path)
        self.sessions = sessionmaker(self.engine, expire_on_commit=False)

    def check_version(self) -> None:
        require_current(self.path, self.name)

    def close(self) -> None:
        self.engine.dispose()

    @contextmanager
    def session(self, *, write: bool = False) -> Iterator[Session]:
        """一个线程完成整个事务，写操作在读取旧状态前获取 SQLite 写锁。"""
        if write:
            with self.sessions.begin() as db:
                db.connection(execution_options={"immediate": True})
                yield db
            return
        # 只读操作按需取连接，退出时结束快照，不提交意外修改。
        with self.sessions() as db:
            yield db

    @contextmanager
    def connection(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        """旧仓库仍使用 sqlite3.Row。每次归还时关闭物理连接，避免 ATTACH 残留。"""
        with closing(self.engine.raw_connection()) as raw:
            db = raw.driver_connection
            db.row_factory = sqlite3.Row
            try:
                if write:
                    db.execute("BEGIN IMMEDIATE")
                yield db
                if write:
                    db.commit()
            except BaseException:
                db.rollback()
                raise
