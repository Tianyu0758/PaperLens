"""隔离密码哈希、Cookie 凭证生成与单进程限速，避免把明文交给存储层。"""

import hashlib
import secrets
import time
from collections import deque
from threading import BoundedSemaphore, Lock

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from argon2.low_level import Type

_hasher = PasswordHasher(time_cost=3, memory_cost=32768, parallelism=1, type=Type.ID)
_slots = BoundedSemaphore(4)
_dummy = _hasher.hash(secrets.token_urlsafe(32))


def hash_password(password: str) -> str:
    with _slots:
        return _hasher.hash(password)


def matches(encoded: str | None, password: str) -> bool:
    # 不存在的账号也要执行一次哈希校验，登录失败只对外给一种提示。
    with _slots:
        try:
            return _hasher.verify(encoded or _dummy, password) and encoded is not None
        except (VerificationError, InvalidHashError):
            return False


def new_token() -> str:
    return secrets.token_urlsafe(32)


def digest(token: str | None) -> str | None:
    if not token or len(token) != 43 or not token.isascii():
        return None
    return hashlib.sha256(token.encode("ascii")).hexdigest()


class RateLimiter:
    """单机滑动窗口，所有用户输入均在语法校验后计入。按来源先限流，防止无限新增用户名。"""

    def __init__(self, window: int = 60):
        self.window = window
        self._lock = Lock()
        self._entries: dict[tuple[str, str], deque[float]] = {}

    def allow(self, key: tuple[str, str], limit: int) -> bool:
        now = time.monotonic()
        with self._lock:
            cutoff = now - self.window
            self._entries = {k: q for k, q in self._entries.items() if q[-1] > cutoff}
            times = self._entries.setdefault(key, deque())
            while times and times[0] <= cutoff:
                times.popleft()
            if len(times) >= limit:
                return False
            times.append(now)
            return True
