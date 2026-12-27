"""在 Windows 当前用户下录入专用测试项目凭据。只保留 DPAPI 加密文件，不打印或传递命令行密钥。"""

import getpass
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import urlsplit
import warnings

HOSTS = {"jp.cloud.langfuse.com", "cloud.langfuse.com", "us.cloud.langfuse.com"}


def project_url(url):
    parts = urlsplit(url.strip())
    match = re.match(r"^/project/([a-zA-Z0-9_-]{6,100})(?:/|$)", parts.path)
    if parts.scheme != "https" or parts.netloc not in HOSTS or not match:
        raise ValueError("请粘贴浏览器中测试项目的完整网址，网址中需要包含 /project/项目ID。")
    return "https://" + parts.netloc, match[1]


def location():
    if os.name != "nt":
        raise RuntimeError("本机凭据入口仅用于 Windows。")
    return Path(os.environ["LOCALAPPDATA"]) / "PaperLens" / "langfuse-4c.dpapi"


def _protect(data, *, decrypt=False):
    # 使用固定的 PowerShell 代码，数据只经过子进程的标准输入输出管道。
    action = "Unprotect" if decrypt else "Protect"
    command = (
        "$ErrorActionPreference='Stop'; Add-Type -AssemblyName System.Security; "
        "$buffer=[IO.MemoryStream]::new(); [Console]::OpenStandardInput().CopyTo($buffer); "
        f"$result=[Security.Cryptography.ProtectedData]::{action}($buffer.ToArray(),$null,"
        "[Security.Cryptography.DataProtectionScope]::CurrentUser); "
        "[Console]::OpenStandardOutput().Write($result,0,$result.Length)"
    )
    program = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    process = subprocess.run([str(program), "-NoProfile", "-NonInteractive", "-Command", command],
                             input=data, capture_output=True, timeout=15, creationflags=subprocess.CREATE_NO_WINDOW)
    if process.returncode or not process.stdout:
        raise RuntimeError("Windows 无法处理凭据，请使用当前登录账号重新配置。")
    return process.stdout


def _validate(url, secret):
    origin, project = project_url(url)
    if not isinstance(secret, str) or not re.fullmatch(r"sk-lf-[a-zA-Z0-9_.-]{12,300}", secret):
        raise ValueError("需要完整的项目 Secret Key，开头为 sk-lf-。请勿输入 Public Key。")
    # 隐藏输入时可能连续粘贴。只合并完全相同的完整副本，不猜测或尝试不同的密钥。
    if secret.count("sk-lf-") > 1:
        repeated = re.fullmatch(r"(sk-lf-[a-zA-Z0-9_.-]{12,}?)\1+", secret)
        if repeated is None or repeated[1].count("sk-lf-") != 1:
            raise ValueError("检测到多段不同的密钥，请重新录入一对项目密钥。")
        secret = repeated[1]
    return origin, project, secret


def _public_key(value):
    if not isinstance(value, str) or not re.fullmatch(r"pk-lf-[a-zA-Z0-9_.-]{12,300}", value):
        raise ValueError("请使用同一行的完整 Public Key，以 pk-lf- 开头。")
    return value


def load():
    data = json.loads(_protect(location().read_bytes(), decrypt=True))
    result = _validate(data["project"], data["secret"])
    if data.get("public"):
        return (*result, _public_key(data["public"]))
    return result


def save(url, secret, public=None):
    origin, project, secret = _validate(url, secret)
    safe_url = f"{origin}/project/{project}"
    data = {"project": safe_url, "secret": secret}
    if public is not None:
        data["public"] = _public_key(public)
    encrypted = _protect(json.dumps(data).encode())
    path = location()
    path.parent.mkdir(exist_ok=True, parents=True)
    staged = path.with_suffix(".new")
    staged.write_bytes(encrypted)
    staged.replace(path)


def main():
    if not sys.stdin.isatty():
        raise RuntimeError("请在本机交互式 PowerShell 终端运行。")
    print("PaperLens 4C · 仅配置合成任务专用项目。此命令不会发送数据。")
    if sys.argv[1:] == ["--public-key"]:
        origin, project, secret = load()[:3]
        public = input("在同一项目的 API Keys 列表复制对应的 Public Key（pk-lf- 开头），粘贴后按回车 ").strip()
        save(f"{origin}/project/{project}", secret, public)
        print("已补充 Public Key，原 Secret Key 保留。")
        return
    if location().exists() and input("已有配置，输入 YES 替换，其他键退出 ").strip() != "YES":
        return
    url = input("粘贴浏览器中 Langfuse 测试项目的完整网址，回车 ").strip()
    project_url(url)
    public = _public_key(input("粘贴 Public Key（pk-lf- 开头），回车 ").strip())
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        secret = getpass.getpass("粘贴项目 Secret Key（输入不显示），回车 ").strip()
    save(url, secret, public)
    print("已加密保存到当前 Windows 账号。无需把密钥发给任何人。")


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, ValueError) as error:
        raise SystemExit(str(error)) from None
    except (OSError, EOFError, KeyboardInterrupt, getpass.GetPassWarning, subprocess.SubprocessError):
        raise SystemExit("录入未完成，请在本机终端重试。") from None
