"""4B 离线测试。替换底层 HTTP，验证用量、并发上下文、故障隔离和数据白名单。"""

import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from app import observability as obs
from app.chat.chat_service import ChatService
from app.llm import provider
from app.observability.usage import normalize_usage
from app.rag.processing import Processor

FULL = {"prompt_tokens": 1000, "completion_tokens": 200, "total_tokens": 1200,
        "prompt_tokens_details": {"cached_tokens": 300}, "completion_tokens_details": {"reasoning_tokens": 40}}
PRIVATE = "private-sentinel-428"


def job(tag):
    return dict(mode="qa", session_id="session-" + tag, run_id="run-" + tag,
                created_at="2026-01-01T00:00:00Z", started_at="2026-01-01T00:00:02Z")


def admit(sink, item):
    obs.admitted(sink, item["session_id"], item["run_id"], item["mode"], time.perf_counter_ns())


@pytest.mark.parametrize("raw,state,total", [
    (None, "missing", None), ({}, "missing", None), ("private", "invalid", None),
    ({"prompt_tokens": False}, "invalid", None), ({"total_tokens": "11"}, "invalid", None),
    ({"total_tokens": 4, "prompt_tokens": 7}, "conflict", None),
    ({"total_tokens": -1}, "invalid", None), ({"total_tokens": 11}, "partial", 11),
    ({"prompt_tokens": 5}, "partial", None), ({"completion_tokens": 4}, "partial", None),
    ({"prompt_tokens": 0, "completion_tokens": 0}, "complete", 0),
    (dict(FULL, total_tokens=1201), "conflict", None), (FULL, "complete", 1200),
])
def test_usage_shapes(raw, state, total):
    result = normalize_usage(raw)
    assert result["usage_state"] == state and result.get("total_tokens") == total


def test_usage_and_duplicate_observations():
    sink = obs.MemoryCollector()
    item = job(PRIVATE)
    admit(sink, item)
    with obs.execution(sink, item):
        for usage in [FULL] * 8 + [{"total_tokens": 123}]:
            with obs.observe("generation", "qa_answer"):
                obs.mark_usage(usage)
                obs.mark(status=PRIVATE, count=-1, error=PRIVATE, text=PRIVATE)
    rows = sink.snapshot()
    assert PRIVATE not in json.dumps(rows)
    assert rows[2]["cached_tokens"] == 300 and rows[2]["reasoning_tokens"] == 40
    assert rows[1]["wait_ms"] == 2000
    summary = obs.summarize(rows * 2)
    assert summary["model_calls"] == 9 and summary["known_tokens"] == 9723
    assert summary["known_input_tokens"] == 8000 and summary["known_output_tokens"] == 1600
    assert not summary["incomplete"]
    assert summary["io_coverage"] == 8/9 and summary["total_coverage"] == 1
    invalid = normalize_usage(dict(FULL, prompt_tokens_details={"cached_tokens": 1001}))
    assert invalid["invalid_detail"] and "cached_tokens" not in invalid and invalid["total_tokens"] == 1200


def test_http_and_message_validation(monkeypatch):
    settings = SimpleNamespace(keys=SimpleNamespace(unseal=lambda row: "fake-secret"))
    service = ChatService(None, None, settings, None)
    sink = obs.MemoryCollector()
    row = {"base_url": "https://api.example.com/v1", "model_name": PRIVATE}
    seen = []

    def fake(*args):
        seen.append(1)
        if len(seen) == 2:
            obs.mark(phase="sending")
            raise TimeoutError(PRIVATE)
        if len(seen) == 3:
            return 402, PRIVATE.encode()
        if len(seen) == 4:
            raise provider.ProviderError("blocked_address")
        return 200, json.dumps({"choices": [{"message": {"content": ""}}], "usage": FULL}).encode()

    monkeypatch.setattr(provider, "_request", fake)
    with obs.execution(sink, job("1")):
        for url, code in [(row["base_url"], "invalid_response"), (row["base_url"], "timeout"),
                          (row["base_url"], "insufficient_balance"), (row["base_url"], "blocked_address")]:
            with pytest.raises(provider.ProviderError, match=code):
                service.request_model(dict(row, base_url=url), [], 1024, purpose="qa_answer")
    _, first, second, third, last = sink.snapshot()
    assert first["status"] == "failed" and first["total_tokens"] == 1200
    assert second["usage_state"] == "missing" and second["phase"] == "sending"
    assert third["phase"] == "response" and last["phase"] == "preflight"
    assert len(seen) == 4 and sink.summary()["model_calls"] == 3
    assert sink.summary()["not_sent"] == 1 and sink.summary()["total_coverage"] == 1/3
    assert PRIVATE not in json.dumps(sink.snapshot())


def test_cancellation_and_thread_boundaries():
    sink = obs.MemoryCollector()

    async def scenario():
        started = asyncio.Event()
        release = asyncio.Event()

        async def task(tag):
            data = job(tag)
            admit(sink, data)
            with obs.execution(sink, data):
                with obs.observe("tool", "search_paper"):
                    if tag == "a":
                        started.set()
                        await release.wait()
                    await asyncio.to_thread(obs.mark, count=7)

        a = asyncio.create_task(task("a"))
        await started.wait()
        b = asyncio.create_task(task("b"))
        a.cancel()
        with pytest.raises(asyncio.CancelledError):
            await a
        await b
        with obs.observe("tool", "read_paper"):
            pass

    asyncio.run(scenario())
    rows = sink.snapshot()
    assert len(rows) == 6 and len({r["session"] for r in rows}) == 2
    by_id = {r["span_id"]: r for r in rows}
    for r in rows:
        if r["parent_id"]:
            assert by_id[r["parent_id"]]["trace_id"] == r["trace_id"]
    tools = [r for r in rows if r["kind"] == "tool"]
    assert {r["status"] for r in tools} == {"interrupted", "ok"}
    assert [r.get("count") for r in tools if r["status"] == "ok"] == [7]


def test_batch_observations_and_capacity():
    def post(url, json):
        if "input" in json:
            data = {"data": [{"index": i, "embedding": [1.0]} for i in range(len(json["input"]))]}
        else:
            data = {"results": [{"chunk_id": "c", "score": 0.9}]}
        return SimpleNamespace(json=lambda: data, raise_for_status=lambda: None)

    proc = Processor.__new__(Processor)
    proc.http = SimpleNamespace(post=post)
    proc.settings = SimpleNamespace(embedding_url="", reranker_url="")
    proc.model = PRIVATE
    sink = obs.MemoryCollector(capacity=4)
    with obs.execution(sink, job("a")):
        assert len(proc.embed([PRIVATE] * 33)) == 33
        assert len(proc.rerank(PRIVATE, [{"text": PRIVATE, "chunk_id": "c"}], 1)) == 1
    assert [r["batch_size"] for r in sink.snapshot() if r["kind"] == "batch"] == [32, 1, 1]
    assert sink.summary()["dropped"] == 0
    assert sink.summary()["total_coverage"] is None
