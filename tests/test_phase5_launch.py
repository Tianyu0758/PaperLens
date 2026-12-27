"""5D 用户视角验收。临时源码副本、独立 Compose 项目、合成 PDF，不读取开发库或调用聊天模型。"""

import io
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import sysconfig
import time
import venv
from uuid import uuid4

import pytest
from playwright.sync_api import Error, expect, sync_playwright
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, NameObject

from scripts.runtime import HIDDEN, ROOT, SERVICES, check_port, model_files
from tests.test_papers import pdf


def sample():
    """多行合成研究材料，供 pypdf 和 Grobid 解析同一份文档。"""
    writer = PdfWriter()
    page = writer.add_page(PdfReader(io.BytesIO(pdf())).pages[0])
    text = [
        "Cedar Growth in a Field Study",
        "Alice Green and Bob Woods",
        "Department of Ecology, Example University",
        "Abstract",
        "We measured annual cedar growth in two experimental forest plots.",
        "The field study recorded tree height and rainfall across two seasons.",
        "1 Introduction",
        "This paper describes cedar growth and the effect of seasonal rainfall.",
        "The study compares measurements from a dry plot and a wet plot.",
        "2 Methods",
        "We recorded the height of each cedar tree twice with the same instrument.",
        "3 Results",
        "The sample in the wet plot showed higher annual cedar growth.",
    ]
    stream = DecodedStreamObject()
    lines = [f"/F1 {18 if i == 0 else 11} Tf ({line}) Tj T*" for i, line in enumerate(text)]
    stream.set_data(("BT 20 TL 44 765 Td\n" + "\n".join(lines) + "\nET").encode("ascii"))
    page[NameObject("/Contents")] = writer._add_object(stream)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def exercise():
    with sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(channel="msedge")
        except Error:
            browser = pw.chromium.launch()
        with browser.new_context() as context:
            page = context.new_page()
            page.goto("http://127.0.0.1:18191/")
            page.click("#switch")
            for key, text in dict(username="Reader_demo", password="test-account", confirm="test-account").items():
                page.fill(f"#credentials [name={key}]", text)
            page.click("#submit")
            page.click("#open-library")
            expect(page.locator("#upload-paper")).to_be_enabled()
            page.set_input_files("#pdf-file", {"name": "study.pdf", "mimeType": "application/pdf", "buffer": sample()})
            info = page.locator("#paper-details")
            expect(info).to_contain_text("Grobid 章节解析", timeout=90000)
            expect(info).to_contain_text("向量 + BM25", timeout=120000)
            field = page.locator("#paper-query input")
            field.fill("cedar growth")
            with page.expect_response(lambda r: r.url.endswith("/search"), timeout=95000) as response:
                field.press("Enter")
            result = response.value.json()
            assert result["mode"] == "hybrid"
            assert result["reranked"] is True and not result["warnings"]
            assert any("dense" in row["matched_by"] for row in result["results"])
            page.locator("#paper-results button").first.click()
            expect(page.locator("#source-body")).to_contain_text("cedar", ignore_case=True)
            page.click("#source-close")
            page.reload()
            page.click("#open-library")
            expect(page.locator("#paper-list")).to_contain_text("个切片")
        browser.close()


@pytest.mark.skipif(os.getenv("PAPERLENS_TEST_STACK") != "1", reason="需要 Docker、浏览器和空闲的 18191 端口")
def test_stack_in_clean_copy(tmp_path):
    check_port(18191)
    root = tmp_path / "演练副本"
    for folder in ("app", "scripts", "migrations"):
        shutil.copytree(ROOT / folder, root / folder, ignore=shutil.ignore_patterns("__pycache__"))
    for filename in ["alembic.ini", "PaperLens.cmd", *(f"compose.{f}.yaml" for _, f, _ in SERVICES.values())]:
        shutil.copy2(ROOT / filename, root / filename)
    suffix = "check-" + uuid4().hex[:10]
    env = {k: v for k, v in os.environ.items() if not k.startswith("PAPERLENS_")}
    env.update(PAPERLENS_STACK_ID=suffix, PAPERLENS_PG_PASSWORD=secrets.token_hex(24),
               PAPERLENS_REDIS_PASSWORD=secrets.token_hex(24))
    ports = set()
    for label in ("PG", "REDIS", "GROBID", "MODEL"):
        while True:
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                number = sock.getsockname()[1]
            if number not in ports and number != 18191:
                break
        ports.add(number)
        env["PAPERLENS_" + label + "_PORT"] = str(number)
    # 临时目录独立持有本机路径配置，启动时不传任何功能开关。
    folder, wsl_python = model_files()
    settings = {"directory": str(folder)}
    if wsl_python:
        settings["wsl_python"] = wsl_python
    else:
        python = ROOT / ".venv-models" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        env["PAPERLENS_MODEL_PYTHON"] = os.getenv("PAPERLENS_MODEL_PYTHON", str(python))
    if os.getenv("PAPERLENS_WSL_DISTRO"):
        env["PAPERLENS_WSL_DISTRO"] = os.environ["PAPERLENS_WSL_DISTRO"]
    (root / ".runtime").mkdir()
    (root / ".runtime/models.json").write_text(json.dumps(settings), encoding="utf-8")
    cmd = [sys.executable, "-B", "-u", "-X", "utf8", "-m", "scripts.stack"]
    if os.name == "nt":
        # 在中文路径中直接执行发布给用户的 CMD。临时环境复用当前已安装的测试依赖。
        venv.EnvBuilder(with_pip=False).create(root / ".venv")
        packages = root / ".venv/Lib/site-packages"
        (packages / "test-deps.pth").write_text(sysconfig.get_path("purelib") + "\n", encoding="utf-8")
        cmd = [os.environ["COMSPEC"], "/d", "/c", "PaperLens.cmd"]
    options = dict(cwd=root, env=env, creationflags=HIDDEN)
    ready = root / ".runtime/status.json"
    try:
        # 首次空库初始化后停机，再用用户日常的无参数 start 验收。
        for flags in (["--init"], []):
            log_path = root / ("init.log" if flags else "startup.log")
            with log_path.open("wb") as log:
                proc = subprocess.Popen([*cmd, "start", *flags], **options, stdout=log, stderr=log)
                try:
                    limit = time.monotonic() + 325
                    while not ready.exists() and proc.poll() is None and time.monotonic() < limit:
                        time.sleep(.3)
                    assert ready.exists(), log_path.read_text(encoding="utf-8", errors="replace")[-900:]
                    raw = ready.read_text(encoding="utf-8")
                    for key in ("PAPERLENS_PG_PASSWORD", "PAPERLENS_REDIS_PASSWORD"):
                        assert env[key] not in raw
                    state = json.loads(raw)
                    assert state["mode"] == "enhanced"
                    assert set(state["containers"]) == set(SERVICES)
                    assert set(state["roles"]) == {"api", "models", "agent", "rag"}
                    assert set(state["endpoints"]) == {"api", "grobid", "embedding", "reranker"}
                    if not flags:
                        assert subprocess.run([*cmd, "start"], **options, timeout=25).returncode != 0
                        subprocess.run([*cmd, "status"], **options, timeout=35, check=True)
                        exercise()
                finally:
                    if proc.poll() is None:
                        subprocess.run([*cmd, "stop"], **options, timeout=145, check=True)
                    proc.wait(timeout=35)
            assert proc.returncode == 0 and not ready.exists()
            assert b"Traceback" not in log_path.read_bytes()
    finally:
        # 只移除本次构造的随机项目，正常用户的 stop 命令不删除容器和卷。
        for project, name, _ in SERVICES.values():
            subprocess.run(["docker", "compose", "-p", project + "-" + suffix, "-f",
                            f"compose.{name}.yaml", "down", "-v"], **options, timeout=45, check=True)
    subprocess.run([*cmd, "stop"], **options, timeout=25, check=True)
    check_port(18191)
    assert (root/"data/agent.sqlite3").is_file() and (root/"data/rag.sqlite3").is_file()
