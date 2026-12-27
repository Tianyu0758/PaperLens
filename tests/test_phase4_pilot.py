"""检查试测的判定条件，确保错引、虚构数值和改错页无法被正常交付掩盖。"""

from copy import deepcopy
from io import BytesIO
import json

import pytest
from pypdf import PdfReader

from tests.phase4_pilot import check_edit, qa_checks, run
from tests.phase4_deepseek import MAX_CALLS, LIMIT, RESERVE, Probe, cache_counts, retry_budget, save_local
from tests.phase4_deepseek import REPEAT_HINT, TOOL_CHARS
from tests.agent_fixtures import tool
from tests.pilot_fixtures import CASES, PAPER, PAPER_HASH, paper_pdf, reply, synthetic_pdf
from tests.test_chat import CONFIG
from app.llm import provider
from app.llm.provider import ProviderError


def test_materials(tmp_path):
    raw = synthetic_pdf()
    text = PdfReader(BytesIO(raw)).pages[0].extract_text()
    assert "80%" in text and "85%" in text and "p-value" not in text and "5 percentage points" not in text
    other = tmp_path / "1912.01214v1.pdf"
    other.write_bytes(raw)
    with pytest.raises(ValueError, match="版本"):
        paper_pdf(other)


def test_both_facts_can_share_a_citation():
    answer = "使用了 Multi-UN 与 Europarl [2]。"
    assert qa_checks("Q1", answer, {2: "Europarl and MultiUN"})["cited_numbers"] == [2]
    # 来源列表含有正确答案，但用户实际点开的 [2] 只能证明第一项。
    with pytest.raises(ValueError, match="正文所引"):
        qa_checks("Q1", answer, {1: "Europarl and MultiUN", 2: "Europarl"})


@pytest.mark.parametrize("answer", [
    "用了 Europarl [1]。", "使用了 Europarl 与 MultiUN。", "使用了 Europarl 与 MultiUN [2]。",
])
def test_missing_fact_or_reference(answer):
    with pytest.raises(ValueError):
        qa_checks("Q1", answer, {1: "Europarl and MultiUN"})


@pytest.mark.parametrize("wrong", ["提升 5%", "提升 15 个百分点", "提升 5 个百分点，p=0.03",
                                   "提升 5 个百分点，p 值为 0.03", "提升 5 个百分点，p < 0.05"])
def test_incorrect_units_or_invented_significance(wrong):
    with pytest.raises(ValueError):
        qa_checks("Q2", f"{wrong} [1]。无法判断显著性，无法给出具体的检验结果。", {1: "80% to 85%"})


def test_revision_keeps_old_content():
    old = {"slides": [{"title": title} for title in ("研究问题", "研究方法", "实验结果", "研究局限")],
           "revision": 1, "parent_artifact_id": None}
    new = dict(deepcopy(old), revision=2, parent_artifact_id="plan-1")
    new["slides"][1]["title"] = "实验设计"
    check_edit(old, new, "plan-1")
    assert old["slides"][1]["title"] == "研究方法"
    for key in ("title", "evidence_ids"):
        changed = deepcopy(new)
        changed["slides"][2][key] = "意外改动"
        with pytest.raises(ValueError, match="其他字段"):
            check_edit(old, changed, "plan-1")
    with pytest.raises(ValueError, match="版本链"):
        check_edit(old, new, "plan-0")


def simulate(probe, **changes):
    body = {"model":"deepseek-flash", "thinking":{"type":"disabled"}, "max_tokens":3000,
            "messages":[{"role":"user", "content":CASES["Q1"][0]}],
            "tools":[{"function":{"name":k}} for k in ("search_paper", "execute_python")]}
    return probe.request("api.deepseek.com", 443, "/chat/completions", CONFIG["api_key"], dict(body, **changes))


def fake_response(message, usage=None):
    return 200, json.dumps({"choices":[{"message":message}], "usage":usage}).encode()


def test_limit_and_read_only_tools():
    def fake(host, port, path, key, payload):
        assert key == "test-credential"
        assert [t["function"]["name"] for t in payload["tools"]] == ["search_paper"]
        return fake_response({"content":"ok"}, {"prompt_tokens":1000, "completion_tokens":100})
    probe = Probe("test-credential", fake)
    for _ in range(MAX_CALLS):
        simulate(probe)
    assert MAX_CALLS * RESERVE <= LIMIT
    assert probe.calls[0]["peak_uncached_cny"] == .0028
    with pytest.raises(ProviderError):
        simulate(probe)
    assert len(probe.calls) == MAX_CALLS


def test_cache_counts():
    usage = {"input_tokens":100}
    assert cache_counts({}, usage) == {}
    assert cache_counts({"prompt_cache_miss_tokens":40}, usage) == {
        "cached_tokens":60, "uncached_tokens":40}
    assert cache_counts({"prompt_cache_hit_tokens":0}, usage)["uncached_tokens"] == 100
    for raw in ({"prompt_cache_hit_tokens":-1}, {"prompt_cache_hit_tokens":True},
                {"prompt_cache_hit_tokens":10, "prompt_cache_miss_tokens":80}):
        with pytest.raises(ValueError):
            cache_counts(raw, usage)
    with pytest.raises(ValueError):
        cache_counts({"prompt_cache_hit_tokens":35}, dict(usage, cached_tokens=30))


def test_retry_budget_and_call_limit(tmp_path):
    prior = dict(case="Q1", paper_sha256=PAPER_HASH, model="deepseek-flash", status="failed",
                 run_id="first", error="已到单题请求上限或预算不足",
                 requests=[dict(usage_state="complete", input_tokens=1000, output_tokens=100,
                                total_tokens=1100)]*4)
    path = save_local(prior, tmp_path)
    previous, cost = retry_budget(tmp_path)
    assert previous == "first" and cost == 11200
    def fake(*args):
        return fake_response({"content":"ok"}, {"prompt_tokens":1000, "completion_tokens":100})
    probe = Probe("test-credential", fake, retry_of=previous, prior_cost=cost)
    for _ in range(8):
        simulate(probe)
    with pytest.raises(ProviderError):
        simulate(probe)
    assert len(probe.calls) == 8
    low = Probe("test-credential", fake, retry_of=previous, prior_cost=LIMIT-RESERVE+1)
    with pytest.raises(ProviderError):
        simulate(low)
    assert not low.calls
    for change in ({"status":"pending_review"}, {"retry_of":"first"}, {"requests":[{}]*4}):
        path.write_text(json.dumps(dict(prior, **change)), encoding="utf8")
        with pytest.raises(ValueError):
            retry_budget(tmp_path)


def test_bounded_context_keeps_evidence_and_ids():
    def fake(host, port, path, key, outbound):
        assert outbound.get("tool_choice") == "none"
        msgs = outbound["messages"]
        assert [m["tool_call_id"] for m in msgs[1:]] == ["a", "b"]
        assert json.loads(msgs[1]["content"])["results"] == [first]
        assert not json.loads(msgs[2]["content"])["ok"]
        return fake_response({"content":"ok"}, {"prompt_tokens":80, "completion_tokens":10})
    probe = Probe("test-credential", fake, bounded=True)
    first = {"number":3, "text":"a"*15000}
    body = json.dumps({"ok":True, "results":[first, {"number":5, "text":"b"*6000}]})
    msgs = [{"role":"user","content":CASES["Q1"][0]},
            {"role":"tool", "tool_call_id":"a", "content":body},
            {"role":"tool", "tool_call_id":"b", "content":body}]
    simulate(probe, messages=msgs)
    call = probe.calls[0]
    assert call["tool_chars"] > TOOL_CHARS >= call["sent_tool_chars"]
    assert call["finish_reasons"] == ["tool_size"] and msgs[1]["content"] == body
    with pytest.raises(ProviderError):
        simulate(probe, messages=msgs+[{"role":"user", "content":REPEAT_HINT+"其他内容"}])


@pytest.mark.anyio
@pytest.mark.skipif(not PAPER.is_file(), reason="需要本地 1912.01214v1.pdf")
async def test_stop_or_finish_after_reading(anyio_backend, paper_db, tmp_path, monkeypatch):
    """在同一论文上回放四个工具步骤，第二次读取重复，检查提醒的来源及收尾处理。"""
    monkeypatch.setenv("PAPERLENS_QA_QUEUE","local")
    monkeypatch.setenv("PAPERLENS_RAG_QUEUE","local")
    monkeypatch.setattr(provider, "_resolve", lambda *_: pytest.fail("模型测试禁止联网"))

    def fake(host, port, path, key, payload):
        history = [json.loads(m["content"]) for m in payload["messages"] if m["role"] == "tool"]
        if not history:
            message = tool("inspect_paper")
        elif len(history) == 1:
            message = tool("search_paper", question="Europarl MultiUN public datasets", top_k=2)
        elif len(history) < 4:
            message = tool("read_paper", chunk_id=history[1]["results"][0]["chunk_id"], limit=500)
        else:
            assert payload["tool_choice"] == "none"
            message = {"content":"论文使用了 Europarl 和 MultiUN [1]。"}
        return fake_response(message, {"prompt_tokens":100,"completion_tokens":10})

    for bounded in (False, True):
        probe = Probe("local-dummy", fake, retry_of="first", bounded=bounded)
        report = await run(tmp_path / str(bounded), ["Q1"], paper_pdf(PAPER), q1_probe=probe)
        assert report["tools"] == ["inspect_paper", "search_paper", "read_paper", "read_paper"]
        if bounded:
            assert report["status"] == "pending_review" and len(probe.calls) == 5
            assert probe.calls[-1]["finish_reasons"] == ["repeat_hint"]
            qa_checks("Q1", report["answer"], {r["number"]: r["text"] for r in report["sources"]})
        else:
            assert len(probe.calls) == 4 and report["error"] == "单题消息出现额外用户输入"


@pytest.mark.parametrize("changes", [
    {"model":"deepseek-v4-pro"}, {"max_tokens":3001}, {"messages":[{"role":"user","content":"其它问题"}]},
    {"messages":[{"role":"user","content":CASES["Q1"][0]}, {"role":"tool","content":"x"*20001}]},
])
def test_reject_before_sending(changes):
    probe = Probe("test-credential", lambda *args: pytest.fail("不应发出请求"))
    with pytest.raises(ProviderError):
        simulate(probe, **changes)
    assert not probe.calls


@pytest.mark.parametrize("response", [
    (402, b"error"), (200, b"invalid"), fake_response({"content":"ok"}),
    fake_response({"content":"ok"}, {"prompt_tokens":10, "completion_tokens":3, "total_tokens":12}),
    fake_response({"tool_calls":[{"function":{"name":"execute_python"}}]},
                  {"prompt_tokens":10, "completion_tokens":3}),
])
def test_stop_after_unusable_response(response):
    probe = Probe("test-credential", lambda *args: response)
    if response[0] != 200:
        assert simulate(probe) == (402, b"")
    else:
        with pytest.raises(ProviderError):
            simulate(probe)
    with pytest.raises(ProviderError):
        simulate(probe)
    assert probe.stop_reason and len(probe.calls) == 1


@pytest.mark.anyio
@pytest.mark.skipif(not PAPER.is_file(), reason="需要本地 1912.01214v1.pdf")
async def test_q1_probe_offline(anyio_backend, paper_db, tmp_path, monkeypatch):
    """从 HTTP 返回到本地复核报告，模拟计费信息，禁止接触网络和真实凭证。"""
    monkeypatch.setenv("PAPERLENS_QA_QUEUE", "local")
    monkeypatch.setenv("PAPERLENS_RAG_QUEUE", "local")
    monkeypatch.setattr(provider, "_resolve", lambda *_: pytest.fail("测试禁止对外请求"))

    def fake(host, port, path, key, payload):
        assert key == "local-dummy"
        assert {t["function"]["name"] for t in payload["tools"]} == {
            "search_paper", "inspect_paper", "read_paper"}
        return fake_response(reply("Q1", 1, payload), {"prompt_tokens":100, "completion_tokens":20,
                             "prompt_cache_hit_tokens":60,"prompt_cache_miss_tokens":40})

    probe = Probe("local-dummy", fake)
    report = await run(tmp_path, ["Q1"], paper_pdf(PAPER), q1_probe=probe)
    assert report["status"] == "pending_review" and len(report["requests"]) == 2
    assert report["tools"] == ["search_paper"] and "local-dummy" not in json.dumps(report)
    assert report["requests"][0]["cached_tokens"] == 60 and report["failed_tools"] == []
    path = save_local(report, tmp_path / "reports")
    assert save_local(report, tmp_path / "reports") != path
    assert json.loads(path.read_text(encoding="utf-8")) == report
    qa_checks("Q1", report["answer"], {r["number"]: r["text"] for r in report["sources"]})


@pytest.fixture
def anyio_backend():
    return "asyncio"
