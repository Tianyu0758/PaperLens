"""启动器的本地资源管理。复用已在运行的容器，退出时只停止本次启动的实例，保留数据卷。"""

import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryFile
import time

import httpx

from app.files.offline import Busy, file_lock

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / ".runtime"
HIDDEN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
SERVICES = {
    "retrieval": ("paperlens2", "retrieval", 5432),
    "queue": ("paperlens-qa", "queue", 6379),
    "grobid": ("paperlens2-parser", "grobid", 8070),
}


def port(name, default):
    value = int(os.getenv(name, str(default)))
    if not 1 <= value <= 65535:
        raise ValueError(f"{name} 端口不合法")
    return value


def check_port(number):
    with socket.socket() as sock:
        try:
            sock.bind(("127.0.0.1", number))
        except OSError:
            raise RuntimeError(f"本机端口 {number} 已被占用或无法绑定。请检查已启动的服务。") from None


def http_ok(url):
    try:
        with httpx.Client(timeout=1, trust_env=False) as client:
            return client.get(url).status_code == 200
    except httpx.HTTPError:
        return False


def locked(path):
    try:
        with file_lock(path):
            return False
    except Busy:
        return True


def _run_cli(command, timeout, *, stop_tree=False):
    """限制命令等待时间。Windows 上 Compose 子进程可能继承输出管道，使超时后的读取一直阻塞。"""
    with TemporaryFile() as output:
        proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=output,
                                stderr=subprocess.DEVNULL, creationflags=HIDDEN)
        try:
            code = proc.wait(timeout=timeout)
        except (subprocess.TimeoutExpired, KeyboardInterrupt):
            # 只清理本次 Compose 命令的进程树，不能连带关闭它启动的 Docker Desktop。
            if stop_tree and sys.platform == "win32" and proc.poll() is None:
                try:
                    subprocess.run(["taskkill.exe", "/PID", str(proc.pid), "/T", "/F"],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, creationflags=HIDDEN, timeout=4)
                except (OSError, subprocess.SubprocessError):
                    pass
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=3)
            raise
        if code:
            raise subprocess.CalledProcessError(code, command)
        output.seek(0)
        return output.read().decode("utf-8", errors="replace").strip()


def docker(*args, timeout=25):
    try:
        return _run_cli(["docker", *args], timeout, stop_tree=args[0] == "compose")
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"Docker {args[0]} 操作超时（{timeout} 秒）。请检查 docker ps 是否能正常返回。") from None
    except (OSError, subprocess.SubprocessError):
        # Compose 诊断可能包含环境变量，不把原始命令输出复制到日志。
        raise RuntimeError("Docker 操作失败，请检查 Docker Desktop、Compose、镜像及端口。") from None


def _check_engine(timeout):
    if not docker("version", "--format", "{{.Server.Version}}", timeout=timeout):
        raise RuntimeError("Docker 引擎未返回服务端版本。")


def ensure_docker():
    if not shutil.which("docker"):
        raise RuntimeError("没有找到 docker，请先安装 Docker Desktop。")
    print("检查 Docker 引擎 …", flush=True)
    try:
        _check_engine(6)
        return
    except RuntimeError:
        if sys.platform != "win32":
            raise

    print("正在启动 Docker Desktop，最多等待 90 秒 …", flush=True)
    start = time.monotonic()
    try:
        docker("desktop", "start", "--detach", timeout=10)
    except RuntimeError:
        print("Docker Desktop 未确认启动，请检查桌面程序。继续等待引擎响应 …", flush=True)
    # Desktop 接受启动命令后，仍需确认引擎能实际处理请求。
    next_notice = 10
    while (elapsed := time.monotonic() - start) < 90:
        if (STATE / "stop").exists():
            raise InterruptedError("收到停止请求。")
        if elapsed >= next_notice:
            print(f"等待 Docker 引擎响应 … 已等待 {int(elapsed)} 秒（上限 90 秒）", flush=True)
            next_notice += 10
        try:
            _check_engine(min(4, 90 - elapsed))
            return
        except RuntimeError:
            time.sleep(max(0, min(2, start + 90 - time.monotonic())))
    raise RuntimeError("Docker 引擎在 90 秒内未就绪。请重启 Docker Desktop，"
                       "确认 docker version 能显示 Server 后再运行 .\\PaperLens.cmd start。")


def start_container(stack, name, number):
    project, file, inner = SERVICES[name]
    suffix = os.getenv("PAPERLENS_STACK_ID")
    if suffix:
        project += "-" + suffix
    cmd = ("compose", "-p", project, "-f", str(ROOT / f"compose.{file}.yaml"))
    # 通过具体容器 ID 确认归属。已有容器不重建，也不按端口停止服务。
    label = {"retrieval": "PostgreSQL", "queue": "Redis", "grobid": "Grobid"}[name]
    print(f"检查 {label} 容器状态 …", flush=True)
    running = docker(*cmd, "ps", "-q", "--status", "running", name, timeout=12)
    started = ""
    if not running:
        check_port(number)
        print(f"启动 {label}，等待容器健康检查 …", flush=True)
        try:
            docker(*cmd, "up", "-d", "--no-recreate", "--wait", "--wait-timeout", "100", name, timeout=260)
        finally:
            started = docker(*cmd, "ps", "-q", "--status", "running", name, timeout=12)
            if started:
                stack.callback(docker, "stop", "--time", "12", started)
    ident = running or started
    if not ident or docker("port", ident, f"{inner}/tcp") != f"127.0.0.1:{number}":
        raise RuntimeError(f"{name} 的映射与 127.0.0.1:{number} 不一致，请核对已有容器。")
    print(f"{name}  127.0.0.1:{number}  " + ("复用，保持运行" if running else "随工作台停止"))
    return ident


def model_files():
    """优先使用环境变量和项目内权重，允许本机持久指定外部权重与 WSL 解释器。"""
    path = STATE / "models.json"
    settings = {}
    if path.is_file():
        try:
            settings = json.loads(path.read_text(encoding="utf-8-sig"))
        except ValueError:
            raise ValueError("请检查 .runtime/models.json 的 JSON 格式。") from None
        if not isinstance(settings, dict) or any(
            key not in {"directory", "wsl_python"} or not isinstance(value, str) or not value.strip()
            for key, value in settings.items()
        ):
            raise ValueError(".runtime/models.json 仅支持 directory 和 wsl_python 两个路径字符串。")
    local = ROOT / "models"
    directory = os.getenv("PAPERLENS_MODELS_DIR")
    if not directory and not (local / "Qwen3-Embedding-0.6B/model.safetensors").is_file():
        directory = settings.get("directory")
    folder = (ROOT / directory).resolve() if directory else local
    for model in ("Qwen3-Embedding-0.6B", "Qwen3-Reranker-0.6B"):
        if not (folder / model / "model.safetensors").is_file():
            raise RuntimeError(f"缺少 {model} 权重，请设置 PAPERLENS_MODELS_DIR。")
    wsl_python = os.getenv("PAPERLENS_WSL_PYTHON")
    if not wsl_python and not os.getenv("PAPERLENS_MODEL_PYTHON"):
        wsl_python = settings.get("wsl_python")
    return folder, wsl_python


def models_command(number, folder, wsl_python):
    """可用独立 Windows Python，或明确指定的 WSL Python。两个运行环境均只读本地权重。"""
    if wsl_python:
        command = ["wsl.exe"]
        if os.getenv("PAPERLENS_WSL_DISTRO"):
            command += ["-d", os.environ["PAPERLENS_WSL_DISTRO"]]
        command += ["--cd", str(ROOT), "--exec"]
        # wsl.exe 的代理告警可能用 UTF-16 写到 stderr。只按 UTF-8 解码 Linux 输出的路径。
        path = subprocess.check_output([*command, "wslpath", "-a", "-u", str(folder)],
                                       timeout=25, stderr=subprocess.PIPE,
                                       creationflags=HIDDEN).decode("utf-8").strip()
        command.append(wsl_python)
    else:
        default = ROOT / ".venv-models" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        python = os.getenv("PAPERLENS_MODEL_PYTHON") or str(default)
        if not Path(python).is_file() and not shutil.which(python):
            raise RuntimeError("未找到推理环境，请准备 .venv-models 或指定模型 Python，详见部署说明第 3 节。")
        command = [python]
        path = str(folder)
    return [*command, "-B", "-u", "-m", "scripts.service", "models", path, str(number)]


def finish(proc):
    if proc.stdin:
        proc.stdin.close()
    try:
        proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        proc.terminate()
        proc.wait(timeout=10)


def launch(stack, role, command=None):
    print(f"启动 {role} …")
    env = dict(os.environ)
    if role == "models":
        for key in ("PAPERLENS_PG_PASSWORD", "PAPERLENS_REDIS_PASSWORD"):
            env.pop(key, None)
    with (STATE / (role + ".log")).open("wb") as log:
        proc = subprocess.Popen(command or [sys.executable, "-B", "-X", "utf8", "-u", "-m", "scripts.service", role],
                                env=env, cwd=ROOT, stdin=subprocess.PIPE, stdout=log,
                                stderr=subprocess.STDOUT, creationflags=HIDDEN)
    stack.callback(finish, proc)
    return proc


def check_children(processes):
    for role, proc in processes.items():
        if proc.poll() is not None:
            raise RuntimeError(f"{role} 已退出，请查看 .runtime/{role}.log。")


def wait_ready(role, check, processes, timeout=45):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if (STATE / "stop").exists():
            raise InterruptedError("收到停止请求。")
        check_children(processes)
        if check():
            return
        time.sleep(.35)
    raise RuntimeError(f"{role} 启动超时，请查看 .runtime 或对应服务的日志。")
