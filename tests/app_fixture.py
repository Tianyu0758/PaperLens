"""只在临时测试目录执行 Alembic 初始化，应用本身保持普通启动时的版本检查。"""

from pathlib import Path

from app.db.migrations import prepare
from app.main import create_app


def initialized_app(db_path: Path, **options):
    app = create_app(db_path, **options)
    for db in (app.state.auth.database, app.state.rag.service.store.db):
        if not db.path.exists():
            prepare(db.engine, db.path, db.name)
    return app
