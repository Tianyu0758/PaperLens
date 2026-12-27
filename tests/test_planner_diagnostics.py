"""验证模型异常的脱敏分类，以及规划助手仅在持有真实上游证据时省略重复查证。"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.chat.chat_service import ChatService
from app.agents.react_graph import execute
from app.llm import provider


@pytest.mark.parametrize("host,purpose,disabled", [
    ("api.deepseek.com","planner_loop",True),
    ("api.deepseek.com","plan_json",True),
    ("api.deepseek.com","plan_repair",True),
    ("api.deepseek.com","qa_answer",False),
    ("api.deepseek.com.example.org","plan_json",False),
])
def test_flash_payload(monkeypatch,host,purpose,disabled):
    service = object.__new__(ChatService)
    service.configs = SimpleNamespace(keys=SimpleNamespace(unseal=lambda _: "fake-key"))
    sent = {}
    def capture(url,key,payload):
        sent.update(payload)
        return {"content":"done"}
    monkeypatch.setattr(provider,"post_message",capture)
    service.request_model({"base_url":"https://"+host,"model_name":"deepseek-flash"},[],8192,purpose=purpose)
    assert sent.get("thinking") == ({"type":"disabled"} if disabled else None)


@pytest.mark.parametrize("body,reason", [
    (b'{"choices":[{"finish_reason":"length","message":{"content":"secret"}}]}', "output_limit"),
    (b'secret', "response_format"),
    (b'x' * (provider.MAX_RESPONSE+1), "response_size"),
])
def test_response_reason(monkeypatch, body, reason):
    monkeypatch.setattr(provider, "_request", lambda *args: (200,body))
    with pytest.raises(provider.ProviderError) as error:
        provider.post_message("https://api.example.com", "test", {})
    assert str(error.value) == "invalid_response"
    assert error.value.diagnostic == reason


@pytest.mark.parametrize("present",[True,False])
def test_inherited_evidence(present):
    agent = SimpleNamespace(job={"stage_evidence":{"evidence":{"hits":[{"evidence_id":"ev1"}]}}},
                            evidence={"ev1":object()} if present else {}, model_count=0, tool_count=0,
                            model=AsyncMock(return_value="draft"), perform=AsyncMock(),
                            presentations=SimpleNamespace(allowed_tools=set, clarification=None))
    if present:
        assert asyncio.run(execute(agent, [], "parent", False))=="draft"
        assert agent.model.await_count==1
        assert agent.model.await_args.kwargs["maximum"] == 8192
    else:
        with pytest.raises(provider.ProviderError, match="agent_incomplete"):
            asyncio.run(execute(agent, [], "parent", False))
    agent.perform.assert_not_called()
