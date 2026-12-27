"""仅用于专用测试项目。向 OTLP 提交一次已校验的样例，按追踪 ID 回读，任何失败均不自动重发。"""

import asyncio
from datetime import datetime, timezone
import json

import httpx

from . import auth, wire


class CloudError(Exception):
    """只携带本地定义的错误消息。不要打印响应、凭据或请求头。"""


def _checked(response, action):
    if response.status_code != 200:
        raise CloudError(f"{action} HTTP {response.status_code}。请核对区域、项目、有效期和权限。")
    try:
        body = response.json()
    except ValueError:
        raise CloudError(f"{action} 未收到有效的 JSON。") from None
    if not isinstance(body, dict):
        raise CloudError(f"{action} 响应格式无效。")
    return body


def _date(ns):
    return datetime.fromtimestamp(ns / 1e9, timezone.utc).isoformat(timespec="milliseconds")


def expected(rows):
    # 核对清单只列本次样例的随机标识和结构，不含 OTLP 请求体或任何凭据。
    batches = {}
    for row in rows:
        trace = batches.setdefault(row["trace_id"], {"session": row["session"], "nodes": {}})
        trace["nodes"][row["span_id"]] = [
            row["parent_id"], row["kind"] + "/" + row["name"], wire.TYPES[row["kind"]].upper()]
    return {"from": _date(min(r["started_ns"] for r in rows) - 300_000_000_000),
            "to": _date(max(r["started_ns"] + r["duration_ns"] for r in rows) + 300_000_000_000),
            "traces": batches}


def _match(trace_id, trace, rows, project):
    if len(rows) < len(trace["nodes"]):
        return False
    if {r.get("id") for r in rows} != set(trace["nodes"]) or len(rows) != len(trace["nodes"]):
        raise CloudError("回读节点集合不一致。")
    root_name, = [name for parent, name, kind in trace["nodes"].values() if not parent]
    expected_name = wire.TRACES[root_name.split("/")[-1]]
    hits = 0
    for row in rows:
        if (row.get("projectId") != project or row.get("traceId") != trace_id or
                row.get("sessionId") != trace["session"] or row.get("environment") != wire.ENVIRONMENT):
            raise CloudError("回读的项目、追踪、会话或环境不匹配。")
        if [row.get("parentObservationId") or None, row.get("name"), row.get("type")] != trace["nodes"][row["id"]]:
            raise CloudError("子节点名称、类型或父节点不匹配。")
        meta = row.get("metadata") or {}
        if row.get("traceName") != expected_name or meta.get("source") != "synthetic":
            raise CloudError("回读的 Trace 名称或合成标记不一致。")
        if meta.get("cache_hit") in (True, "true"):
            hits += 1
        if row.get("input") is not None or row.get("output") is not None or row.get("userId"):
            raise CloudError("检测到非预期的输入输出或用户标识，停止验证。")
        if row["type"] == "GENERATION":
            u = row.get("usageDetails") or {}
            if [u.get(k) for k in ("input", "output", "total")] != [17, 4, 21]:
                raise CloudError("云端模拟 Token 与本地不匹配。")
    if hits != int(root_name == "admission/agent"):
        raise CloudError("缓存命中次数不一致。")
    return True


async def verify(client, project, receipt, delays=(0, 1, 2, 4, 8, 15)):
    remaining = dict(receipt["traces"])
    for delay in delays:
        await asyncio.sleep(delay)
        for tid in list(remaining):
            query = {"fields": "core,basic,usage,io,metadata,trace_context", "limit": 100, "traceId": tid,
                     "fromStartTime": receipt["from"], "toStartTime": receipt["to"]}
            rows = _checked(await client.get("/api/public/v2/observations", params=query), "回读").get("data")
            if not isinstance(rows, list):
                raise CloudError("未收到观测列表。")
            if _match(tid, remaining[tid], rows, project):
                del remaining[tid]
        if not remaining:
            return
    raise CloudError("回读尚不完整。稍后只运行 --verify，避免重复上报。")


async def preflight(client, project):
    projects = _checked(await client.get("/api/public/projects"), "项目校验").get("data", [])
    if not any(p.get("id") == project and p.get("name") == "PaperLens-4C" for p in projects):
        raise CloudError("凭据与专用项目 PaperLens-4C 不匹配，未发送。")


async def send_once(client, payload):
    response = await client.post("/api/public/otel/v1/traces", json=payload,
                                 headers={"x-langfuse-ingestion-version": "4"})
    body = _checked(response, "提交")
    partial = body.get("partialSuccess") or {}
    if str(partial.get("rejectedSpans", 0)) != "0" or partial.get("errorMessage"):
        raise CloudError("云端提示部分拒收或警告，请先检查项目，不自动重发。")


def connect(credentials, *, transport=None):
    if len(credentials) != 4:
        raise CloudError("需要补充匹配的 Public Key。请运行 python -m tests.langfuse_4c.auth --public-key")
    origin, _, secret, public = credentials
    if origin not in {"https://" + host for host in auth.HOSTS}:
        raise CloudError("目标域名不在允许范围。")
    return httpx.AsyncClient(base_url=origin, timeout=12, trust_env=False, follow_redirects=False,
                             transport=transport, auth=httpx.BasicAuth(public, secret))


class TestExporter:
    """按整批入队。后台只负责一次 HTTP 发送，失败不会调用业务或重跑模型。"""

    def __init__(self):
        self._queue = asyncio.Queue(maxsize=1)
        self.dropped = 0

    def offer(self, rows):
        payload = wire.encode(rows)
        try:
            self._queue.put_nowait(payload)
        except asyncio.QueueFull:
            self.dropped += 1
            return False
        return True

    async def deliver(self, client):
        payload = self._queue.get_nowait()
        try:
            await send_once(client, payload)
        finally:
            self._queue.task_done()


async def units(client, receipt):
    """本次合成环境在固定时间窗的项目用量。无读取权限、延迟或格式异常时保留未知。"""
    query = {
        "view": "billable-units", "dimensions": [{"field": "unitType"}],
        "metrics": [{"measure": "count", "aggregation": "count"}],
        "filters": [{"column": "environment", "operator": "=", "value": wire.ENVIRONMENT, "type": "string"}],
        "fromTimestamp": receipt["from"], "toTimestamp": receipt["to"],
    }
    try:
        response = await client.get("/api/public/v2/metrics", params={"query": json.dumps(query)}, timeout=6)
        data = _checked(response, "读取用量")["data"]
        if not isinstance(data, list):
            return None
        values = {"trace": 0, "observation": 0, "score": 0, "topic_facet_summary": 0}
        for item in data:
            count = item["count_count"]
            if type(count) is not int or count < 0 or item["unitType"] not in values:
                return None
            values[item["unitType"]] += count
        return values
    except (httpx.HTTPError, CloudError, KeyError, TypeError):
        return None


def report_units(before, after):
    if not before or not after:
        print("项目计量明细暂不可用，无法确认用量增量。")
        return
    diff = {k: after[k] - before[k] for k in after}
    print(f"同一测试环境及时间窗内计量单位变化 {sum(before.values())} → {sum(after.values())}，"
          f"Trace 增量 {diff['trace']}，Observation 增量 {diff['observation']}。")
    if diff["trace"] != 2 or diff["observation"] != 27 or sum(diff.values()) != 29:
        print("增量与本次预计值不一致，可能有统计延迟或同一时间窗的其他任务，可稍后只运行 --verify。")


async def run(credentials, rows=None):
    origin, project = credentials[:2]
    path = auth.location().with_name("langfuse-4c-receipt.json")
    async with connect(credentials) as client:
        await preflight(client, project)
        if rows is not None:
            exporter = TestExporter()
            if not exporter.offer(rows):
                raise CloudError("队列已满，未提交。")
            receipt = expected(rows)
            receipt["before"] = await units(client, receipt)
            # 在第一次尝试前留下仅供 GET 的核对清单。即使 POST 超时，也能单独回读。
            path.write_text(json.dumps(receipt), encoding="utf-8")
            await exporter.deliver(client)
            print("云端已接受提交，正在回读本次两个 Trace。")
        else:
            if not path.is_file():
                raise CloudError("尚无本次联调核对清单。")
            receipt = json.loads(path.read_text(encoding="utf-8"))
        await verify(client, project, receipt)
        report_units(receipt.get("before"), await units(client, receipt))
    print("回读一致 · 1 个会话、2 条 Trace、27 个节点、10 次模拟请求、210 个模拟 Token。")
    print(f"{origin}/project/{project}/traces")
