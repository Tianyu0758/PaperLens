"""真实浏览器验证插问、刷新和接续期间可见的汇报目标与模型授权。"""

import os
import threading

import pytest
from playwright.sync_api import expect

from app.llm import provider
from tests.agent_fixtures import DemoModel
from tests.test_workbench_browser import open_paper, run_browser


@pytest.mark.usefixtures("paper_db")
@pytest.mark.skipif(not os.getenv("PAPERLENS_TEST_BROWSER"), reason="需要 Edge 或 Chromium")
def test_focus_survives_refresh_after_side_question(tmp_path, monkeypatch):
    demo = DemoModel(outline=True)
    interrupted = True

    def respond(url, key, payload):
        if interrupted:
            raise provider.ProviderError("agent_limit")
        if not payload.get("tools") and not payload.get("response_format"):
            return {"content": "Encoder 的回答 [1]"}
        return demo(url, key, payload)

    def verify(page, origin):
        nonlocal interrupted
        prompts = []
        def accept(dialog):
            prompts.append(dialog.message)
            dialog.accept()
        errors = open_paper(page, origin, on_dialog=accept)
        def ask(question):
            page.fill("#chat-input", question)
            page.click("#chat-send")
        focus = page.locator("#chat-focus")
        ask("帮我做一份组会汇报")
        expect(page.locator("#chat-messages .chat-error")).to_be_visible(timeout=20000)
        interrupted = False
        expect(page.locator("#chat-mode")).to_have_count(0)
        ask("cedar Encoder 是什么")
        expect(page.locator("#chat-messages .answer")).to_have_count(1, timeout=15000)
        page.reload()
        expect(focus).to_contain_text("组会汇报")
        expect(page.locator("#chat-messages")).to_contain_text("Encoder 的回答")
        prompts.clear()
        ask("继续")
        expect(page.locator("#chat-files")).to_contain_text("演示源稿 · v1", timeout=25000)
        expect(focus).to_contain_text("生成 HTML")
        assert len(prompts) == 1 and "研究助手" in prompts[0]
        assert not errors, errors
    run_browser(tmp_path, monkeypatch, respond, verify)


@pytest.mark.usefixtures("paper_db")
@pytest.mark.skipif(not os.getenv("PAPERLENS_TEST_BROWSER"), reason="需要 Edge 或 Chromium")
def test_resume_outline_across_login_and_side_question(tmp_path, monkeypatch):
    """上传、查看计划、插问、重登后继续并下载。可通过环境变量指定 Attention 原文。"""
    document = os.getenv("PAPERLENS_TEST_PDF")
    keyword = "attention" if document else "cedar"
    model = DemoModel(keyword=keyword, title="任务接续验收", outline=True)
    requests = []
    release = threading.Event()

    def respond(url, key, payload):
        requests.append(1)
        if payload.get("tools"):
            assert release.wait(30)
        if not payload.get("tools") and not payload.get("response_format"):
            return {"content": "Decoder 的补充说明 [1]"}
        return model(url, key, payload)

    def verify(page, origin):
        page.set_viewport_size({"width": 1536, "height": 960})
        errors = open_paper(page, origin, document=document)
        answers = page.locator("#chat-messages .answer")
        files = page.locator("#chat-files")
        focus = page.locator("#chat-focus")

        def ask(question, turn):
            page.fill("#chat-input", question)
            page.click("#chat-send")
            expect(answers).to_have_count(turn, timeout=30000)

        page.fill("#chat-input", "帮我做一份组会汇报")
        page.click("#chat-send")
        try:
            running = page.locator('#chat-plan [aria-current="step"]')
            expect(running).to_contain_text("进行中", timeout=15000)
            page.reload()
            expect(running).to_contain_text("进行中", timeout=10000)
        finally:
            release.set()
        expect(answers).to_have_count(1, timeout=30000)
        expect(files).to_contain_text("演示源稿 · v1")
        expect(page.locator("#chat-plan")).to_be_visible()
        expect(page.locator("#chat-plan .plan-stages small").first).to_have_text("已完成")
        expect(running).to_have_count(0)
        expect(page.locator("#chat-progress li").first).to_be_attached()
        expect(focus).to_contain_text("生成 HTML")
        ask(keyword + " Decoder 是什么？", 2)
        expect(answers.last).to_contain_text("Decoder 的补充说明")
        page.reload()
        expect(focus).to_contain_text("生成 HTML")
        page.click("#chat-profile")
        page.click("#logout")
        for name, value in (("username", "Reader_demo"), ("password", "test-account")):
            page.fill("#credentials [name=" + name + "]", value)
        page.click("#submit")
        page.click("#open-history")
        expect(answers).to_have_count(2)
        expect(focus).to_contain_text("生成 HTML")
        before = len(requests)
        ask("继续", 3)
        expect(files).to_contain_text("检查报告 · v1")
        assert len(requests) == before
        page.reload()
        expect(files).to_contain_text("HTML 演示 · v1")
        page.click("#chat-files button")
        frame = page.frame_locator("#deck-frame")
        expect(frame.locator("#page-status")).to_contain_text("1 / 2")
        frame.locator('[data-action="next"]').click()
        frame.locator('[data-action="evidence"]').click()
        assert keyword in frame.locator("#panel-body blockquote").first.inner_text().lower()
        page.click("#deck-close")
        with page.expect_download() as event:
            files.locator('a[download$=".html"]').click()
        assert "任务接续验收" in event.value.path().read_text(encoding="utf-8")
        assert not errors, errors

    run_browser(tmp_path, monkeypatch, respond, verify)
