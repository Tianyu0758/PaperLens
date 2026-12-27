"""离线运行合成汇报，展示阶段调整和调用指标。无云端客户端，不读取模型凭据。"""
import argparse
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from app import observability as obs
from app.db.postgres import prepare_retrieval
from app.llm import provider
from tests.agent_fixtures import DemoModel, tool
from tests.app_fixture import initialized_app
from tests.langfuse_4c import wire
from tests.pg_fixture import temporary_postgres
from tests.test_chat import setup, send, done
from tests.test_papers import browser
from tests.test_semantic_routing import proposed


async def sample(path):
    sink = obs.MemoryCollector()
    app = initialized_app(path, observations=sink)
    model = DemoModel(outline=True)
    misses = 0
    original = app.state.chat.rag.for_task

    async def search(*args, **kwargs):
        nonlocal misses
        if len(args)>2 and misses<2:
            misses += 1
            return {"results":[], "warnings":[]}
        return await original(*args, **kwargs)

    def respond(url, key, payload):
        if "AgentDecision" in payload["messages"][0]["content"]:
            decision = dict(proposed(), action="start", target_task_id=None)
            return {"content":json.dumps(decision)}
        names = {t["function"]["name"] for t in payload.get("tools", [])}
        if "search_library" in names:
            if "inspect_paper" in names:
                return tool("inspect_paper")
            if misses < 2:
                return tool("search_paper", question=f"missing{misses}")
        return model(url,key,payload)

    with patch.object(provider,"post_message",respond), patch.object(app.state.chat.rag,"for_task",search):
        async with app.router.lifespan_context(app), browser(app) as client:
            _, _, chat, data = await setup(client)
            data.pop("mode",None)
            data["question"] = "先查证方法，再制作组会大纲"
            result = await done(client,await send(client,chat,data))
            await asyncio.gather(*list(app.state.chat.tasks))
    if result["plan"]["version"] != 2 or sink.summary()["incomplete"]:
        raise ValueError("合成任务没有完整记录重规划")
    rows = sink.snapshot()
    return obs.format_tree(rows), sink.summary(), wire._payload(rows, {}, preview=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="将 OTLP JSON 保存为新文件")
    args = parser.parse_args()
    with TemporaryDirectory() as root, temporary_postgres() as engine:
        prepare_retrieval(engine)
        tree, metrics, payload = asyncio.run(sample(Path(root)/"agent.sqlite3"))
    print(tree)
    print(json.dumps(metrics, indent=2))
    if args.output:
        with args.output.open("x", encoding="utf-8") as stream:
            json.dump(payload,stream,indent=2)


if __name__ == "__main__":
    main()
