"""仅向无网络的临时 Docker 容器发送计算脚本。容器不挂载工作台目录，只接收有限的文本及数据文件。"""

import asyncio
import base64
import json
import os
import re
import subprocess
from uuid import uuid4

# 此段程序由容器内的 Python 运行。只从隔离的临时目录打包普通数据文件。
COLLECT = """
import sys, pathlib, json, base64, subprocess, tempfile
root = pathlib.Path('/tmp/job')
root.mkdir()
with tempfile.TemporaryFile() as log:
    result = subprocess.run([sys.executable, '-I', '-'], cwd=root, stdin=sys.stdin.buffer,
                            stdout=log, stderr=subprocess.DEVNULL, timeout=25)
    log.seek(0)
    text = log.read(8000).decode('utf-8', 'replace')
files = []
if result.returncode == 0:
    for p in root.iterdir():
        ext = p.suffix.lower()
        if ext in {'.png','.csv','.json','.txt'} and not p.is_symlink() and p.is_file() and 0 < p.stat().st_size <= 2000000:
            files.append([ext, base64.b64encode(p.read_bytes()).decode('ascii')])
        if len(files) == 4:
            break
print(json.dumps(dict(ok=result.returncode==0, stdout=text, files=files)))
"""


class SandboxUnavailable(Exception):
    """工具层将此异常转换为不包含本机路径或容器信息的提示。"""


def _run(code):
    image = os.environ.get("PAPERLENS_PYTHON_IMAGE", "python:3.12-slim")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,180}", image):
        raise SandboxUnavailable()
    name = "paperlens2-" + uuid4().hex
    cmd = ["docker", "run", "-i", "--rm", "--pull=never", "--name", name, "--network=none",
           "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges:true", "--user=65532:65532",
           "--pids-limit=64", "--memory=512m", "--cpus=0.5", "--tmpfs=/tmp:rw,noexec,nosuid,size=64m,mode=1777",
           "--workdir=/tmp", "--entrypoint=python", image, "-I", "-c", COLLECT]
    options = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0), "stderr": subprocess.DEVNULL}
    try:
        process = subprocess.run(cmd, input=code.encode(), stdout=subprocess.PIPE, timeout=32, **options)
    except subprocess.TimeoutExpired:
        try:
            subprocess.run(["docker","rm","-f",name], stdout=subprocess.DEVNULL, timeout=5, **options)
        except (OSError, subprocess.TimeoutExpired):
            pass
        raise SandboxUnavailable() from None
    except OSError:
        raise SandboxUnavailable() from None
    if process.returncode or len(process.stdout) > 12000000:
        raise SandboxUnavailable()
    try:
        payload = json.loads(process.stdout)
        if not isinstance(payload["stdout"], str) or len(payload["files"]) > 4:
            raise ValueError
        if payload["ok"] is not True:
            return {"ok":False, "error":"计算未完成，请核对代码和容器内依赖。"}, []
        files = []
        for ext, encoded in payload["files"]:
            kind = {".png":"chart", ".json":"data", ".txt":"text", ".csv":"csv"}[ext]
            raw = base64.b64decode(encoded, validate=True)
            if not 0 < len(raw) <= 2000000:
                raise ValueError
            if kind == "chart":
                if not raw.startswith(b"\x89PNG\r\n\x1a\n"):
                    raise ValueError
            else:
                raw.decode("utf-8")
                if kind == "data":
                    json.loads(raw)
            files.append((kind, "calculation-" + uuid4().hex[:10], raw))
        return {"ok":True, "stdout":payload["stdout"][:8000]}, files
    except (TypeError, KeyError, ValueError, RecursionError):
        raise SandboxUnavailable() from None


async def execute(code):
    return await asyncio.to_thread(_run, code)
