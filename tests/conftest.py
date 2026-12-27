"""工作台集成测试只使用随机端口的临时检索库，避免接触本机开发数据。"""

import os

import pytest

from app.db.postgres import prepare_retrieval
from tests.pg_fixture import temporary_postgres


@pytest.fixture(scope="session")
def paper_db():
    if os.getenv("PAPERLENS_TEST_POSTGRES") != "1":
        pytest.skip("论文链路需要 PAPERLENS_TEST_POSTGRES=1 和 Docker")
    with temporary_postgres() as engine:
        prepare_retrieval(engine)
        from app.db.graph_checkpoints import prepare_graph_checkpoints, run_async
        run_async(prepare_graph_checkpoints(engine.url))
        yield engine
