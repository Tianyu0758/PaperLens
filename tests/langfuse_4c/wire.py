"""把刚生成的双轮样例转换为显式白名单 OTLP/HTTP JSON。只允许完整、符合预期的合成轨迹。"""

import json
import re
from collections import Counter

from app.observability import summarize

ENVIRONMENT = "paperlens-synthetic"
TYPES = {"agent": "agent", "generation": "generation", "tool": "tool", "retrieval": "retriever",
         "admission": "span", "execution": "span", "presentation": "span"}
# 发送范围刻意小于本地收集范围。新工具未经审核不能自动进入云端。
NAMES = {
    "admission": {"qa", "agent"}, "execution": {"qa", "agent"},
    "agent": {"main", "planner"},
    "generation": {"main_loop", "planner_loop", "plan_json", "qa_answer"},
    "tool": {"search_paper", "inspect_paper", "read_paper", "plan_presentation", "list_artifacts"},
    "retrieval": {"single"}, "presentation": {"validate", "save"},
}
FIELDS = {"kind", "name", "session", "trace_id", "span_id", "parent_id", "started_ns", "duration_ns",
          "status", "phase", "usage_state", "reply", "result", "strategy", "input_tokens",
          "output_tokens", "total_tokens"}
COUNTS = {"epoch", "wait_ms", "count", "papers", "http_ms", "round", "slides", "candidates"}
FLAGS = {"cache_hit", "reranked", "recovery", "queued"}
TRACES = {"agent": "PaperLens-4C-01-outline", "qa": "PaperLens-4C-02-qa"}


def _id(value, width):
    return type(value) is str and len(value) == width and re.fullmatch("[0-9a-f]+", value) and int(value, 16)


def validate(rows):
    if len(rows) != 27:
        raise ValueError("合成节点数不符")
    roots = {}
    parents = {}
    for row in rows:
        kind = row["kind"]
        if (row.keys() - FIELDS - COUNTS - FLAGS or row["name"] not in NAMES.get(kind, ())
                or row["status"] != ("completed" if kind == "execution" else "ok")
                or not _id(row["trace_id"], 32) or not _id(row["span_id"], 16)
                or not _id(row["session"], 32) or row["span_id"] in parents):
            raise ValueError("节点超出允许范围")
        for k in COUNTS & row.keys():
            if type(row[k]) is not int or not 0 <= row[k] <= 1_000_000:
                raise ValueError("计数无效")
        if any(type(row[k]) is not bool for k in FLAGS & row.keys()):
            raise ValueError("标记无效")
        if not all(type(row[k]) is int and 0 <= row[k] < 2**63 for k in ("started_ns", "duration_ns")):
            raise ValueError("时间无效")
        if kind == "generation" and (row["usage_state"] != "complete" or
                                     [row[k] for k in ("input_tokens", "output_tokens", "total_tokens")] != [17, 4, 21]):
            raise ValueError("仅允许固定模拟用量")
        if kind == "admission":
            if row["parent_id"] is not None or row["trace_id"] in roots:
                raise ValueError("接单节点重复")
            roots[row["trace_id"]] = row["name"]
        parents[row["span_id"]] = row

    if len({r["session"] for r in rows}) != 1 or sorted(roots.values()) != ["agent", "qa"]:
        raise ValueError("需要同一会话内的两轮任务")
    for row in rows:
        node = row
        visited = set()
        while node["kind"] != "admission":
            if node["span_id"] in visited:
                raise ValueError("节点循环引用")
            visited.add(node["span_id"])
            node = parents.get(node["parent_id"])
            if node is None or node["trace_id"] != row["trace_id"]:
                raise ValueError("父节点不在当前任务内")
    summary = summarize(rows)
    if (Counter(roots[r["trace_id"]] for r in rows) != {"agent": 22, "qa": 5}
            or summary["model_calls"] != 10 or summary["known_tokens"] != 210
            or summary["tool_calls"] != 7 or summary["cache_hits"] != 1):
        raise ValueError("轨迹偏离测试预期")
    return roots


def _attributes(fields):
    return [{"key": k, "value": {"stringValue": v}} for k, v in sorted(fields.items())]


def encode(rows):
    roots = validate(rows)
    return _payload(rows, roots)


def _payload(rows, roots, *, preview=False):
    """本地预览复用字段映射，云端入口仍必须通过固定双轮样本校验。"""
    spans = []
    for row in rows:
        kind = row["kind"]
        attrs = {
            "langfuse.trace.name": "PaperLens-5B-local" if preview else TRACES[roots[row["trace_id"]]],
            "langfuse.session.id": row["session"],
            "langfuse.environment": ENVIRONMENT,
            "langfuse.observation.type": TYPES.get(kind, "span"),
            "langfuse.observation.metadata.source": "synthetic",
            "langfuse.observation.metadata.status": row["status"],
        }
        extra = {"action","version","stage_count","stage_id","trigger","delivery","restored","reused"} if preview else set()
        for key in (COUNTS | FLAGS | extra) & row.keys():
            attrs["langfuse.observation.metadata." + key] = str(row[key]).lower()
        if kind == "generation" and row.get("usage_state") == "complete":
            attrs["langfuse.observation.usage_details"] = json.dumps(
                {"input": row["input_tokens"], "output": row["output_tokens"], "total": row["total_tokens"]})
        span = {"traceId": row["trace_id"], "spanId": row["span_id"], "kind": 1, "flags": 1,
                "name": kind + "/" + row["name"], "attributes": _attributes(attrs),
                "startTimeUnixNano": str(row["started_ns"]),
                "endTimeUnixNano": str(row["started_ns"] + row["duration_ns"]), "status": {"code": 1}}
        if row["parent_id"] is not None:
            span["parentSpanId"] = row["parent_id"]
        spans.append(span)
    return {"resourceSpans": [{
        "resource": {"attributes": _attributes({"service.name": "paperlens-synthetic"})},
        "scopeSpans": [{"scope": {"name": "paperlens-5b" if preview else "paperlens-4c"}, "spans": spans}],
    }]}
