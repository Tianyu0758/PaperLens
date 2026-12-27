"""用固定模型回复复现交付越界、漏调、连续改稿和工作记忆错误。"""

import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.agents.agent_tools import Plan
from app.chat.working_memory import goals
from app.llm import provider
from app.presentation import presentation_service
from app.presentation.requirements import edit_scope, intent, PresentationSpec
from tests.agent_fixtures import tool
from tests.test_agent import live, anyio_backend, simulated_inspection, file_list, find
from tests.test_chat import done, send, events


@pytest.mark.parametrize("question,expected", [
    ("把演示改为20分钟，封面不用改。", {"时长分钟": 20}),
    ("把时长从15分钟改为20分钟。", {"时长分钟": 20}),
    ("改成20分钟，面向本科生，别改封面", {"时长分钟": 20, "听众":"本科生"}),
    ("不要改为20分钟", {}), ("要改为20分钟吗？", {}),
    ("如果改为20分钟，讲解会更充分。", {}), ("时长15分钟还是20分钟", {}),
])
def test_goal_clauses(question, expected):
    assert goals(question) == expected


@pytest.mark.parametrize("q,mode,delivery", [
    ("帮我做一份组会汇报", "make", None),
    ("仅需提纲", "make", "outline"),
    ("大纲给我就行", "make", "outline"),
    ("先出大纲，等我确认后再做 HTML", "make", "outline"),
    ("不要只给我大纲，直接生成 HTML。", "make", "html"),
    ("先出大纲，再生成 HTML", "make", "html"),
    ("保留其他页面，只把第2页标题改为研究问题，重新生成 HTML 并检查。", "edit", "html"),
    ("按这版大纲生成 HTML", "render", "html"),
    ("不要生成 HTML", "other", None),
    ("如果改为20分钟，讲解会更充分。", "other", None),
])
def test_intent(q, mode, delivery):
    result = intent(q)
    assert (result.mode, result.delivery) == (mode, delivery)


@pytest.mark.parametrize("text,expected", [
    ("「提出假设，验证结论」", "提出假设，验证结论"),
    ("“为什么需要注意力机制？”", "为什么需要注意力机制？"),
    ('"生成 HTML"', "生成 HTML"),
    ("“第 3 页，时长 30 分钟，面向本科生”", "第 3 页，时长 30 分钟，面向本科生"),
    ("研究方法", "研究方法"),
])
def test_title_is_data_not_an_instruction(text, expected):
    q = f"只把第2页标题换成{text}，备注不用改，这次只要大纲。"
    old = SimpleNamespace(slides=[SimpleNamespace(slide_id=s) for s in ("cover", "method")])
    args = Plan(objective="只改标题", edits=[{"page":2, "field":"title", "value":expected}])
    assert intent(q).mode == "edit" and intent(q).delivery == "outline"
    assert goals(q) == {}
    changed = edit_scope(q, args, old)
    assert [f.model_dump() for f in changed.fields] == [
        {"slide_id":"method", "field":"title", "value":expected}]


def test_cover_protection_does_not_target_the_cover():
    q = "把演示改为20分钟，别动封面"
    old = SimpleNamespace(slides=[SimpleNamespace(slide_id="cover")])
    scope = edit_scope(q, Plan(objective=q), old)
    assert scope.mode == "general" and scope.protected_slide_ids == ["cover"]
    assert goals(q) == {"时长分钟":20}


def test_spec_rejects_unverified_combinations():
    base = dict(schema_version=1, action="create", delivery={"kind":"outline", "basis":"initial_default"})
    assert PresentationSpec(**base).source is None
    for change in (dict(schema_version=2), dict(action="revise"),
                   dict(delivery={"kind":"html", "basis":"initial_default"}),
                   dict(delivery={"kind":"html", "basis":"confirmed"}), dict(owner="other")):
        with pytest.raises(ValidationError):
            PresentationSpec(**{**base, **change})


def test_plan_candidates():
    edit = {"page":2, "field":"title", "value":"研究问题"}
    data = dict(objective="修改第2页", source_artifact_id="plan_v2", edits=[edit],
                protected_pages=[1], delivery_hint="unspecified")
    assert Plan(**data).edits[0].page == 2
    for extra in (dict(protected_pages=[2]), dict(edits=[edit, edit]), dict(basis="confirmed"),
                  dict(edits=[dict(edit, page=0)]), dict(delivery_hint="pdf")):
        with pytest.raises(ValidationError):
            Plan(**{**data, **extra})


def spec(app, result):
    assert "presentation_spec_json" not in result
    with app.state.chat.store.db.connection() as db:
        row = db.execute("SELECT presentation_spec_json FROM runs WHERE run_id=?", (result["run_id"],)).fetchone()
        return json.loads(row[0]) if row[0] else None


@pytest.mark.anyio
@pytest.mark.usefixtures("paper_db")
class TestDelivery:
    @pytest.mark.parametrize("question", ["只需要大纲，先别生成 HTML。", "只需要大纲，HTML 先别生成。",
                                         "帮我做一份组会汇报"])
    async def test_backend_refuses_html(self, live, monkeypatch, question):
        app, c, _, _, chat, data, model = live
        def reply(url, key, payload):
            last = payload["messages"][-1]
            if last["role"] == "tool" and not json.loads(last["content"]).get("ok", True):
                return {"content":"HTML 已生成。"}
            out = model(url, key, payload)
            for call in out.get("tool_calls", []):
                f = call["function"]
                if f["name"] == "plan_presentation":
                    f["arguments"] = json.dumps(dict(json.loads(f["arguments"]), delivery_hint="html"))
            return out
        monkeypatch.setattr(provider, "post_message", reply)
        monkeypatch.setattr(presentation_service, "_inspect", simulated_inspection)
        path = await send(c, chat, dict(data, question=question))
        result = await done(c, path)
        assert {r["kind"] for r in await file_list(c, chat)} == {"plan","outline"}
        assert "HTML 已生成" not in result["result"]["answer"]
        after_plan = next(p for p in model.calls if p["messages"][-1]["role"] == "tool"
                          and "plan_artifact_id" in p["messages"][-1]["content"])
        assert json.loads(after_plan["messages"][-1]["content"])["delivery_hint_overridden"]
        assert "render_presentation" not in {t["function"]["name"] for t in after_plan["tools"]}
        assert spec(app, result)["delivery"]["kind"] == "outline"
        assert any(e["event"] == "tool.failed" and e["data"]["tool"] == "render_presentation"
                   for e in events(await c.get(path + "/events")))

    @pytest.mark.parametrize("question,consult", [("你能生成 HTML 吗？", True), ("这款助手能做什么？", True),
                                                ("帮我做一份组会汇报", False), ("只需要大纲", False)])
    async def test_loop_end(self, live, monkeypatch, question, consult):
        app, c, _, _, chat, data, _ = live
        def reply(url, key, payload):
            if consult:
                return {"content":"可以介绍论文和制作演示。"}
            if not any(m["role"]=="tool" for m in payload["messages"]):
                return tool("list_artifacts")
            return {"content":"大纲已完成。"}
        monkeypatch.setattr(provider, "post_message", reply)
        result = await done(c, await send(c, chat, dict(data, question=question)),
                            "completed" if consult else "failed")
        if not consult:
            assert result["error_code"] == "agent_incomplete"
        assert not await file_list(c, chat)

    async def test_version_specific_confirmation(self, live, monkeypatch):
        app, c, _, _, chat, data, model = live
        monkeypatch.setattr(presentation_service, "_inspect", simulated_inspection)
        async def ask(i, text):
            path = await send(c, chat, dict(data, request_id=str(i), question=text))
            return await done(c, path)
        model.outline = True
        first = await ask(1, "帮我做一份组会汇报")
        assert spec(app, first)["delivery"]["basis"] == "initial_default"
        second = await ask(2, "只把第 2 页标题改为研究问题")
        action = second["result"]["next_action"]
        assert action["revision"] == 2
        calls = len(model.calls)
        confirm = await ask(3, "可以")
        assert len(model.calls) == calls
        assert spec(app, confirm)["source"]["plan_id"] == action["plan_id"]
        assert spec(app, confirm)["delivery"]["from_run_id"] == second["run_id"]
        model.outline = False
        third = await ask(4, "只把第2页标题改为研究假设")
        assert spec(app, third)["delivery"] == {"kind":"html", "basis":"inherit"}
        rows = await file_list(c, chat)
        assert [r["revision"] for r in rows if r["kind"]=="html"] == [3, 2]
        for version, title in [(2,"研究问题"), (3,"研究假设")]:
            deck = (await c.get("/artifacts/"+find(rows,"plan",version)["artifact_id"])).json()
            assert deck["slides"][1]["title"] == title
            assert find(rows,"report",version)
        model.outline = True
        await ask(5, "把第2页标题改为实验方法，这次只看大纲")
        last = await ask(6, "把第2页标题改为实验结果")
        assert spec(app, last)["delivery"] == {"kind":"outline", "basis":"inherit"}
        assert len([r for r in await file_list(c, chat) if r["kind"]=="html"]) == 2

    @pytest.mark.parametrize("ending", ["封面保持原样。", "封面不用改。"])
    async def test_failed_revision_retains_goal(self, live, monkeypatch, ending):
        app, c, _, _, chat, data, model = live
        model.outline = True
        await done(c, await send(c, chat, dict(data, question="只要大纲，时长15分钟。")))

        def failure(url, key, payload):
            if payload.get("response_format"):
                raise provider.ProviderError("insufficient_balance")
            return model(url, key, payload)
        monkeypatch.setattr(provider, "post_message", failure)
        edit = dict(data, request_id="edit", question="把演示改为20分钟，" + ending)
        failed = await done(c, await send(c, chat, edit), "failed")
        assert failed["error_code"] == "insufficient_balance"
        saved = spec(app, failed)
        assert saved["goals"] == {"时长分钟":20}
        assert saved["edit"]["protected_slide_ids"] == ["cover"]
        sent = []
        def capture(url, key, payload):
            sent.extend(m["content"] for m in payload["messages"] if "演示记录，仅供参考" in (m["content"] or ""))
            return {"content":"cedar [1]"}
        monkeypatch.setattr(provider, "post_message", capture)
        q = dict(data, mode="qa", request_id="goal", question="cedar 这版汇报时长和我要求的时长分别是多少？")
        await done(c, await send(c, chat, q))
        context = json.loads(sent[-1].splitlines()[-1])
        assert context["用户要求"]["时长分钟"] == 20
        assert context["可用源稿"]["时长分钟"] == 15 and context["可用源稿"]["版本"] == 1
        assert len(await file_list(c, chat)) == 2

    async def test_stale_and_conflicting_requests(self, live):
        app, c, _, _, chat, data, model = live
        model.outline = True
        first = await done(c, await send(c, chat, dict(data, question="只要大纲")))
        offer = first["result"]["next_action"]
        with app.state.chat.store.db.connection(write=True) as db:
            db.execute("UPDATE artifacts SET status='trashed' WHERE artifact_id=?", (offer["plan_id"],))
        count = len(model.calls)
        for i, q in enumerate(["可以", "可以", "只要大纲，同时现在就导出 HTML"]):
            row = await done(c, await send(c, chat, dict(data, request_id=f"stale-{i}", question=q)))
            assert row["result"]["kind"] == "clarification" and not row["result"]["artifact_ids"]
            assert spec(app, row) is None
        assert len(model.calls) == count

    async def test_existing_source_and_double_confirmation(self, live, monkeypatch):
        app, c, _, _, chat, data, model = live
        monkeypatch.setattr(presentation_service, "_inspect", simulated_inspection)
        model.outline = True
        first = await done(c, await send(c, chat, dict(data, question="只要大纲")))
        offer = first["result"]["next_action"]
        def direct(url, key, payload):
            if any(msg["role"]=="tool" for msg in payload["messages"]):
                return {"content":"生成完成"}
            return tool("render_presentation", plan_artifact_id=offer["plan_id"])
        monkeypatch.setattr(provider, "post_message", direct)
        job = dict(data, request_id="direct", question="按刚才的大纲生成 HTML 并检查。")
        path = await send(c, chat, job)
        result = await done(c, path)
        assert spec(app, result)["action"] == "render_existing"
        assert path == await send(c, chat, job)
        listing = await c.get(chat+"/runs")
        assert listing.status_code == 200 and "presentation_spec_json" not in listing.text
        again = await done(c, await send(c, chat, dict(data, request_id="again", question="可以")))
        assert again["result"]["kind"] == "clarification"
        assert sorted(r["kind"] for r in await file_list(c, chat)) == ["html","outline","plan","report"]

    async def test_reject_same_slide_body_change(self, live, monkeypatch):
        app, c, _, _, chat, data, model = live
        model.outline = True
        first = await done(c, await send(c, chat, dict(data, question="只要大纲")))
        plan_id = first["result"]["next_action"]["plan_id"]
        def wrong(url, key, payload):
            if payload.get("response_format"):
                patch = {"updates":[{"slide_id":"method","title":"改标题","lead":"偷改正文"}]}
                return {"content":json.dumps(patch)}
            return model(url, key, payload)
        monkeypatch.setattr(provider, "post_message", wrong)
        edit = dict(data, request_id="edit", question="只改第2页，标题更具体")
        failed = await done(c, await send(c, chat, edit), "failed")
        assert failed["error_code"] == "agent_output"
        assert spec(app, failed)["source"]["plan_id"] == plan_id
        assert len(await file_list(c, chat)) == 2
