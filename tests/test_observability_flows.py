"""用隔离数据库和合成论文验证 4B 的实际调用树。仅替换服务商 HTTP 或模型替身。"""

import asyncio
import json
from collections import Counter

import pytest

from app import observability as obs
from app.llm import provider
from tests.agent_fixtures import tool
from tests.app_fixture import initialized_app
from tests.load_worker import scripted
from tests.test_chat import CONFIG, ROOT, setup, send, done
from tests.test_papers import browser, pdf, register, upload

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("paper_db")]


@pytest.fixture
def anyio_backend():
    return "asyncio"


def check_tree(rows):
    parents = {r["span_id"]: r for r in rows}
    assert len(parents) == len(rows)
    for row in rows:
        assert row["duration_ns"] >= 0
        if row["parent_id"] is None:
            assert row["kind"] == "admission"
        else:
            parent = parents[row["parent_id"]]
            assert parent["trace_id"] == row["trace_id"] and parent["session"] == row["session"]
    return parents


async def settled(app):
    # HTTP 可以先读到已提交的任务，再由事件循环完成本次执行的收尾。
    await asyncio.gather(*list(app.state.chat.tasks))


async def test_orchestration_preview(tmp_path):
    from tests.trace_5b import sample
    from tests.langfuse_4c import wire
    tree, metrics, payload = await sample(tmp_path/"agent.sqlite3")
    assert metrics["replans"] == metrics["timed_runs"] == 1
    assert metrics["model_calls"] == 11 and metrics["tool_resolved"] == 8
    assert metrics["tool_success_rate"] == 1 and metrics["empty_searches"] == 2
    assert metrics["searches_with_count"] == 4 and tree.count("hits=0") == 2
    spans = payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
    names = {s["spanId"]:s["name"] for s in spans}
    parents = {s["name"]:names[s["parentSpanId"]] for s in spans if "parentSpanId" in s}
    assert parents["generation/routing"] == "routing/model"
    assert parents["plan/replan"] == "agent/main"
    assert parents["plan/create"] == "execution/agent"
    text = tree + json.dumps(payload,ensure_ascii=False)
    for needle in ("cedar", CONFIG["api_key"], "先查证方法", "植物生长", "missing0"):
        assert needle not in text
    with pytest.raises(ValueError):
        wire.encode(spans)


@pytest.mark.parametrize("repair", [False, True])
async def test_outline_tree_and_repair(tmp_path, monkeypatch, repair):
    sink = obs.MemoryCollector()
    app = initialized_app(tmp_path / "agent.sqlite3", observations=sink)
    requests = []

    def respond(host, port, path, key, payload):
        is_json = bool(payload.get("response_format"))
        first = not any(requests)
        requests.append(is_json)
        message = {"content": "broken-json"} if is_json and repair and first else scripted(payload)
        return 200, json.dumps({"choices": [{"message": message}]}).encode()

    monkeypatch.setattr(provider, "_request", respond)
    async with app.router.lifespan_context(app), browser(app) as client:
        owner, pid, chat, data = await setup(client)
        data.update(mode="agent", question="只要大纲")
        path = await send(client, chat, data)
        result = await done(client, path)
        assert await send(client, chat, data) == path
        await settled(app)
        assert len(result["result"]["artifact_ids"]) == 2
        assert "trace_id" not in json.dumps(result)
    rows = sink.snapshot()
    parents = check_tree(rows)
    summary = sink.summary()
    print("outline", repair, len(rows), summary)
    tree = obs.format_tree(rows)
    if not repair:
        print(tree)
    assert tree.count("generation/") == 9 + repair and tree.count("tool/") == 6
    assert tree.count("cache_hit=True") == 1 and "cedar" not in tree
    assert tree.index("generation/main_loop") < tree.index("tool/search_paper")
    assert tree.index("generation/planner_loop") < tree.index("tool/inspect_paper")
    assert summary["traces"] == summary["executions"] == 1
    assert summary["model_calls"] == len(requests) == 9 + repair
    assert summary["tool_calls"] == 6 and summary["cache_hits"] == 1
    assert summary["total_coverage"] == 0 and summary["known_tokens"] is None
    assert Counter(r["name"] for r in rows if r["kind"] == "generation") == Counter(
        main_loop=4, planner_loop=4, plan_json=1, plan_repair=int(repair))
    assert [r["status"] for r in rows if r["name"] == "validate"] == ["failed"] * repair + ["ok"]
    assert sum(r["name"] == "save" for r in rows) == 1
    assert sum(r["kind"] == "retrieval" for r in rows) == 1
    hit, = [r for r in rows if r.get("cache_hit")]
    assert hit["name"] == "search_paper"
    planner = parents[hit["parent_id"]]
    assert planner["name"] == "planner"
    plan = parents[planner["parent_id"]]
    assert plan["name"] == "plan_presentation" and parents[plan["parent_id"]]["name"] == "main"
    assert all(r["parent_id"] != hit["span_id"] for r in rows)
    assert all(r["parent_id"] == plan["span_id"] for r in rows if r["name"] in {"plan_json", "plan_repair"})
    encoded = json.dumps(rows, ensure_ascii=False)
    for secret in [owner, pid, chat.split("/")[-1], result["run_id"], CONFIG["base_url"], CONFIG["api_key"],
                   data["model_config_id"], "cedar", "broken-json", "讲解", "植物生长"]:
        assert secret not in encoded


async def test_sessions_and_qa_usage(tmp_path, monkeypatch):
    sink = obs.MemoryCollector()
    app = initialized_app(tmp_path / "agent.sqlite3", observations=sink)

    def respond(host, port, path, key, payload):
        answer = "cedar" if payload["max_tokens"] == 160 else "private-output"
        return 200, json.dumps({"choices": [{"message": {"content": answer}}],
                                "usage": {"prompt_tokens": 17, "completion_tokens": 4,
                                          "unexpected": "private-usage"}}).encode()

    monkeypatch.setattr(provider, "_request", respond)
    async with app.router.lifespan_context(app), browser(app) as a, browser(app) as b:
        _, _, chat, data = await setup(a)
        await register(b, name="readerB")
        _, paper = await upload(b, pdf())
        cfg = (await b.post(ROOT, json=CONFIG)).json()
        other = (await b.post("/sessions", json={"paper_id": paper["paper_id"]})).json()
        paths = await asyncio.gather(send(a, chat, data), send(b, "/sessions/" + other["session_id"],
                                    dict(data, model_config_id=cfg["config_id"])))
        await asyncio.gather(done(a, paths[0]), done(b, paths[1]))
        await done(a, await send(a, chat, dict(data, request_id="again", question="zzzzxxyyy")))
        await settled(app)
    rows = sink.snapshot()
    check_tree(rows)
    roots = [r for r in rows if r["kind"] == "admission"]
    assert sorted(Counter(r["session"] for r in roots).values()) == [1, 2]
    assert len({r["trace_id"] for r in roots}) == 3
    assert len([r for r in rows if r["status"] == "completed"]) == 3
    assert sum(r["name"] == "qa_keywords" for r in rows) == 1
    assert sink.summary()["model_calls"] == 4 and sink.summary()["known_tokens"] == 84
    assert sink.summary()["tool_calls"] == 4 and sink.summary()["io_coverage"] == 1
    assert "private-" not in json.dumps(rows)


@pytest.mark.parametrize("mode", ["off", "full", "broken"])
async def test_no_observer_or_broken_sink(tmp_path, monkeypatch, mode):
    sink = obs.MemoryCollector(capacity=1)
    app = initialized_app(tmp_path / "agent.sqlite3", observations=None if mode == "off" else sink)
    if mode == "broken":
        def broken(row):
            raise RuntimeError("cannot record")
        monkeypatch.setattr(sink, "_append", broken)
    calls = []

    def model(*args):
        calls.append(1)
        return {"content": "same reply"}

    monkeypatch.setattr(provider, "post_message", model)
    async with app.router.lifespan_context(app), browser(app) as c:
        _, _, chat, data = await setup(c)
        result = await done(c, await send(c, chat, data))
        await settled(app)
    assert result["result"]["answer"] == "same reply" and len(calls) == 1
    assert len(sink.snapshot()) == int(mode == "full")
    assert (sink.dropped > 0) == (mode != "off")
    assert sink.summary()["incomplete"] == (mode != "off")


async def test_tool_rejection_is_not_success(tmp_path, monkeypatch):
    sink = obs.MemoryCollector()
    app = initialized_app(tmp_path / "agent.sqlite3", observations=sink)
    responses = iter([tool("search_paper", invalid="private-args"), tool("search_paper", question="cedar"),
                      {"content": "done"}])
    monkeypatch.setattr(provider, "post_message", lambda *args: next(responses))
    async with app.router.lifespan_context(app), browser(app) as c:
        _, _, chat, data = await setup(c)
        await done(c, await send(c, chat, dict(data, mode="agent")))
        await settled(app)
    first, second = [r for r in sink.snapshot() if r["kind"] == "tool"]
    assert first["status"] == "rejected" and first["error"] == "invalid_args"
    assert sink.summary()["tool_success_rate"] == 0.5
    assert second["status"] == "ok"
    assert "private-args" not in json.dumps(sink.snapshot())


async def test_summary_then_no_evidence(tmp_path, monkeypatch):
    from app.chat import chat_service

    sink = obs.MemoryCollector()
    app = initialized_app(tmp_path / "agent.sqlite3", observations=sink)
    monkeypatch.setattr(provider, "post_message", lambda *args: {"content": "zzxxnothing"})
    async with app.router.lifespan_context(app), browser(app) as c:
        _, _, chat, data = await setup(c)
        await done(c, await send(c, chat, data))
        monkeypatch.setattr(chat_service, "HISTORY_CHARS", 5)
        second = dict(data, question="zzxxnothing", request_id="none")
        result = await done(c, await send(c, chat, second))
        assert not result["result"]["citations"]
        await settled(app)
    rows = sink.snapshot()
    check_tree(rows)
    step, = [r for r in rows if r.get("result") == "evidence_missing"]
    calls = [r["name"] for r in rows if r["trace_id"] == step["trace_id"] and r["kind"] == "generation"]
    assert calls == ["history_summary", "qa_keywords"] and step["status"] == "completed"


async def test_compare_two_papers(tmp_path, monkeypatch):
    from tests.test_scope import create, chosen

    sink = obs.MemoryCollector()
    app = initialized_app(tmp_path / "agent.sqlite3", observations=sink)
    monkeypatch.setattr(provider, "post_message", lambda *args: {"content": "answer"})
    async with app.router.lifespan_context(app), browser(app) as c:
        _, first, _, data = await setup(c)
        _, second = await upload(c, pdf("cedar grew five times"))
        chat = await create(c, chosen(first, second["paper_id"]))
        result = await done(c, await send(c, chat, dict(data, strategy="compare")))
        assert len({r["paper_id"] for r in result["result"]["citations"]}) == 2
        await settled(app)
    rows = sink.snapshot()
    check_tree(rows)
    multi, = [r for r in rows if r["name"] == "multi"]
    assert multi["strategy"] == "compare" and multi["papers"] == 2
    assert sum(r["name"] == "single" and r["parent_id"] == multi["span_id"] for r in rows) == 2
    assert sink.summary()["tool_calls"] == 1


async def test_layout_problem_is_not_tool_failure(tmp_path, monkeypatch):
    from app.presentation import presentation_service
    from tests.agent_fixtures import DemoModel

    def issue(raw):
        return {"status": "needs_revision", "passed": False, "issues": ["private-issue"], "pages": []}, []

    sink = obs.MemoryCollector()
    app = initialized_app(tmp_path / "agent.sqlite3", observations=sink)
    monkeypatch.setattr(provider, "post_message", DemoModel())
    monkeypatch.setattr(presentation_service, "_inspect", issue)
    async with app.router.lifespan_context(app), browser(app) as c:
        _, _, chat, data = await setup(c)
        await done(c, await send(c, chat, dict(data, mode="agent", question="制作组会 HTML")))
        await settled(app)
    rows = sink.snapshot()
    check_tree(rows)
    check, = [r for r in rows if r["name"] == "inspect"]
    assert check["status"] == "ok" and check["check"] == "needs_revision" and check["issues"] == 1
    assert "private-issue" not in json.dumps(rows)


async def test_failure_committed_after_provider_error(tmp_path, monkeypatch):
    sink = obs.MemoryCollector()
    app = initialized_app(tmp_path / "agent.sqlite3", observations=sink)
    monkeypatch.setattr(provider, "_request", lambda *args: (402, b"private-body"))
    async with app.router.lifespan_context(app), browser(app) as c:
        _, _, chat, data = await setup(c)
        result = await done(c, await send(c, chat, data), "failed")
        await settled(app)
    rows = sink.snapshot()
    check_tree(rows)
    assert result["error_code"] == "insufficient_balance"
    assert {r["kind"] for r in rows if r["status"] == "failed"} == {"generation", "execution"}
    assert all(r["error"] == "insufficient_balance" for r in rows if r["status"] == "failed")
    assert "private-body" not in json.dumps(rows)
