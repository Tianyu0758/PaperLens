"""双轮合成会话。临时目录、临时 pgvector、模拟服务商。生成结束即关闭数据库，工作台无云端出口。"""

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from app.db.postgres import prepare_retrieval
from app.llm import provider
from app.observability import MemoryCollector
from tests.app_fixture import initialized_app
from tests.load_worker import scripted
from tests.pg_fixture import temporary_postgres
from tests.test_chat import done, send, setup
from tests.test_papers import browser


def _fake_provider(host, port, path, key, payload):
    # 固定用量便于从云端核对。模拟模型不按 Token 计费。
    return 200, json.dumps({
        "choices": [{"message": scripted(payload)}],
        "usage": {"prompt_tokens": 17, "completion_tokens": 4, "total_tokens": 21},
    }).encode()


async def _session(db_path, sink):
    app = initialized_app(db_path, observations=sink)
    async with app.router.lifespan_context(app), browser(app) as client:
        _, _, chat, data = await setup(client)
        for mode, question in [("agent", "只要大纲"), ("qa", "cedar growth")]:
            request = dict(data, request_id="sample-" + mode, mode=mode, question=question)
            result = await done(client, await send(client, chat, request))
            await asyncio.gather(*list(app.state.chat.tasks))
            if mode == "agent" and len(result["result"]["artifact_ids"]) != 2:
                raise ValueError("大纲未交付")
            if mode == "qa" and not result["result"]["citations"]:
                raise ValueError("问答缺少引用")


def collect():
    sink = MemoryCollector(capacity=64)
    with TemporaryDirectory(prefix="paperlens-4c-") as root, temporary_postgres() as engine:
        prepare_retrieval(engine)
        with patch.object(provider, "_request", _fake_provider):
            asyncio.run(_session(Path(root) / "agent.sqlite3", sink))
    if sink.summary()["incomplete"]:
        raise ValueError("观测不完整")
    # 保留 4C 的历史上传范围。此固定双轮样本只有两个直达路由和两个计划创建叶节点。
    rows = [r for r in sink.snapshot() if (r["kind"], r["name"]) not in
            {("routing","direct"), ("plan","create")}]
    # 合成大纲必须通过本地检查。检查计数仅供本机断言，不扩展云端字段白名单。
    for row in rows:
        if (row["kind"], row["name"]) == ("presentation", "save"):
            issues = row.pop("issues", None)
            if type(issues) is not int or issues != 0:
                raise ValueError("合成大纲的本地检查未通过")
    return rows
