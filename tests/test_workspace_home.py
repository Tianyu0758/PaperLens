"""工作台首页回归。用隔离账号从草稿到首问，再通过手机侧栏打开同一会话。"""

import os

import pytest
from playwright.sync_api import expect

from tests.test_papers import pdf
from tests.test_workbench_browser import PRIMARY, run_browser


@pytest.mark.usefixtures("paper_db")
@pytest.mark.skipif(not os.getenv("PAPERLENS_TEST_BROWSER"), reason="需要 Edge 或 Chromium")
def test_home_draft_and_mobile_history(tmp_path, monkeypatch):
    def respond(url, key, payload):
        return {"content": "雪松生长研究 [1]。"}

    def verify(page, origin):
        errors, posts = [], []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.on("request", lambda r: posts.append(r.post_data_json)
                if r.url == origin + "/sessions" and r.method == "POST" else None)
        page.on("dialog", lambda dialog: dialog.accept())
        page.set_default_timeout(9000)
        page.goto(origin)
        page.click("#switch")
        for name, value in {"username": "Study_home", "password": "test-pass", "confirm": "test-pass"}.items():
            page.fill(f"#credentials [name={name}]", value)
        page.click("#submit")
        expect(page.locator(".welcome")).to_be_visible()
        expect(page.locator("#account")).to_be_hidden()
        page.click("#nav-hide")
        expect(page.locator("#side-nav")).to_be_hidden()
        page.click("#nav-show")
        page.click('[data-starter="report"]')
        expect(page.locator("#chat-mode")).to_have_count(0)
        expect(page.locator("#chat-input")).to_have_value("请为组会准备一份 8 页的论文汇报，先给出大纲和源稿，等我确认后再生成演示。")
        page.click('[data-starter="summary"]')
        expect(page.locator("#chat-mode")).to_have_count(0)
        page.fill("#chat-input", "cedar 研究对象")
        page.click("#chat-settings")
        page.click("#add-model")
        for key, value in PRIMARY.items():
            page.fill(f"#config-editor [name={key}]", value)
        page.click("#config-editor button.primary")
        expect(page.locator(".config-card")).to_have_count(1)
        page.click("#back-profile")
        field = page.locator("#chat-input")
        expect(field).to_have_value("cedar 研究对象")
        with page.expect_file_chooser() as chooser:
            page.click("#attach-pdf")
        chooser.value.set_files({"name": "study.pdf", "mimeType": "application/pdf", "buffer": pdf()})
        expect(page.locator("#open-chat")).to_be_visible(timeout=15000)
        page.click("#library-back")
        expect(field).to_have_value("cedar 研究对象")
        page.click("#scope-open")
        page.check("#scope-items input")
        page.click("#scope-save")
        expect(page.locator("#scope-open")).to_contain_text("已选 1 篇")
        field.press("End")
        field.press("Shift+Enter")
        expect(field).to_have_value("cedar 研究对象\n")
        assert not posts
        field.press("Enter")
        expect(page.locator("#chat-messages .answer")).to_contain_text("雪松生长研究", timeout=15000)
        assert len(posts) == 1 and posts[0]["scope_mode"] == "selected" and len(posts[0]["selected_paper_ids"]) == 1
        page.click("#hide-details")
        expect(page.locator("#run-details")).to_be_hidden()
        page.keyboard.press("Control+k")
        page.fill("#find-text", "cedar")
        expect(page.locator("#find-results button")).to_have_count(1)
        page.press("#find-text", "Enter")
        expect(page.locator("#chat-messages .answer")).to_be_visible()
        for width in (360, 768, 1024, 1280):
            page.set_viewport_size({"width": width, "height": 800})
            assert page.locator(".panel").evaluate("p => p.scrollWidth <= p.clientWidth")
        page.set_viewport_size({"width": 390, "height": 844})
        page.click("#nav-show")
        page.click("#chat-profile")
        expect(page.locator("#account")).to_be_visible()
        page.click("#nav-show")
        page.click(".history-item")
        expect(page.locator("#side-nav")).to_be_hidden()
        expect(page.locator("#chat-messages .answer")).to_be_visible()
        page.click("#show-details")
        page.click("#chat-sources button")
        expect(page.locator("#chat-excerpt")).to_contain_text("cedar")
        page.click("#chat-close")
        page.click("#hide-details")
        page.reload()
        expect(page.locator("#chat-messages .answer")).to_be_visible()
        assert not errors and len(posts) == 1

    run_browser(tmp_path, monkeypatch, respond, verify)
