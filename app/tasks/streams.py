"""本机专用 Redis 连接。流里仅保存版本、类型、任务和调度标识。"""

import os
import re

from redis.asyncio import Redis
from redis.exceptions import ResponseError

STREAM = "paperlens:qa:v1"
GROUP = "paperlens-qa"
RESEARCH_STREAM = "paperlens:agent:v1"
RESEARCH_GROUP = "paperlens-agent"
QUARANTINE = "paperlens:qa:invalid"


def enabled(variable="PAPERLENS_QA_QUEUE"):
    mode = os.environ.get(variable, "local")
    if mode not in ("local", "redis"):
        raise ValueError(f"{variable} 只能为 local 或 redis")
    return mode == "redis"


def connection_settings():
    """启动容器前和 Worker 建连时共用同一套端口及密码校验。"""
    port = int(os.environ.get("PAPERLENS_REDIS_PORT", "26379"))
    password = os.environ.get("PAPERLENS_REDIS_PASSWORD", "")
    if not 1 <= port <= 65535 or not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", password):
        raise ValueError("检查 Redis 端口及密码，密码应为 8–128 位英文、数字、下划线或短横线")
    return port, password


def connect():
    port, password = connection_settings()
    return Redis(host="127.0.0.1", port=port, password=password, protocol=2,
                 socket_connect_timeout=2, socket_timeout=4, decode_responses=True,
                 encoding_errors="replace", max_connections=8)


async def ensure_group(client, stream=STREAM, group=GROUP):
    try:
        await client.xgroup_create(stream, group, id="0-0", mkstream=True)
    except ResponseError as exc:
        if not str(exc).startswith("BUSYGROUP"):
            raise


def envelope(dispatch_id, task_id, kind="qa"):
    return {"v": "1", "kind": kind, "dispatch_id": dispatch_id, "task_id": task_id}
