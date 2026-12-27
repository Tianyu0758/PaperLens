"""账号与论文共用的同机分槽锁。相同资源跨进程落入相同槽位，线程内嵌套只加一次文件锁。"""

from contextlib import contextmanager, ExitStack
from hashlib import sha256
from threading import local

from .offline import file_lock

_held = local()


class ResourceLocks:
    def __init__(self, directory, group):
        self.root = directory.resolve() / ".locks" / group

    def path(self, *parts):
        digest = sha256("\0".join(parts).encode()).digest()
        return self.root / f"{digest[0] % 64:02d}.lock"

    @contextmanager
    def _acquire(self, path):
        # 不跨 await 持有。不同线程使用独立文件句柄，操作系统也对同一进程的不同句柄互斥。
        if not hasattr(_held, "paths"):
            _held.paths = set()
        if path in _held.paths:
            yield
            return
        with file_lock(path, timeout=15):
            _held.paths.add(path)
            try:
                yield
            finally:
                _held.paths.remove(path)

    def one(self, *parts):
        return self._acquire(self.path(*parts))

    @contextmanager
    def many(self, owner, ids):
        # 对实际槽排序，两个不同的论文集合即使撞槽也保持一致顺序。
        with ExitStack() as stack:
            for path in sorted({self.path(owner, pid) for pid in ids}):
                stack.enter_context(self._acquire(path))
            yield
