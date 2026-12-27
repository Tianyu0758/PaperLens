"""单机角色与离线维护互斥。共享旧锁兼容旧工作台，各角色再独占自己的锁。"""

import errno
import os
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path

ROLES = ("api", "agent", "rag")


class Busy(RuntimeError):
    """进程仍在使用目录，不能启动第二个实例或执行离线操作。"""


if os.name == "nt":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class _Overlapped(ctypes.Structure):
        _fields_ = [("internal", ctypes.c_size_t), ("high", ctypes.c_size_t),
                    ("offset", wintypes.DWORD), ("offset_high", wintypes.DWORD),
                    ("event", wintypes.HANDLE)]

    _try_lock = ctypes.WinDLL("kernel32", use_last_error=True).LockFileEx
    _try_lock.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                          wintypes.DWORD, ctypes.POINTER(_Overlapped)]
    _try_lock.restype = wintypes.BOOL

    def _acquire(stream, shared):
        # FAIL_IMMEDIATELY = 1，EXCLUSIVE_LOCK = 2。在旧版 msvcrt 锁的第一个字节上协调。
        if _try_lock(msvcrt.get_osfhandle(stream.fileno()), 1 if shared else 3,
                     0, 1, 0, ctypes.byref(_Overlapped())):
            return True
        code = ctypes.get_last_error()
        if code == 33:  # ERROR_LOCK_VIOLATION
            return False
        raise ctypes.WinError(code)
else:
    import fcntl

    def _acquire(stream, shared):
        try:
            mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
            fcntl.flock(stream, mode | fcntl.LOCK_NB)
            return True
        except OSError as exc:
            if exc.errno not in (errno.EAGAIN, errno.EACCES):
                raise
            return False


@contextmanager
def file_lock(path: Path, *, shared=False, timeout=0):
    """关闭文件句柄即释放，不删除锁文件，避免同一路径产生两个不同锁。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    end = time.monotonic() + timeout
    with path.open("a+b") as stream:
        while not _acquire(stream, shared):
            if time.monotonic() >= end:
                raise Busy("工作台、Worker 或维护任务正在使用该资源，请稍后重试。")
            time.sleep(0.02)
        yield


def _check_restore(root):
    if (root / "restore.pending").exists():
        raise Busy("恢复未完成，请检查副本。")


@contextmanager
def role_lock(database: Path, role: str):
    """进程存活期间持有。各入口另须核验两库版本后才能启动业务。"""
    if role not in ROLES:
        raise ValueError("未知进程角色")
    path = database.resolve()
    with file_lock(path.with_suffix(".workbench.lock"), shared=True), file_lock(
            path.parent / ".locks" / (role + ".lock")):
        _check_restore(path.parent)
        yield


@contextmanager
def exclusive(database: Path):
    """离线维护需独占整个目录，部分获取失败时立即释放所有已取得的锁。"""
    path = database.resolve()
    with ExitStack() as stack:
        stack.enter_context(file_lock(path.with_suffix(".workbench.lock")))
        for role in ROLES:
            stack.enter_context(file_lock(path.parent / ".locks" / (role + ".lock")))
        _check_restore(path.parent)
        yield
