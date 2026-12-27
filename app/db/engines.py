"""每个 SQLite 文件独立创建同步引擎，写事务沿用原有的提前获取写锁策略。"""

from pathlib import Path

from sqlalchemy import Engine, URL, create_engine, event
from sqlalchemy.pool import NullPool


def sqlite_engine(path: Path) -> Engine:
    # URL.create 保留中文、空格和特殊字符。回收站会 ATTACH 另一个库，关闭后不复用物理连接。
    engine = create_engine(
        URL.create("sqlite+pysqlite", database=str(path.resolve())),
        poolclass=NullPool,
        connect_args={"timeout": 5},
        hide_parameters=True,
    )

    @event.listens_for(engine, "connect")
    def configure(connection, _record):
        connection.isolation_level = None
        connection.execute("PRAGMA foreign_keys=ON")

    @event.listens_for(engine, "begin")
    def begin(connection):
        options = connection.get_execution_options()
        # 仅离线迁移时允许替换被引用的 runs，业务连接始终开启外键。NullPool 结束即销毁连接。
        if options.get("rebuild_runs"):
            connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
        write = options.get("immediate", False)
        connection.exec_driver_sql("BEGIN IMMEDIATE" if write else "BEGIN")

    return engine
