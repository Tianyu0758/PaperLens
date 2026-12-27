"""可选的工作台端到端验收。临时端口、临时账号和合成 PDF，只有模型响应用固定脚本模拟。"""

import json
import os
import secrets
import socket
import threading
import time

import pytest
import uvicorn
from playwright.sync_api import Error, expect, sync_playwright

from app.llm import provider
from tests.app_fixture import initialized_app
from tests.agent_fixtures import DemoModel
from tests.test_papers import pdf

pytestmark = pytest.mark.usefixtures('paper_db')


@pytest.mark.skipif(not os.getenv("PAPERLENS_TEST_BROWSER"), reason="需要 Edge 或 Chromium")
def test_workbench_versions(tmp_path, monkeypatch):
    run_browser(tmp_path, monkeypatch, DemoModel(), verify_workbench)


@pytest.mark.skipif(not os.getenv("PAPERLENS_TEST_BROWSER"), reason="需要 Edge 或 Chromium")
def test_outline_confirmation_after_refresh(tmp_path, monkeypatch):
    """从浏览器确认刷新后仍能按上一版大纲渲染，改稿继承 HTML 且不覆盖原件。"""
    model = DemoModel(outline=True)

    def verify(page, origin):
        prompts = []

        def confirm_send(dialog):
            prompts.append(dialog.message)
            if len(prompts) in (1, 4):
                dialog.dismiss()
            else:
                dialog.accept()

        errors = open_paper(page, origin, on_dialog=confirm_send)
        answers = page.locator("#chat-messages .answer")
        files = page.locator("#chat-files")
        html = files.locator('a[download$=".html"]')

        def ask(question, turn):
            expect(page.locator("#chat-mode")).to_have_count(0)
            page.fill("#chat-input", question)
            page.click("#chat-send")
            expect(answers).to_have_count(turn, timeout=30000)

        def download(link):
            with page.expect_download() as event:
                link.click()
            return event.value.path().read_text(encoding="utf-8")

        # 取消后不记住确认，也不消耗模型调用。
        page.fill("#chat-input", "帮我做一份组会汇报")
        page.click("#chat-send")
        expect(page.locator("#chat-input")).to_have_value("帮我做一份组会汇报")
        assert len(prompts) == 1 and not model.calls
        ask("帮我做一份组会汇报", 1)
        assert len(prompts) == 2 and "不再提醒" in prompts[-1]
        expect(files).to_contain_text("汇报大纲 · v1")
        expect(files).to_contain_text("演示源稿 · v1")
        expect(html).to_have_count(0)
        calls = len(model.calls)
        page.reload()
        expect(answers).to_contain_text("回复「可以」")
        ask("可以", 2)
        assert len(prompts) == 3  # 刷新后首次发送
        expect(files).to_contain_text("HTML 演示 · v1")
        expect(files).to_contain_text("检查报告 · v1")
        assert len(model.calls) == calls
        first = download(html)
        assert "研究方法" in first and "研究问题" not in first

        model.outline = False
        ask("只把第 2 页标题改为研究问题", 3)
        assert len(prompts) == 3  # 同一对话连续追问
        expect(files).to_contain_text("HTML 演示 · v2")
        expect(files).to_contain_text("检查报告 · v2")
        assert "研究问题" in download(html)
        page.click("#chat-all-files")
        original = page.locator("#artifact-rows").get_by_role("link", name="下载HTML 演示 · v1", exact=True)
        assert download(original) == first
        page.click("#artifact-close")
        page.click("#scope-open")
        page.select_option("#scope-mode", "library")
        page.click("#scope-save")
        expect(page.locator("#scope-open")).to_contain_text("全部论文")
        page.fill("#chat-input", "检索其他论文")
        page.click("#chat-send")
        assert len(prompts) == 4  # 扩大检索范围后必须重新确认
        expect(page.locator("#chat-input")).to_have_value("检索其他论文")
        assert not errors, errors

    run_browser(tmp_path, monkeypatch, model, verify)


@pytest.mark.skipif(not os.getenv("PAPERLENS_TEST_BROWSER"), reason="需要 Edge 或 Chromium")
def test_scope_picker_and_recovery(tmp_path, monkeypatch):
    def verify(page, origin):
        errors = open_paper(page, origin)
        expect(page.locator("#scope-open")).to_contain_text("自动选择")
        page.click("#chat-library")
        expect(page.locator("#upload-paper")).to_be_enabled()
        page.set_input_files("#pdf-file", {"name":"second.pdf","mimeType":"application/pdf",
                                           "buffer":pdf("cedar other sample")})
        expect(page.locator("#paper-list small").filter(has_text="个切片")).to_have_count(2,timeout=15000)
        page.click("#open-chat")
        page.click("#scope-open")
        page.select_option("#scope-mode","selected")
        boxes=page.locator("#scope-items input")
        expect(boxes).to_have_count(2)
        boxes.first.check()
        boxes.last.check()
        page.click("#scope-save")
        expect(page.locator("#scope-open")).to_contain_text("已选 2 篇")
        page.reload()
        expect(page.locator("#scope-open")).to_contain_text("已选 2 篇")
        page.fill("#chat-input","比较 cedar")
        page.click("#chat-send")
        expect(page.locator("#chat-status")).to_contain_text("回答已保存",timeout=18000)
        links=page.locator("#chat-sources button")
        expect(links).to_have_count(2)
        texts=[]
        for i in range(2):
            links.nth(i).click()
            expect(page.locator("#chat-reader")).to_be_visible()
            texts.append(page.inner_text("#chat-excerpt"))
            page.click("#chat-close")
        assert any("twice" in t for t in texts) and any("other sample" in t for t in texts)
        assert not errors
    run_browser(tmp_path,monkeypatch,lambda *args: {"content":"比较结果 [1] [2]"}, verify)


def run_browser(tmp_path, monkeypatch, model, verify):
    def respond(host, port, path, key, payload):
        assert (host, key) in (("api.example.com", "browser-demo-key"), ("two.example.com", "second-demo-key"))
        message = model("", key, payload)
        return 200, json.dumps({"choices": [{"message": message}]}).encode()

    monkeypatch.setattr(provider, "_request", respond)
    with socket.socket() as sock:
        # 某些 Windows 动态端口范围包括 Chromium 禁用的 6000 等端口。
        for _ in range(32):
            try:
                sock.bind(("127.0.0.1", 49152 + secrets.randbelow(16384)))
                break
            except OSError:
                continue
        else:
            pytest.fail("没有可用的本地浏览器测试端口")
        origin = "http://127.0.0.1:" + str(sock.getsockname()[1])
        app = initialized_app(tmp_path / "agent.sqlite3", origin=origin)
        config = uvicorn.Config(app, log_level="warning", access_log=False, proxy_headers=False,
                                timeout_keep_alive=1, timeout_graceful_shutdown=5)
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(.02)
            assert server.started
            with sync_playwright() as pw:
                try:
                    browser = pw.chromium.launch(channel="msedge")
                except Error:
                    browser = pw.chromium.launch()
                try:
                    # 先关闭页面与上下文，释放 SSE 和下载连接，再退出浏览器进程。
                    with browser.new_context() as context:
                        page = context.new_page()
                        try:
                            verify(page, origin)
                        finally:
                            page.close()
                finally:
                    browser.close()
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            assert not thread.is_alive()
            assert not server.server_state.tasks


PRIMARY = {"config_name": "模拟模型", "base_url": "https://api.example.com/v1",
           "model_name": "mock", "api_key": "browser-demo-key"}
SECONDARY = {"config_name": "汇报助手", "base_url": "https://two.example.com/v1",
             "model_name": "mock-b", "api_key": "second-demo-key"}


def open_paper(page, origin, two_models=False, *, username="Reader_demo", config=PRIMARY, document=None,
               on_dialog=None):
    """通过浏览器注册、保存模型配置、上传论文并进入工作台。"""
    errors = []
    page.on("pageerror", lambda err: errors.append(str(err)))
    page.on("dialog", on_dialog or (lambda dialog: dialog.accept()))
    page.set_default_timeout(15000)
    page.goto(origin)
    page.click("#switch")
    for name, value in {"username": username, "password": "test-account", "confirm": "test-account"}.items():
        page.fill("#credentials [name=" + name + "]", value)
    page.click("#submit")
    page.click("#open-models")
    configs = (config, SECONDARY) if two_models else (config,)
    for count, values in enumerate(configs, 1):
        page.click("#add-model")
        for key, value in values.items():
            page.fill("#config-editor [name=" + key + "]", value)
        page.click("#config-editor button.primary")
        expect(page.locator(".config-card")).to_have_count(count)
    page.click("#back-profile")
    page.click("#open-library")
    expect(page.locator("#upload-paper")).to_be_enabled()
    page.set_input_files("#pdf-file", document or {"name": "cedar.pdf", "mimeType": "application/pdf", "buffer": pdf()})
    page.click("#open-chat")
    expect(page.locator("#chat-input")).to_be_visible()
    return errors


def verify_workbench(page, origin):
    # 历史请求返回前不开放输入，避免按旧任务状态提交。
    loading = []

    def inspect_loading(route):
        loading.append(page.locator("#chat-bottom").is_hidden())
        route.continue_()

    page.route("**/sessions/*/messages?*", inspect_loading, times=1)
    errors = open_paper(page, origin)
    assert loading == [True]
    expect(page.locator("#chat-mode")).to_have_count(0)
    page.fill("#chat-input", "做两页组会汇报，生成 HTML 并检查。")
    page.click("#chat-send")
    expect(page.locator("#chat-status")).to_contain_text("回答已保存", timeout=30000)
    expect(page.locator("#chat-files")).to_contain_text("HTML 演示 · v1")
    page.click("#chat-files button")
    frame = page.frame_locator("#deck-frame")
    expect(frame.locator("#page-status")).to_contain_text("1 / 2")
    frame.locator('[data-action="next"]').click()
    expect(frame.locator("#page-status")).to_contain_text("2 / 2")
    frame.locator('[data-action="evidence"]').click()
    expect(frame.locator("#panel-body blockquote")).to_contain_text("cedar")
    page.click("#deck-close")

    def download():
        with page.expect_download() as event:
            page.click('#chat-files a[download$=".html"]')
        return event.value.path().read_text(encoding="utf-8")

    first = download()
    assert "植物生长研究" in first and "研究方法与关键步骤" not in first
    expect(page.locator("#chat-mode")).to_have_count(0)
    page.fill("#chat-input", "只修改第 2 页标题，重新生成 HTML。")
    page.click("#chat-send")
    expect(page.locator("#chat-messages .answer")).to_have_count(2, timeout=30000)
    page.reload()
    expect(page.locator("#chat-files")).to_contain_text("HTML 演示 · v2")
    assert "研究方法与关键步骤" in download()
    page.click("#chat-all-files")
    expect(page.locator("#artifact-rows")).to_contain_text("HTML 演示 · v1")
    expect(page.locator("#artifact-rows")).to_contain_text("HTML 演示 · v2")
    page.click("#artifact-close")
    page.click("#chat-new")
    expect(page.locator(".history-item")).to_have_count(2)
    page.click("#import-files")
    expect(page.locator("#storage-content")).to_contain_text("slides.json")
    page.locator("#storage-content button",has_text="选入对话").first.click()
    expect(page.locator("#storage-content")).to_contain_text("移除授权")
    page.click("#storage-close")
    page.click("#chat-profile")
    page.click("#open-storage")
    expect(page.locator("#storage-content")).to_contain_text("2 GiB")
    page.click("#storage-close")
    page.click("#open-history")
    page.locator(".history-item").filter(has_text="组会汇报").click()
    expect(page.locator("#chat-messages .answer")).to_have_count(2)
    page.click("#chat-profile")
    page.click("#open-artifacts")
    expect(page.locator("#artifact-rows")).to_contain_text("HTML 演示 · v2")
    assert not errors, errors


@pytest.mark.skipif(not os.getenv("PAPERLENS_TEST_BROWSER"), reason="需要 Edge 或 Chromium")
def test_switch_workbench(tmp_path, monkeypatch):
    planner = DemoModel(outline=True)
    summary = "目标是准备两页组会汇报。已确定第一页介绍研究主题，第二页讲解方法。下一步核对研究对象与原文证据。"
    handoffs, received = [], []

    def respond(url, key, payload):
        if key == "second-demo-key":
            received.append(json.dumps(payload, ensure_ascii=False))
            return {"content": "已根据交接摘要继续回答 [1]。"}
        if "交接摘要" in payload["messages"][0]["content"]:
            handoffs.append(payload)
            return {"content": summary}
        return planner(url, key, payload)

    def verify(page, origin):
        errors = open_paper(page, origin, two_models=True)
        page.fill("#chat-input", "为周五的组会准备两页大纲")
        page.click("#chat-send")
        expect(page.locator("#chat-status")).to_contain_text("回答已保存", timeout=15000)
        page.fill("#chat-input", "cedar 暂存的问题")
        page.click("#chat-switch")
        page.click("#switch-stay")
        expect(page.locator("#chat-input")).to_have_value("cedar 暂存的问题")
        page.click("#chat-switch")
        page.click("#switch-new")
        expect(page.locator("#chat-model option:checked")).to_contain_text("mock-b")
        expect(page.locator("#chat-input")).to_have_value("cedar 暂存的问题")
        expect(page.locator(".answer")).to_have_count(0)
        assert not handoffs and not received
        page.locator(".history-item").filter(has_text="周五").click()
        page.click("#chat-switch")
        page.click("#switch-continue")
        expect(page.locator(".switch-files input:checked")).to_have_count(0)
        page.click("#switch-generate")
        expect(page.locator(".switch-summary")).to_have_text(summary)
        page.reload()
        expect(page.locator("#chat-switch")).to_have_text("继续处理切换")
        page.click("#chat-switch")
        expect(page.locator(".switch-summary")).to_have_text(summary)
        page.click("#switch-edit")
        page.locator(".switch-files label").filter(has_text="可编辑源稿").click()
        page.click("#switch-review")
        expect(page.locator("#switch-content")).to_contain_text("允许按需读取 1 个旧文件")
        for width in (360, 768, 1280):
            page.set_viewport_size({"width": width, "height": 900})
            assert page.locator("#switch-dialog").evaluate("el => el.scrollWidth <= el.clientWidth")
        assert len(handoffs) == 1 and not received
        page.click("#switch-cancel")
        expect(page.locator("#chat-switch")).to_have_text("更换模型")
        page.fill("#chat-input", "cedar 未发送草稿")
        page.click("#chat-switch")
        page.click("#switch-continue")
        page.locator(".switch-files label").filter(has_text="可编辑源稿").click()
        page.click("#switch-generate")
        page.click("#switch-confirm")
        expect(page.locator(".switch-marker")).to_contain_text("授权 1 个旧文件")
        expect(page.locator("#chat-input")).to_have_value("cedar 未发送草稿")
        expect(page.locator("#chat-model option:checked")).to_contain_text("mock-b")
        assert len(handoffs) == 2 and not received
        assert "未发送草稿" not in str(handoffs)
        page.click(".switch-marker button")
        expect(page.locator(".switch-summary")).to_have_text(summary)
        page.click("#switch-return")
        page.click("#chat-send")
        expect(page.locator(".answer")).to_have_count(2)
        assert len(received) == 1 and summary in received[0] and "周五" not in received[0]
        assert "未发送草稿" in received[0] and not errors

    run_browser(tmp_path, monkeypatch, respond, verify)


@pytest.mark.skipif(not os.getenv("PAPERLENS_TEST_BROWSER"), reason="需要 Edge 或 Chromium")
def test_trash_workbench(tmp_path, monkeypatch):
    def verify(page, origin):
        errors = open_paper(page, origin)
        page.fill("#chat-input", "请规划两页汇报大纲，保留源稿。")
        page.click("#chat-send")
        expect(page.locator("#chat-status")).to_contain_text("回答已保存", timeout=20000)
        page.click("#chat-library")
        page.click("#delete-paper")
        expect(page.locator("#trash-content select")).to_have_count(3)
        assert page.locator("#trash-content select").evaluate_all("rows=>rows.every(r=>r.value==='keep')")
        page.select_option('#trash-content select[data-kind="outline"]', "move")
        page.click("#trash-review")
        expect(page.locator("#trash-content")).to_contain_text("1 篇论文、1 个文件")
        page.click("#trash-back")
        expect(page.locator('#trash-content select[data-kind="outline"]')).to_have_value("move")
        for w in (360, 768, 1280):
            page.set_viewport_size({"width":w, "height":900})
            assert page.locator("#trash-dialog").evaluate("d=>d.scrollWidth<=d.clientWidth")
        page.click("#trash-review")
        page.click("#trash-submit")
        expect(page.locator("#trash-title")).to_have_text("已移入回收站")
        page.click("#trash-view")
        page.check('#trash-content input[data-kind="outline"]')
        page.click("#trash-restore")
        page.click("#trash-confirm")
        expect(page.locator("#trash-title")).to_have_text("已恢复")
        page.click("#trash-close")
        page.click("#open-history")
        expect(page.locator("#deleted-source")).to_contain_text("原论文在回收站")
        expect(page.locator("#chat-form")).to_be_hidden()
        page.click("#restore-source")
        expect(page.locator("#trash-confirm")).to_have_text("恢复原论文")
        page.click("#trash-close")
        page.click("#chat-library")
        expect(page.locator("#upload-paper")).to_be_enabled()
        page.set_input_files("#pdf-file", {"name":"cedar.pdf","mimeType":"application/pdf","buffer":pdf()})
        expect(page.locator("#trash-dialog")).to_be_visible()
        expect(page.locator("#trash-title")).to_contain_text("这篇论文在回收站")
        page.click("#trash-confirm")
        expect(page.locator("#trash-title")).to_have_text("已恢复")
        page.click("#trash-close")
        page.click("#open-history")
        expect(page.locator("#chat-form")).to_be_visible()
        page.click("#delete-chat")
        page.click("#trash-review")
        page.click("#trash-submit")
        page.click("#trash-view")
        page.check('#trash-content input[data-kind="session"]')
        page.click("#trash-purge")
        expect(page.locator("#trash-content")).to_contain_text("彻底删除后无法恢复")
        page.click("#trash-back")
        page.click("#trash-purge")
        page.click("#trash-confirm")
        expect(page.locator("#trash-title")).to_have_text("已彻底删除")
        page.click("#trash-close")
        page.click("#open-artifacts")
        expect(page.locator("#artifact-rows .file-row")).to_have_count(2)
        page.locator("#artifact-rows button.trash-link").first.click()
        page.click("#trash-submit")
        page.click("#trash-view")
        expect(page.locator("#trash-content input")).to_have_count(1)
        assert not errors, errors

    run_browser(tmp_path, monkeypatch, DemoModel(outline=True), verify)


@pytest.mark.skipif(not os.getenv("PAPERLENS_TEST_BROWSER"), reason="需要 Edge 或 Chromium")
def test_queue_followups_from_workbench(tmp_path, monkeypatch):
    first, release, requests = threading.Event(), threading.Event(), []

    def model(url, key, payload):
        requests.append(payload)
        if len(requests) == 1:
            first.set()
            assert release.wait(40)
        return {"content": f"第{len(requests)}个回答 [1]"}

    def verify(page, origin):
        errors = open_paper(page, origin)
        page.fill("#chat-input", "cedar 原问题")
        page.click("#chat-send")
        try:
            expect(page.locator("#chat-messages")).to_contain_text("cedar 原问题")
            assert first.wait(5)
            page.click("#chat-library")
            page.click("#reindex")
            expect(page.locator("#paper-details")).to_contain_text("等待原版本的任务结束")
            page.click("#open-chat")
            expect(page.locator("#chat-policy")).to_contain_text("新追问将排队")
            page.fill("#chat-input", "cedar 第一条追问")
            page.click("#chat-send")
            expect(page.get_by_text("取消排队", exact=True)).to_have_count(1)
            page.fill("#chat-input", "cedar 取消这条")
            page.click("#chat-send")
            expect(page.get_by_text("取消排队", exact=True)).to_have_count(2)
            page.get_by_text("取消排队", exact=True).last.click()
            expect(page.locator("#chat-messages")).to_contain_text("未调用模型")
            page.reload()
            expect(page.get_by_text("取消排队", exact=True)).to_have_count(1)
            assert len(requests) == 1
        finally:
            release.set()
        expect(page.locator("#chat-messages .answer")).to_have_count(2)
        expect(page.locator("#chat-input")).to_be_visible()
        assert len(requests) == 2 and "第一条追问" in requests[1]["messages"][-1]["content"]
        assert not errors, errors

    run_browser(tmp_path, monkeypatch, model, verify)
