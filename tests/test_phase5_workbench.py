"""5A 工作台联调。两个独立浏览器会话使用同名论文、相同问题，核对各自的回答、引用及下载。"""

import json
import os
from dataclasses import dataclass
from threading import Event

import pytest
from playwright.sync_api import expect

from tests.agent_fixtures import DemoModel
from tests.test_papers import pdf
from tests.test_workbench_browser import PRIMARY, SECONDARY, open_paper, run_browser


@dataclass
class Reader:
    username: str
    config: dict
    marker: str
    planner: DemoModel


QUESTION = "study 的研究对象是什么？"
FOLLOWUP = "这项 study 的样本编号是什么？"


def send(page, question):
    page.fill("#chat-input", question)
    page.click("#chat-send")


def check_answer(page, turn, mine, other):
    """同时检查回答和点击引用后读到的原文，防止只验证模拟模型生成的文本。"""
    answers = page.locator("#chat-messages .answer")
    expect(answers).to_have_count(turn, timeout=15000)
    expected = f"研究对象为 {mine.planner.keyword}，编号" if turn == 1 else "样本编号是"
    expect(answers.last).to_contain_text(f"{expected} {mine.marker}")
    expect(page.locator("#chat-messages")).not_to_contain_text(other.marker)
    links = page.locator("#chat-sources button")
    expect(links).to_have_count(1)
    links.first.click()
    expect(page.locator("#chat-excerpt")).to_contain_text(mine.marker)
    expect(page.locator("#chat-excerpt")).not_to_contain_text(other.marker)
    page.click("#chat-close")


def confirm_after_login(page, mine, other):
    """退出再登录，确认恢复的大纲并检查实际下载的 HTML 文件。"""
    page.click("#chat-profile")
    page.click("#logout")
    expect(page.locator("#submit")).to_have_text("登录")
    page.fill("#credentials [name=username]", mine.username)
    page.fill("#credentials [name=password]", "test-account")
    page.click("#submit")
    page.click("#open-history")
    expect(page.locator(".history-item")).to_have_count(1)
    answers = page.locator("#chat-messages .answer")
    expect(answers).to_have_count(3)
    expect(answers.first).to_contain_text(mine.marker)
    expect(page.locator("#chat-messages")).not_to_contain_text(other.marker)
    files = page.locator("#chat-files")
    expect(files).to_contain_text("汇报大纲 · v1")
    expect(files).to_contain_text("演示源稿 · v1")
    html = files.locator('a[download$=".html"]')
    expect(html).to_have_count(0)
    expect(page.locator("#chat-mode")).to_have_count(0)
    send(page, "可以")
    expect(answers).to_have_count(4, timeout=45000)
    expect(files).to_contain_text("检查报告 · v1")
    with page.expect_download() as download:
        html.click()
    contents = download.value.path().read_text(encoding="utf-8")
    assert mine.planner.title in contents and mine.marker in contents
    assert other.planner.title not in contents and other.marker not in contents


@pytest.mark.usefixtures("paper_db")
@pytest.mark.skipif(not os.getenv("PAPERLENS_TEST_BROWSER"), reason="需要 Edge 或 Chromium")
def test_two_readers_end_to_end(tmp_path, monkeypatch):
    a = Reader("Reader_alpha", PRIMARY, "amber42", DemoModel("cedar", "雪松报告", outline=True))
    b = Reader("Reader_beta", SECONDARY, "violet73", DemoModel("birch", "白桦报告", outline=True))
    started, release = Event(), Event()
    calls = []

    def respond(url, key, payload):
        mine, other = (a, b) if key == a.config["api_key"] else (b, a)
        assert key == mine.config["api_key"] and payload["model"] == mine.config["model_name"]
        calls.append(mine.username)
        request = json.dumps(payload, ensure_ascii=False)
        assert other.marker not in request and other.planner.title not in request
        if payload.get("tools") or payload.get("response_format"):
            return mine.planner(url, key, payload)

        messages = payload["messages"]
        query = json.loads(messages[-1]["content"])
        evidence = query["本轮证据"]
        assert len(evidence) == 1 and mine.marker in evidence[0]["原文"]
        first = f"研究对象为 {mine.planner.keyword}，编号 {mine.marker} [1]。"
        if query["问题"] == QUESTION:
            if mine is a:
                started.set()
                assert release.wait(30), "等待第二个账号完成首问超时"
            return {"content": first}
        assert query["问题"] == FOLLOWUP
        assert {"role": "user", "content": QUESTION} in messages[:-1]
        assert {"role": "assistant", "content": first} in messages[:-1]
        return {"content": f"样本编号是 {mine.marker} [1]。"}

    def verify(page, origin):
        # 新上下文拥有独立 Cookie。同一上下文里的两个标签页会共享登录状态。
        with page.context.browser.new_context() as second:
            peer = second.new_page()
            readers = ((page, a, b), (peer, b, a))
            errors = []
            for tab, mine, _ in readers:
                document = {"name": "study.pdf", "mimeType": "application/pdf",
                            "buffer": pdf(f"{mine.planner.keyword} field study sample {mine.marker}")}
                errors.append(open_paper(tab, origin, username=mine.username, config=mine.config, document=document))
                expect(tab.locator("#chat-model option")).to_have_count(1)
                expect(tab.locator("#chat-model option:checked")).to_contain_text(mine.config["config_name"])

            # 暂停 A 的模型响应，要求 B 在 A 完成之前拿到回答并能打开原文。
            try:
                send(page, QUESTION)
                assert started.wait(10), "A 的首问未进入模型调用"
                send(peer, QUESTION)
                check_answer(peer, 1, b, a)
            finally:
                release.set()
            check_answer(page, 1, a, b)

            for tab, mine, other in readers:
                tab.reload()
                expect(tab.locator("#chat-messages .answer")).to_have_count(1)
                expect(tab.locator("#chat-mode")).to_have_count(0)
                send(tab, FOLLOWUP)
                check_answer(tab, 2, mine, other)
                send(tab, "帮我做一份组会汇报")
                expect(tab.locator("#chat-messages .answer")).to_have_count(3, timeout=30000)
                expect(tab.locator("#chat-files")).to_contain_text("汇报大纲 · v1")

            assert a.planner.calls and b.planner.calls
            before = len(calls)
            for tab, mine, other in readers:
                confirm_after_login(tab, mine, other)
            assert len(calls) == before, "确认已有源稿时不应重新调用模型"
            assert not any(errors), errors

    run_browser(tmp_path, monkeypatch, respond, verify)
