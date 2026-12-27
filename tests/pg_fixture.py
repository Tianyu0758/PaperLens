"""在随机本机端口运行一次性 PostgreSQL，测试完成后关闭自建容器，不读取开发库密码。"""

import os
import secrets
import subprocess
import time
from contextlib import contextmanager
from unittest.mock import patch

import sqlalchemy as sa

from app.db.postgres import retrieval_engine


def _docker(*args, env=None, timeout=40):
    return subprocess.run(["docker", *args], env=env, timeout=timeout, check=True,
                          capture_output=True, text=True, encoding="utf-8", errors="replace").stdout.strip()


@contextmanager
def temporary_postgres(*, with_id=False):
    password = secrets.token_urlsafe(32)
    container = _docker(
        "run", "--rm", "-d", "-p", "127.0.0.1::5432", "-e", "POSTGRES_USER=paperlens",
        "-e", "POSTGRES_DB=paperlens", "-e", "POSTGRES_PASSWORD", "pgvector/pgvector:pg17",
        env={**os.environ, "POSTGRES_PASSWORD": password}, timeout=600,
    )
    try:
        port = _docker("port", container, "5432/tcp").split(":")[-1]
        with patch.dict(os.environ, PAPERLENS_PG_PORT=port, PAPERLENS_PG_PASSWORD=password):
            engine = retrieval_engine()
            try:
                for _ in range(80):
                    try:
                        with engine.connect() as conn:
                            conn.exec_driver_sql("SELECT 1")
                        break
                    except sa.exc.OperationalError:
                        time.sleep(.25)
                else:
                    raise RuntimeError("测试容器未就绪")
                yield (engine, container) if with_id else engine
            finally:
                engine.dispose()
    finally:
        _docker("stop", "--time", "5", container)
