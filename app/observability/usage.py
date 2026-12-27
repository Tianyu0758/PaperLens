"""校验服务商用量，只汇总唯一的模型请求。缺失、冲突与服务商明确返回零分开处理。"""


def _number(value):
    return type(value) is int and 0 <= value <= 2**63 - 1


def normalize_usage(raw):
    """处理兼容 Chat Completions 的 usage。缓存和推理是明细，不再加进总量。"""
    if raw is None:
        return {"usage_state": "missing"}
    if not isinstance(raw, dict):
        return {"usage_state": "invalid"}
    result = {}
    invalid = False
    for source, field in (("prompt_tokens", "input_tokens"), ("completion_tokens", "output_tokens"),
                          ("total_tokens", "total_tokens")):
        if source in raw:
            if _number(raw[source]):
                result[field] = raw[source]
            else:
                invalid = True
    if "input_tokens" in result and "output_tokens" in result:
        total = result["input_tokens"] + result["output_tokens"]
        if not _number(total) or total != result.get("total_tokens", total):
            return {"usage_state": "conflict"}
        result["total_tokens"] = total
        state = "complete"
    elif result:
        if "total_tokens" in result and max(result.values()) > result["total_tokens"]:
            return {"usage_state": "conflict"}
        state = "partial"
    else:
        state = "invalid" if invalid else "missing"
    for source, key, parent in (("prompt_tokens_details", "cached_tokens", "input_tokens"),
                                ("completion_tokens_details", "reasoning_tokens", "output_tokens")):
        details = raw.get(source)
        if isinstance(details, dict) and key in details:
            value = details[key]
            if _number(value) and value <= result.get(parent, -1):
                result[key] = value
            else:
                invalid = True
    if invalid:
        result["invalid_detail"] = True
    return dict(result, usage_state=state)


def latest(records):
    """按追踪和步骤标识合并开始、结束事件。"""
    unique = {}
    for row in records:
        key = row["trace_id"], row["span_id"]
        # 进程间合并时，迟到的开始记录不能覆盖已结束节点。
        if key not in unique or row["duration_ns"] is not None:
            unique[key] = row
    return unique


def summarize(records):
    """只对已采集节点统计覆盖率，总量缺失时保留已知小计。"""
    unique = latest(records)
    attempts = [r for r in unique.values() if r["kind"] == "generation"]
    calls = [r for r in attempts if r.get("phase") != "preflight"]
    totals = [r["total_tokens"] for r in calls if "total_tokens" in r]
    complete = sum(r.get("usage_state") == "complete" for r in calls)
    missing = sum((r["trace_id"], r["parent_id"]) not in unique
                  for r in unique.values() if r["parent_id"] is not None)
    unfinished = sum(r["duration_ns"] is None for r in unique.values())
    # 按 Run 跨执行代次计时。缺少接单或最终结束记录时不推算耗时。
    starts = {r["trace_id"]:r["started_ns"] for r in unique.values() if r["kind"]=="admission"}
    executions = [r for r in unique.values() if r["kind"]=="execution"]
    last = {}
    for row in executions:
        tid = row["trace_id"]
        if tid not in last or row["epoch"] > last[tid]["epoch"]:
            last[tid] = row
    elapsed = []
    for tid, row in last.items():
        if tid in starts and row["duration_ns"] is not None and row["status"] != "unknown":
            ns = row["started_ns"] + row["duration_ns"] - starts[tid]
            if ns >= 0:
                elapsed.append(ns)
    tools = [r for r in unique.values() if r["kind"] == "tool"]
    resolved = [r for r in tools if r["duration_ns"] is not None and r["status"] != "unknown"]
    successes = sum(r["status"]=="ok" for r in resolved)
    searches = [r for r in resolved if r["status"]=="ok" and "count" in r
                and r["name"] in {"search_paper", "search_library"}]

    def subtotal(field):
        values = [r[field] for r in calls if field in r]
        return sum(values) if values else None

    return {
        "traces": len({key[0] for key in unique}),
        "missing_parents": missing,
        "incomplete": bool(missing or unfinished),
        "unfinished_executions": sum(r["kind"] == "execution" and r["duration_ns"] is None
                                     for r in unique.values()),
        "unfinished": unfinished,
        "executions": sum(r["kind"] == "execution" for r in unique.values()),
        "timed_runs": len(elapsed),
        "mean_run_ms": sum(elapsed)/len(elapsed)/1e6 if elapsed else None,
        "recovery_attempts": sum(bool(r.get("recovery")) for r in executions),
        "recovered_runs": sum(bool(r.get("recovery")) and r["status"]=="completed" for r in last.values()),
        "replans": sum(r["kind"]=="plan" and r["name"]=="replan" and r["status"]=="ok"
                       for r in unique.values()),
        "tool_calls": len(tools),
        "tool_resolved": len(resolved),
        "tool_successes": successes,
        "tool_success_rate": successes/len(resolved) if resolved else None,
        "searches_with_count": len(searches),
        "empty_searches": sum(r["count"] == 0 for r in searches),
        "cache_hits": sum(r.get("cache_hit") is True for r in unique.values() if r["kind"] == "tool"),
        "not_sent": len(attempts) - len(calls),
        "model_calls": len(calls),
        "known_input_tokens": subtotal("input_tokens"),
        "known_output_tokens": subtotal("output_tokens"),
        "known_tokens": sum(totals) if totals else None,
        "total_coverage": len(totals) / len(calls) if calls else None,
        "io_coverage": complete / len(calls) if calls else None,
    }
