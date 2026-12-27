"""验证图在真实 LangGraph 调度下的分支、并发隔离和失败停止。"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.tasks import execution_graph as graph
from app.llm.provider import ProviderError


def test_graph_concurrent_branches(monkeypatch):
    def save(store,job,path,decision):
        job["plan_version"] = 1
        assert path == "qa"

    monkeypatch.setattr(graph.plans, "start", save)
    class Service:
        def _step(self,*args):
            pass

        async def context(self,job):
            return [job["run_id"]]

        async def retrieve_qa(self,job,history):
            await asyncio.sleep(0)
            assert history == [job["run_id"]]
            return ([],[]) if job["run_id"]=="empty" else ([job["run_id"]], [])

        async def compose_qa(self,job,history,hits,coverage):
            assert hits==history
            return "private-answer-"+hits[0], []

    Service.store = None
    monkeypatch.setattr(graph.plans,"advance",lambda *args,**kwargs:None)

    async def run(rid):
        flow = graph.RunFlow(Service(), {"mode":"qa","run_id":rid,"question":"secret"})
        states = []
        async for step in graph.RUN_GRAPH.astream({"next":"route"}, context=flow, stream_mode="updates"):
            states.append(step)
        assert "secret" not in str(states) and "private-answer" not in str(states)
        nodes = [next(iter(step)) for step in states]
        assert nodes == ["route","plan","context","retrieve", "missing" if rid=="empty" else "compose","deliver"]
        return flow.result[0]

    async def scenario():
        return await asyncio.gather(run("one"),run("empty"),run("two"))

    a,b,c = asyncio.run(scenario())
    assert a=="private-answer-one" and "没有检索到" in b and c=="private-answer-two"


def test_route_failure_is_not_retried(monkeypatch):
    failure = AsyncMock(side_effect=ProviderError("unknown_call"))
    monkeypatch.setattr(graph, "route", failure)
    service = SimpleNamespace(_step=lambda *args:None)
    with pytest.raises(ProviderError, match="unknown_call"):
        asyncio.run(graph.execute(service, {"mode":"agent","route_source":"model","run_id":"r"}))
    failure.assert_awaited_once()


def test_cancel_during_retrieval_does_not_generate(monkeypatch):
    """等待检索时取消，不能继续生成或交付。"""
    monkeypatch.setattr(graph.plans, "start", lambda *args:None)

    async def scenario():
        entered, stopped = asyncio.Event(), asyncio.Event()

        async def retrieve(*args):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        service = SimpleNamespace(store=None, _step=lambda *args:None, context=AsyncMock(return_value=[]),
                                  retrieve_qa=retrieve, compose_qa=AsyncMock())
        task = asyncio.create_task(graph.execute(service, {"mode":"qa","run_id":"cancel"}))
        await asyncio.wait_for(entered.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert stopped.is_set()
        service.compose_qa.assert_not_called()

    asyncio.run(scenario())


@pytest.mark.parametrize("child,limit", [(False,28),(True,18)])
def test_graph_recursion_does_not_reset_turn_budget(child,limit):
    from app.agents.react_graph import execute
    from tests.agent_fixtures import tool
    requests = []

    async def model(*args, **kwargs):
        requests.append(1)
        return tool("inspect_paper")["tool_calls"]

    agent = SimpleNamespace(job={}, model_count=0, tool_count=0, stage=AsyncMock(),
                            model=model, perform=AsyncMock(return_value={"ok":True}),
                            presentations=SimpleNamespace(allowed_tools=set, clarification=None))
    with pytest.raises(ProviderError, match="agent_limit"):
        asyncio.run(execute(agent, [], "parent" if child else None, False))
    assert len(requests) == agent.perform.await_count == limit
