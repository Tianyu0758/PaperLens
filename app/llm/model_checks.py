"""用三个独立的短请求验证对话、工具调用和 JSON。只记录分项结果，绝不执行模型返回的工具。"""

import json
from collections.abc import Callable

from app.llm import provider

CHECKS = ("chat", "tools", "json")
TOOL = "paperlens_ping"
ARGUMENT = {"value": "ok"}
REASONS = {
    "unauthorized", "insufficient_balance", "rate_limited", "timeout", "network_error",
    "redirect", "blocked_address", "not_found", "invalid_response", "request_rejected",
    "invalid_output", "provider_error", "insufficient_quota",
}


def _payload(check: str, model: str) -> dict:
    text = {"chat": "Reply with OK.", "tools": 'Call paperlens_ping with value "ok".',
            "json": 'Return only the JSON object {"value":"ok"}.'}[check]
    body = {"model": model, "messages": [{"role": "user", "content": text}],
            "stream": False, "max_tokens": 96}
    if check == "tools":
        body["tools"] = [{"type": "function", "function": {
            "name": TOOL, "description": "Connection check only.",
            "parameters": {"type": "object", "properties": {
                "value": {"type": "string", "enum": ["ok"]}}, "required": ["value"]},
        }}]
    if check == "json":
        body["response_format"] = {"type": "json_object"}
    return body


def _valid(check: str, message: dict) -> bool:
    content = message.get("content")
    if check == "chat":
        return isinstance(content, str) and bool(content.strip())
    try:
        if check == "tools":
            calls = message["tool_calls"]
            if not isinstance(calls, list) or len(calls) != 1 or calls[0]["type"] != "function":
                return False
            function = calls[0]["function"]
            if function["name"] != TOOL:
                return False
            content = function["arguments"]
        return isinstance(content, str) and json.loads(content) == ARGUMENT
    except (KeyError, TypeError, ValueError, RecursionError):
        return False


def run_checks(base_url: str, model: str, get_key: Callable[[], str]) -> dict:
    result = {name: {"status": "not_tested"} for name in CHECKS}
    for name in CHECKS:
        # 每一步都重新核对本人的登录、配置和版本。网络等待期间不占用数据库锁。
        key = get_key()
        try:
            message = provider.post_message(base_url, key, _payload(name, model))
            result[name] = ({"status": "passed"} if _valid(name, message)
                            else {"status": "failed", "reason": "invalid_output"})
        except provider.ProviderError as exc:
            reason = str(exc) if str(exc) in REASONS else "provider_error"
            status = "failed" if reason in {"request_rejected", "invalid_response", "not_found"} else "unknown"
            result[name] = {"status": status, "reason": reason}
            if reason in {"unauthorized", "insufficient_balance", "insufficient_quota",
                          "rate_limited", "blocked_address", "redirect"}:
                break
        if name == "chat" and result[name]["status"] != "passed":
            break
    return result
