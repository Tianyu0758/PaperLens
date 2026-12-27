"""在数据库之外保管主密钥。每个 API Key 的密文绑定账号、配置及完整服务地址。"""

import json
import os
import re
import stat
import subprocess
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.accounts.auth import AuthError

VERSION = 1


def default_key_path() -> Path:
    if os.name == "nt":
        root = Path(os.environ["LOCALAPPDATA"])
    else:
        root = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return root / "PaperLens2.0" / "secrets" / "model-v1.key"


def unavailable() -> AuthError:
    return AuthError(503, "密钥文件不可用或密文校验失败，请检查原主密钥及其权限。")


def _windows_owner_only(path: Path) -> None:
    # 新建文件还是空的，去掉继承权限并只授予当前进程账号访问权限后再填入密钥。
    system = Path(os.environ["SystemRoot"]) / "System32"
    options = dict(check=True, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
    who = subprocess.run([system / "whoami.exe", "/user", "/fo", "csv", "/nh"], **options)
    sid = re.search(rb"S-1-[0-9-]+", who.stdout)
    if not sid:
        raise unavailable()
    subprocess.run([system / "icacls.exe", path, "/inheritance:r", "/grant:r",
                    "*" + sid[0].decode("ascii") + ":F"], **options)


class KeyStore:
    def __init__(self, path: Path):
        self.path = path

    def _load(self, *, create: bool = False) -> AESGCM:
        try:
            if create and not self.path.exists():
                self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                # 调用方持有首次写入的数据库事务。绝不截断或替换已有文件。
                with self.path.open("xb") as output:
                    if os.name == "nt":
                        _windows_owner_only(self.path)
                    else:
                        os.fchmod(output.fileno(), 0o600)
                    output.write(AESGCM.generate_key(bit_length=256))
                    output.flush()
                    os.fsync(output.fileno())
            info = self.path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_size != 32:
                raise unavailable()
            if os.name != "nt" and info.st_mode & 0o077:
                raise unavailable()
            key = self.path.read_bytes()
            if len(key) != 32:
                raise unavailable()
            return AESGCM(key)
        except (OSError, subprocess.SubprocessError):
            raise unavailable() from None

    @staticmethod
    def _binding(user_id: str, config_id: str, base_url: str) -> bytes:
        return json.dumps([VERSION, user_id, config_id, base_url], separators=(",", ":")).encode()

    def seal(self, api_key: str, user_id: str, config_id: str, base_url: str, *, first: bool) -> bytes:
        nonce = os.urandom(12)
        cipher = self._load(create=first)
        return nonce + cipher.encrypt(nonce, api_key.encode(), self._binding(user_id, config_id, base_url))

    def unseal(self, row) -> str:
        blob = row["api_key_ciphertext"]
        if row["key_version"] != VERSION or not isinstance(blob, bytes) or len(blob) < 29:
            raise unavailable()
        aad = self._binding(row["user_id"], row["config_id"], row["base_url"])
        try:
            return self._load().decrypt(blob[:12], blob[12:], aad).decode()
        except (InvalidTag, ValueError):
            raise unavailable() from None
