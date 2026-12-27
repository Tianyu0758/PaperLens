"""通过真实浏览器验证重规划、正在执行的阶段和刷新后的工具记录。"""
import json
import os
import threading

import pytest
from playwright.sync_api import expect

from tests.agent_fixtures import DemoModel, tool
from tests.test_semantic_routing import proposed
from tests.test_workbench_browser import open_paper, run_browser


@pytest.mark.usefixtures("paper_db")
@pytest.mark.skipif(not os.getenv("PAPERLENS_TEST_BROWSER"), reason="需要 Edge 或 Chromium")
def test_replanned_run_panel(tmp_path, monkeypatch):
    model = DemoModel(outline=True)
    release = threading.Event()
    attempts = []

    def respond(url, key, payload):
        if "AgentDecision" in payload["messages"][0]["content"]:
            return {"content": json.dumps(dict(proposed(), action="start", target_task_id=None))}
        names = {t["function"]["name"] for t in payload.get("tools", [])}
        if "search_library" in names and "inspect_paper" in names:
            return tool("inspect_paper")
        if "search_library" in names and len(attempts)<2:
            attempts.append(1)
            return tool("search_paper",question="absentxyz"+str(len(attempts)))
        if names == {"plan_presentation"}:
            assert release.wait(18)
        return model(url,key,payload)

    def verify(page, origin):
        errors = open_paper(page,origin)
        page.fill("#chat-input", "先查证方法，再制作组会大纲")
        page.click("#chat-send")
        plan = page.locator("#chat-plan")
        try:
            expect(plan.locator("[aria-current=step]")).to_contain_text("整理汇报")
            expect(plan).to_contain_text("v2 · 完成 2/3")
            expect(plan).to_contain_text("直接查证未取得原文")
        finally:
            release.set()
        expect(plan).to_contain_text("完成 3/3",timeout=25000)
        expect(page.locator("#chat-status")).to_have_text("回答已保存")
        page.reload()
        expect(plan).to_contain_text("v2 · 完成 3/3")
        expect(plan.locator(".plan-change")).to_have_count(1)
        expect(page.locator("#chat-status")).to_have_text("回答已保存")
        page.click("#chat-tools summary")
        expect(page.locator("#chat-tools")).to_contain_text("规划助手")
        expect(page.locator("#chat-tools")).not_to_contain_text("进行中")
        page.click("#chat-new")
        expect(plan).to_be_empty()
        expect(page.locator("#chat-tools ol")).to_be_empty()
        page.locator(".history-item").filter(has_text="组会大纲").click()
        expect(plan).to_contain_text("完成 3/3")
        page.set_viewport_size({"width":360,"height":800})
        expect(page.locator("#run-details")).to_be_hidden()
        page.click("#show-details")
        expect(plan).to_be_visible()
        assert page.locator("#run-details").evaluate("el => el.scrollWidth <= el.clientWidth")
        assert not errors
    run_browser(tmp_path,monkeypatch,respond,verify)
