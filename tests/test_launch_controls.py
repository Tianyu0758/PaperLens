"""离线检查启动器的容器归属、失败清理和新库保护，不访问真实 Docker 或用户库。"""

from contextlib import ExitStack
import json
import os
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from scripts import runtime, stack


@pytest.fixture
def launch_paths(monkeypatch, tmp_path):
    """隔离命令行启动设置，避免测试继承本机模型目录或污染外层进程。"""
    monkeypatch.setattr(os, "environ", {k: v for k, v in os.environ.items() if not k.startswith("PAPERLENS_")})
    monkeypatch.setattr(runtime, "ROOT", tmp_path)
    state = tmp_path / ".runtime"
    state.mkdir()
    monkeypatch.setattr(runtime, "STATE", state)
    monkeypatch.setattr(stack, "check_port", lambda number: None)
    for name in ("Qwen3-Embedding-0.6B", "Qwen3-Reranker-0.6B"):
        folder = tmp_path / "weights" / name
        folder.mkdir(parents=True)
        (folder / "model.safetensors").touch()
    tokenizer = tmp_path / "weights/Qwen3-Embedding-0.6B/tokenizer.json"
    tokenizer.touch()
    (state / "models.json").write_text(json.dumps({"directory": "weights", "wsl_python": "/test/bin/python"}))
    return tokenizer


@pytest.mark.parametrize("flags", [[], ["--init"], ["--queue", "--grobid", "--models"]])
def test_start_uses_all_services_and_qwen_tokenizer(monkeypatch, launch_paths, flags):
    monkeypatch.setattr(sys, "argv", ["PaperLens.cmd", "start", *flags])
    monkeypatch.setenv("PAPERLENS_MODEL_PYTHON", sys.executable)
    assert runtime.model_files()[1] is None
    options = []
    monkeypatch.setattr(stack, "start", lambda args: options.append(stack.prepare_options(args)))
    assert stack.main() == 0
    config, command = options[0]
    assert config.grobid_url == "http://127.0.0.1:8070"
    assert config.embedding_url == config.reranker_url == "http://127.0.0.1:18083"
    assert config.tokenizer == str(launch_paths)
    assert os.environ["PAPERLENS_QA_QUEUE"] == os.environ["PAPERLENS_RAG_QUEUE"] == "redis"
    assert command[0] == sys.executable and command[-2] == str(launch_paths.parents[1])


@pytest.mark.parametrize("missing", ["tokenizer.json", "model.safetensors"])
def test_missing_files_stop_before_starting_docker(monkeypatch, launch_paths, missing, capsys):
    assert runtime.model_files()[1] == "/test/bin/python"
    launch_paths.with_name(missing).unlink()
    monkeypatch.setattr(sys, "argv", ["PaperLens.cmd", "start"])
    monkeypatch.setattr(stack, "start", stack.prepare_options)
    assert stack.main() == 1
    assert ("TOKENIZER" if missing == "tokenizer.json" else "权重") in capsys.readouterr().err


@pytest.mark.parametrize("running, fail", [(True, False), (False, False), (False, True)])
def test_only_stop_containers_started_here(monkeypatch, running, fail):
    calls = []
    ident = "already" if running else ""

    def docker(*args, **kwargs):
        nonlocal ident
        calls.append(args)
        if args[0] == "port":
            return "127.0.0.1:25432"
        if "ps" in args:
            return ident
        if "up" in args:
            assert "--no-recreate" in args
            ident = "new"
            if fail:
                raise RuntimeError("模拟健康检查失败")
        return ""

    monkeypatch.setattr(runtime, "docker", docker)
    monkeypatch.setattr(runtime, "check_port", lambda number: None)
    with ExitStack() as resources:
        if fail:
            with pytest.raises(RuntimeError, match="模拟健康检查失败"):
                runtime.start_container(resources, "retrieval", 25432)
        else:
            assert runtime.start_container(resources, "retrieval", 25432) == ident
    assert [args[-1] for args in calls if args[0] == "stop"] == ([] if running else ["new"])
    assert not any("down" in args or "-v" in args for args in calls)


def test_init_does_not_recreate_missing_half_of_pair(monkeypatch, tmp_path):
    monkeypatch.setattr(stack, "DATA", tmp_path)
    (tmp_path / "agent.sqlite3").touch()
    with pytest.raises(RuntimeError, match="SQLite 状态"):
        stack.check_sqlite(True)
    assert not (tmp_path / "rag.sqlite3").exists()


def test_invalid_redis_config_does_not_show_secret(monkeypatch):
    monkeypatch.setenv("PAPERLENS_REDIS_PASSWORD", "invalid!sample")
    with pytest.raises(ValueError) as error:
        stack.connection_settings()
    assert "invalid!sample" not in str(error.value)


@pytest.fixture
def desktop(monkeypatch, tmp_path):
    """用可推进的时钟模拟 Windows 上尚未就绪的引擎。"""
    now = [0]
    calls = []

    def docker(*args, timeout):
        calls.append(args)
        if args[0] == "desktop":
            return ""
        if not now[0]:
            raise RuntimeError("引擎暂不可用")
        return "29.8.1" if now[0] >= 4 else ""

    monkeypatch.setattr(runtime, "STATE", tmp_path)
    monkeypatch.setattr(runtime, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(runtime, "shutil", SimpleNamespace(which=lambda tool: tool))
    monkeypatch.setattr(runtime, "docker", docker)
    monkeypatch.setattr(runtime, "time", SimpleNamespace(
        monotonic=lambda: now[0], sleep=lambda seconds: now.__setitem__(0, now[0] + seconds)))
    return now, calls


def test_wait_for_engine_even_if_desktop_accepted_start(desktop):
    now, calls = desktop
    runtime.ensure_docker()
    assert calls.count(("desktop", "start", "--detach")) == 1
    assert calls[-1][0] == "version" and now[0] == 4


def test_engine_deadline_and_progress(monkeypatch, desktop, capsys):
    now, _ = desktop
    monkeypatch.setattr(runtime, "docker", lambda *args, **kwargs: "")
    with pytest.raises(RuntimeError, match="90 秒内未就绪"):
        runtime.ensure_docker()
    assert now[0] == 90
    assert "已等待 10 秒" in capsys.readouterr().out


def test_stop_while_waiting_for_engine(desktop):
    (runtime.STATE / "stop").touch()
    with pytest.raises(InterruptedError, match="停止"):
        runtime.ensure_docker()


@pytest.mark.skipif(sys.platform != "win32", reason="复现 Windows 上 Compose 继承输出句柄")
def test_timeout_with_inherited_output(tmp_path):
    # 子进程持有标准输出。即使父进程已退出，也不能阻塞到子进程自行结束。
    marker = tmp_path / "child-started"
    child = "import time; time.sleep(8)"
    parent = ("import subprocess, sys, time, pathlib; "
              "subprocess.Popen([sys.executable, '-c', sys.argv[1]], stdout=sys.stdout); "
              "pathlib.Path(sys.argv[2]).touch(); time.sleep(10)")
    start = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        runtime._run_cli([sys.executable, "-c", parent, child, str(marker)], 1, stop_tree=True)
    assert marker.exists()
    assert time.monotonic() - start < 6
