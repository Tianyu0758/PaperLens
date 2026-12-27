"""3D-5 专用独立进程。只替换模型和向量网络出口，按调度 ID 记录耗时与次数，不写提示词。"""

import asyncio
import json
import sys
import threading
import time
from contextvars import ContextVar
from pathlib import Path

from app.accounts.auth import stamp, utcnow
from app.agents import agent
from app.llm import provider
from app.main import create_app
from app.rag.chunking import CharacterCodec
from app.rag.settings import RagSettings
from app.tasks import rag_worker, worker
from tests.agent_fixtures import DemoModel, tool

SETTINGS = RagSettings(embedding_url="http://127.0.0.1:1", embedding_model="fixture")
current = ContextVar("dispatch")
codec = CharacterCodec()


def units(value):
    return len(codec.encode(json.dumps(value, ensure_ascii=False, separators=(",", ":"))))


def scripted(payload):
    """四条固定轨迹，分别验证重复提醒、混合补查、主子共享与不同检索词。"""
    messages = payload["messages"]
    if payload.get("response_format") or len(payload.get("tools", [])) == 5:
        return DemoModel(outline=True)("", "", payload)
    if not payload.get("tools"):
        return {"content":"cedar growth [1]"}
    kind = messages[1]["content"]
    previous = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
    if not previous:
        return tool("search_paper", question="cedar")
    assert all(item["ok"] for item in previous)
    if kind == "只要大纲":
        return DemoModel(outline=True)("", "", payload)
    if kind == "repeat":
        if len(previous) == 1:
            return tool("search_paper", question="cedar", top_k=5)
        if len(previous) == 2:
            assert "没有新增证据" in messages[-1]["content"]
            return tool("read_paper", chunk_id=previous[0]["results"][0]["chunk_id"])
    elif len(previous) == 1:
        second = tool("search_paper", question="growth")
        if kind == "extend":
            second["tool_calls"] = tool("search_paper", question="cedar")["tool_calls"] + second["tool_calls"]
        return second
    return {"content":"cedar growth [1]"}


def main(root, role):
    assert role in ("chat", "rag") and (root/"load-test").exists()
    app = create_app(root/"agent.sqlite3", qa_queue=True, rag_queue=True, rag_settings=SETTINGS)
    chat = app.state.chat
    lock = threading.Lock()

    def record(event, **values):
        data = {"event":event, "id":current.get(), **values}
        with lock, (root/(role+".jsonl")).open("a", encoding="utf-8") as log:
            log.write(json.dumps(data)+"\n")

    cls = worker.Worker if role == "chat" else rag_worker.RagWorker
    handle = cls.handle

    async def traced(self, sid, data):
        token = current.set(data.get("dispatch_id"))
        try:
            await handle(self, sid, data)
        finally:
            current.reset(token)

    cls.handle = traced
    queue = chat.store.queue if role == "chat" else chat.rag.service.store.queue
    claim = queue.claim

    def claimed(*args):
        lease = claim(*args)
        if lease:
            record("start", at=stamp(utcnow()))
        return lease

    queue.claim = claimed

    def simulate(url, key, payload):
        assert key == "only-a-test-key"
        time.sleep(.06)
        reply = scripted(payload)
        record("model", prompt=units(payload), completion=units(reply))
        return reply

    def embed(texts):
        start = time.perf_counter_ns()
        time.sleep(.04)
        if role == "chat":
            assert len(texts) == 1
            # 只记录固定测试词的序号。同一账号下不同任务使用相同输入时可据此判断重算。
            label = ["cedar", "growth", "cedar growth"].index(texts[0])
            record("vector", key=label, begin=start, end=time.perf_counter_ns())
        return [[1., 0.] for _ in texts]

    provider.post_message = simulate
    chat.rag.service.processor.embed = embed

    class TestCache(agent.ToolReads):
        def __init__(self):
            super().__init__()
            self.enabled = not (root/"cache-off").exists()

        def put(self, key, result):
            if self.enabled:
                super().put(key, result)

        def get(self, key):
            return super().get(key) if self.enabled else None

    agent.ToolReads = TestCache
    original = agent.ResearchAgent.paper_read

    async def read(self, name, args, trace):
        started = time.perf_counter()
        data = await original(self, name, args, trace)
        record("read", hit=trace["hit"], ms=round((time.perf_counter()-started)*1000, 3), tool=name)
        return data

    agent.ResearchAgent.paper_read = read
    for method in ("search", "inspect", "read"):
        target = getattr(chat.rag.service, method)

        def count(*args, func=target, name=method, **kwargs):
            record("backend", method=name)
            return func(*args, **kwargs)

        setattr(chat.rag.service, method, count)
    if role == "chat":
        from app.db.graph_checkpoints import run_async
        run_async(worker.serve(chat))
    else:
        asyncio.run(rag_worker.serve(chat))


if __name__ == "__main__":
    main(Path(sys.argv[1]), sys.argv[2])
