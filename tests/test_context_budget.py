"""分段摘要、调用预留、证据缺口和工具定义的离线边界测试。"""
import asyncio
import json
from types import SimpleNamespace

import pytest

from app.chat.chat_service import ChatService
from app.agents.stage_context import check_request, excerpts, optional_gap
from app.llm.provider import ProviderError
from app.routing.worker import validate
from tests.test_semantic_routing import proposed


def scenario(route_calls=1, fail_at=0):
    saved, requests = [], []
    service = ChatService(SimpleNamespace(summarize=lambda *args: saved.append(args)),None,None,None)
    service._step = lambda *args: None
    answer = "内容"*15000 + "不要生成 HTML"
    job = dict(question="解释 Encoder",mode="agent",route_calls=route_calls,
               sources=SimpleNamespace(history=lambda: ("",0,[(1,"问题",answer),(2,"近","答")])))
    async def fake(job, messages, maximum, **kwargs):
        requests.append((job["qa_step"], json.loads(messages[1]["content"])))
        if len(requests)==fail_at:
            raise ProviderError("network_error")
        return "摘要"+str(len(requests))
    service.model = fake
    return service,job,requests,saved,answer


def test_long_turn_retains_tail_and_commits_once():
    service,job,calls,saved,answer = scenario()
    history = asyncio.run(service.context(job))
    assert len(calls)==4 and len({k for k,_ in calls})==4
    assert all(len(data[1]["内容"])<=12000 for _,data in calls)
    assert "".join(data[1]["内容"] for _,data in calls[1:])==answer
    assert calls[-1][1][0]=="摘要3" and len(saved)==1
    assert saved[0][1:] == (0,1,"摘要4")
    assert [m["content"] for m in history[-2:]]==["近","答"]
    assert job["summary_calls"]==4


@pytest.mark.parametrize("used,fail,expected", [(0,3,"network_error"),(46,0,"context_budget")])
def test_abort_before_commit(used,fail,expected):
    service,job,calls,saved,_ = scenario(used,fail)
    with pytest.raises(ProviderError,match=expected):
        asyncio.run(service.context(job))
    assert not saved and len(calls)==fail


def test_context_includes_tool_schema_and_output_reserve():
    check_request(["x"*300000],[],1000)
    with pytest.raises(ProviderError,match="context_budget"):
        check_request(["x"*300000],["x"*18000],1000)
    with pytest.raises(ProviderError,match="context_budget"):
        check_request(["x"*300000],[],8192)


def test_mandatory_evidence_cannot_be_removed():
    job = {"question":"必须包含作者自述的局限性", "stage_evidence":{"evidence":{}}}
    assert not optional_gap(job,"作者自述的局限性")
    assert not optional_gap(job,"研究方法")
    proposal = dict(proposed(), action="start",target_task_id=None)
    with pytest.raises(ValueError):
        validate(json.dumps(proposal),dict(input=job["question"],new_delivery="outline",focus=None))


def test_compare_keeps_each_paper_and_tail():
    rows = [dict(evidence_id=str(i),paper_ref=p,chunk_id=str(i),text="实验"*400+"差异不显著")
            for i,p in enumerate(["A","A","A","B","C","D"])]
    hits = excerpts(rows, compare=True)
    assert [r["paper_ref"] for r in hits] == ["A","B","C","D"]
    assert all(len(r["text"])<=400 and r["text"].endswith("差异不显著") for r in hits)
