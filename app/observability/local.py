"""4B 本地调用树。只在显式注入收集器的应用中启用，无网络、文件、日志或业务库写入。"""

import asyncio
import secrets
import time
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from hashlib import blake2b
from threading import Lock

from .usage import normalize_usage, summarize


_NAMES = {
    "admission": {"qa", "agent"},
    "execution": {"qa", "agent"},
    "routing": {"direct", "rule", "model", "reuse"},
    "plan": {"create", "load", "replan"},
    "recovery": {"checkpoint", "research", "draft", "html", "report"},
    "agent": {"main", "planner"},
    "generation": {"main_loop", "planner_loop", "plan_json", "plan_repair",
                   "qa_keywords", "qa_answer", "history_summary", "routing"},
    "tool": {"search_paper", "search_library", "read_paper", "inspect_paper", "list_papers",
             "list_artifacts", "read_artifact", "execute_python", "plan_presentation",
             "render_presentation", "preview_presentation"},
    "retrieval": {"single", "multi"},
    "batch": {"embedding", "rerank"},
    "presentation": {"validate", "save", "render", "inspect", "resume"},
}
_ENUMS = {
    "action": {"start", "follow_up", "resume", "revise", "render", "status", "clarify"},
    "delivery": {"answer", "outline", "html", "inherit"},
    "trigger": {"inspection", "compute", "delivery"},
    "stage_id": {"inspect","evidence","evidence_2","evidence_3","draft","render","preview"},
    "status": {"ok", "failed", "cancelled", "interrupted", "needs_confirmation",
               "completed", "unknown", "rejected"},
    "error": {"timeout", "config_changed", "key_unavailable", "paper_changed", "rag_unavailable",
              "summary_failed", "agent_repeated", "agent_limit", "agent_incomplete", "agent_output",
              "stage_tool", "stage_evidence", "route_invalid", "route_changed", "replan_limit", "context_budget",
              "graph_conflict", "graph_unavailable",
              "sandbox_unavailable", "unknown_call", "storage_full", "provider_error", "page_scope",
              "interrupted", "unauthorized", "insufficient_balance", "insufficient_quota", "rate_limited",
              "invalid_response", "network_error", "request_rejected", "redirect", "blocked_address",
              "not_found", "cancelled", "internal_error", "invalid_args", "tool_failed"},
    "phase": {"preflight", "sending", "response"},
    "usage_state": {"missing", "partial", "complete", "invalid", "conflict"},
    "reply": {"tools", "text"},
    "check": {"passed", "needs_revision", "unavailable"},
    "strategy": {"compare", "discover", "locate"},
    "result": {"evidence_missing", "evidence_found"},
}
_COUNTS = {"epoch", "wait_ms", "http_ms", "count", "papers", "batch_size", "candidates",
           "round", "input_tokens", "output_tokens", "total_tokens", "cached_tokens",
           "reasoning_tokens", "issues", "slides", "version", "stage_count", "restored"}
_FLAGS = {"cache_hit", "reused", "invalid_detail", "reranked", "queued", "recovery"}
_current = ContextVar("paperlens_observation", default=None)


class MemoryCollector:
    """有上限的内存记录。独立测试进程可显式共享本轮随机 namespace 以还原父子关系。"""

    def __init__(self, capacity=4096, *, namespace=None):
        self.namespace = namespace if namespace is not None else secrets.token_bytes(32)
        if not isinstance(self.namespace, bytes) or not 16 <= len(self.namespace) <= 64:
            raise ValueError("测试命名空间需要 16 至 64 字节")
        if type(capacity) is not int or capacity < 1:
            raise ValueError("收集容量必须是正整数")
        self.capacity = capacity
        # 只校准一次墙钟。Windows 上两个相邻事件可能读到相同墙钟刻度，排序依赖单调时钟。
        self._wall_origin = time.time_ns() - time.perf_counter_ns()
        self._lock = Lock()
        self._rows = {}
        self.dropped = 0

    def _alias(self, domain, value, size):
        return blake2b(value.encode(), person=domain, key=self.namespace, digest_size=size).hexdigest()

    def _append(self, row):
        with self._lock:
            key = (row["trace_id"], row["span_id"])
            if key not in self._rows and len(self._rows) >= self.capacity:
                self.dropped += 1
                return False
            self._rows[key] = row
            return True

    def _record(self, row):
        try:
            return self._append(row)
        except Exception:
            # 观测写入失败不能导致重试付费请求，也不记录异常原文。
            with self._lock:
                self.dropped += 1
            return False

    def snapshot(self):
        with self._lock:
            return [row.copy() for row in self._rows.values()]

    def summary(self):
        with self._lock:
            rows, dropped = list(self._rows.values()), self.dropped
        result = summarize(rows)
        return dict(result, dropped=dropped, incomplete=bool(dropped) or result["incomplete"])


class _Node:
    def __init__(self, collector, kind, name, parent, identity, start=None):
        self.collector = collector
        self.retained = True
        self.start = start or time.perf_counter_ns()
        self.row = dict(identity, kind=kind, name=name, parent_id=parent, status="ok",
                        started_ns=collector._wall_origin + self.start)
        if kind == "generation":
            self.row["usage_state"] = "missing"
        if kind == "execution":
            self.row["status"] = "unknown"

    def set(self, **values):
        for key, value in values.items():
            if ((key in _ENUMS and type(value) is str and value in _ENUMS[key])
                    or (key in _COUNTS and type(value) is int and 0 <= value < 2**63)
                    or (key in _FLAGS and type(value) is bool)):
                self.row[key] = value

    def finish(self):
        self.row["duration_ns"] = time.perf_counter_ns() - self.start
        if self.retained:
            self.collector._record(self.row.copy())


def _identity(collector, sid, rid):
    return {"session": collector._alias(b"session", sid, 16),
            "trace_id": collector._alias(b"trace", rid, 16),
            "span_id": collector._alias(b"admit", rid, 8)}


def admitted(collector, sid, rid, mode, start):
    """只在接单事务提交且确实新建任务后发布，重复请求不建树。"""
    if collector is None:
        return
    try:
        if mode in _NAMES["admission"]:
            _Node(collector, "admission", mode, None, _identity(collector, sid, rid), start).finish()
    except Exception:
        collector.dropped += 1


@contextmanager
def _activate(node):
    if node:
        # 子步骤可能先结束。先登记父节点，再原位更新，异常退出时仍可辨认未完成的步骤。
        node.retained = node.collector._record(dict(node.row, status="unknown", duration_ns=None))
    token = _current.set(node)
    try:
        yield
    except BaseException as exc:
        if node:
            if isinstance(exc, asyncio.CancelledError):
                node.set(status="interrupted")
            else:
                code = exc.args[0] if exc.args else None
                node.set(status="failed", error="internal_error")
                node.set(error="timeout" if isinstance(exc, TimeoutError) else code)
        raise
    finally:
        _current.reset(token)
        if node:
            node.finish()


@contextmanager
def execution(collector, job):
    """仅成功领取的执行进入这里。接管沿用任务标识，执行节点独立。"""
    node = None
    if collector is not None:
        try:
            keys = _identity(collector, job["session_id"], job["run_id"])
            parent = keys["span_id"]
            keys["span_id"] = secrets.token_hex(8)
            if job["mode"] in _NAMES["execution"]:
                node = _Node(collector, "execution", job["mode"], parent, keys)
                lease = job.get("lease")
                epoch = lease.epoch if lease else 1
                node.set(epoch=epoch, queued=bool(lease), recovery=epoch > 1)
                if epoch == 1 and job.get("started_at"):
                    delta = datetime.fromisoformat(job["started_at"]) - datetime.fromisoformat(job["created_at"])
                    node.set(wait_ms=int(delta.total_seconds() * 1000))
        except Exception:
            collector.dropped += 1
    with _activate(node):
        yield


@contextmanager
def observe(kind, name, **values):
    parent = _current.get()
    if parent is None:
        yield
        return
    node = None
    try:
        if name in _NAMES.get(kind, ()):
            keys = dict(session=parent.row["session"], trace_id=parent.row["trace_id"],
                        span_id=secrets.token_hex(8))
            node = _Node(parent.collector, kind, name, parent.row["span_id"], keys)
            node.set(**values)
    except Exception:
        parent.collector.dropped += 1
    with _activate(node):
        yield


def mark(**values):
    node = _current.get()
    if node:
        node.set(**values)


def mark_usage(raw):
    node = _current.get()
    if node and node.row["kind"] == "generation":
        node.set(**normalize_usage(raw))
