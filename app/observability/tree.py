"""按父节点和开始时间展示本地调用树。只展示固定指标，不打印内部标识或业务内容。"""

from collections import defaultdict

from .usage import latest


def format_tree(records):
    """接收内存快照或合并后的测试记录。父节点丢失时保留子树并标注。"""
    nodes = latest(records)
    children = defaultdict(list)
    for row in sorted(nodes.values(), key=lambda r: r["started_ns"]):
        parent = row["trace_id"], row["parent_id"]
        children[parent if parent in nodes else None].append(row)

    lines = []

    def visit(parent=None, indent=""):
        for row in children[parent]:
            ns = row["duration_ns"]
            label = "未结束" if ns is None else f"{ns/1e6:.1f} ms"
            if parent is None and row["parent_id"]:
                label += " 缺少父节点"
            data = [f"{k}={row[k]}" for k in ("epoch", "wait_ms", "reply", "usage_state", "total_tokens",
                                              "action", "delivery", "version", "stage_count", "stage_id",
                                              "trigger", "restored", "cache_hit", "reused", "check", "error") if k in row]
            if row["name"] in ("search_paper","search_library") and "count" in row and row["status"]=="ok":
                data.append(f"hits={row['count']}")
            lines.append(" ".join([indent + row["kind"] + "/" + row["name"], row["status"], label, *data]))
            visit((row["trace_id"], row["span_id"]), indent + "  ")

    visit()
    return "\n".join(lines)
