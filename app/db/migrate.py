"""默认检查或升级两套 SQLite。显式指定 --database retrieval 时仅处理独立 PostgreSQL 检索库。"""

import argparse
import sqlite3
from contextlib import nullcontext

from app.files.offline import Busy, exclusive
from pathlib import Path

from sqlalchemy.exc import SQLAlchemyError

from .engines import sqlite_engine
from .migrations import FILES, ROOT, SchemaError, inspect_file, prepare_locked


def retrieval(action: str) -> int:
    from .postgres import inspect_retrieval, prepare_retrieval, retrieval_engine

    engine = retrieval_engine()
    try:
        if action == "upgrade":
            state = prepare_retrieval(engine)
        else:
            with engine.connect() as conn:
                state = inspect_retrieval(conn)
        print(f"retrieval  {state}  {engine.url.host}:{engine.url.port}/{engine.url.database}")
        return 0
    finally:
        engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["status", "upgrade"])
    parser.add_argument("--database", choices=["sqlite", "retrieval"], default="sqlite")
    parser.add_argument("--data-dir", type=Path, help="包含两个 SQLite 文件的目录")
    args = parser.parse_args(argv)
    if args.database == "retrieval" and args.data_dir is not None:
        parser.error("--data-dir 仅用于 SQLite")
    try:
        if args.database == "retrieval":
            guard = exclusive(ROOT / "data" / FILES["agent"]) if args.action == "upgrade" else nullcontext()
            with guard:
                return retrieval(args.action)
        paths = {name: (args.data_dir or ROOT / "data") / filename for name, filename in FILES.items()}
        for name, path in paths.items():
            state = inspect_file(path, name, check_data=True, upgrading=args.action == "upgrade")
            print(f"{name}  {state}  {path}")
        if args.action == "upgrade":
            with exclusive(paths["agent"]):
                # 第一次预检只读，不在不兼容的旧目录创建文件。持锁后重新核对两个库。
                for name, path in paths.items():
                    inspect_file(path, name, check_data=True, upgrading=True)
                for name, path in paths.items():
                    engine = sqlite_engine(path)
                    try:
                        print(f"{name}  -> {prepare_locked(engine, path, name)}")
                    finally:
                        engine.dispose()
    except (Busy, SchemaError, sqlite3.Error, SQLAlchemyError, OSError) as error:
        print(f"数据库检查或迁移失败。{error}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
