"""本轮论文只读结果与循环检测。主助手和规划助手共享结果，各自判断是否有新进展。"""

import hashlib
import json
from collections import OrderedDict


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).digest()


class ToolReads:
    """每个研究任务单独创建。序列化后存放，避免论文代号替换、引用编号污染底稿。"""

    def __init__(self, max_bytes=2*1024*1024, max_entries=32):
        self.limit, self.entries = max_bytes, max_entries
        self.size = 0
        self.data = OrderedDict()

    def key(self, name, params, rows, processor):
        search = name in ("search_library", "search_paper")
        scope = [(pid, row.active_ingestion_id, row.title, row.embedding_model if search else None)
                 for pid, row in rows.items()]
        return digest([name, params, scope, processor.model if search else None])

    def get(self, key):
        if key in self.data:
            self.data.move_to_end(key)
            return json.loads(self.data[key])
        return None

    def put(self, key, result):
        if result.get("warnings") or result.get("ok") is False:
            return
        raw = json.dumps(result, ensure_ascii=False).encode()
        if len(raw) > self.limit:
            return
        self.size -= len(self.data.pop(key, b""))
        self.data[key] = raw
        self.size += len(raw)
        while self.size > self.limit or len(self.data) > self.entries:
            self.size -= len(self.data.popitem(last=False)[1])


class Progress:
    """只有整轮都是已成功且结果相同的只读操作才计重复，不阻断同批的新增请求。"""

    def __init__(self):
        self.seen = set()
        self.repeats = 0

    def observe(self, batch):
        if batch and all(item in self.seen for item in batch):
            self.repeats += 1
        else:
            self.repeats = 0
        self.seen.update(item for item in batch if item is not None)
        return self.repeats
