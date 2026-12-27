"""读取固定的第一阶段建表脚本。逐条执行以保留外部事务和触发器内部的分号。"""

import sqlite3
from pathlib import Path

from sqlalchemy import Connection


def snapshot(name: str, filename: str = "baseline.sql") -> str:
    return (Path(__file__).parent / name / filename).read_text(encoding="utf-8")


def apply_baseline(connection: Connection, name: str, filename: str = "baseline.sql") -> None:
    # sqlite3.executescript 会在执行前提交现有事务，因此实际库走逐条执行。
    sql = ""
    for line in snapshot(name, filename).splitlines(keepends=True):
        sql += line
        if sqlite3.complete_statement(sql):
            connection.exec_driver_sql(sql)
            sql = ""
    if sql.strip():
        raise ValueError("基线中存在未结束的 SQL 语句")
