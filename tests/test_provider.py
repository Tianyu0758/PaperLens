"""模拟 DNS、TLS 套接字和服务商异常。测试不会访问公网，也不使用任何真实密钥。"""

import io
import json
import socket
from unittest.mock import MagicMock

import pytest

from app.llm import provider
from app.accounts.auth import AuthError
from app.llm.model_checks import run_checks

BASE = "https://api.example.com/custom/v1"
KEY = "synthetic-test-only"


@pytest.mark.parametrize("address", [
    "http://api.example.com/v1", "https://localhost/v1", "https://127.0.0.1/v1",
    "https://[::1]/v1", "https://192.168.1.1/v1", "https://api.example.com?key=abc",
    "https://userinfo@api.example.com", "https://api.example.com/v1#frag",
    "https://api.example.com/v1/chat/completions", "https://api.example.com/a/../b",
    "https://api.example.com/%2e%2e", "https://api.example.com:0/v1", "https://internal.local",
])
def test_local_validation_without_dns(address, monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: pytest.fail("不应发起 DNS 请求"))
    with pytest.raises(AuthError):
        provider.normalize(address)
    assert provider.normalize("https://API.EXAMPLE.com:443/custom/v1/") == BASE


def answer(ip):
    return socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, 443)


def test_mixed_dns_stops_before_connect(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [answer("8.8.8.8"), answer("10.1.2.3")])
    monkeypatch.setattr(socket, "socket", lambda *a: pytest.fail("不能连接非公网目标"))
    with pytest.raises(provider.ProviderError, match="blocked_address"):
        provider.post_message(BASE, KEY, {})


def test_pinned_address_tls_and_http_framing(monkeypatch):
    dns = MagicMock(return_value=[answer("8.8.8.8")])
    raw = MagicMock()
    raw.__enter__.return_value = raw
    raw.getpeername.return_value = ("8.8.8.8", 443)
    tls = MagicMock()
    tls.__enter__.return_value = tls
    body = json.dumps({"choices": [{"message": {"content": "OK"}}]}).encode()
    tls.makefile.return_value = io.BytesIO(
        b"HTTP/1.1 200 OK\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body
    )
    context = MagicMock()
    context.wrap_socket.return_value = tls
    monkeypatch.setattr(socket, "getaddrinfo", dns)
    monkeypatch.setattr(socket, "socket", MagicMock(return_value=raw))
    monkeypatch.setattr(provider.ssl, "create_default_context", MagicMock(return_value=context))
    assert provider.post_message(BASE, KEY, {"model": "test"})["content"] == "OK"
    dns.assert_called_once()
    raw.connect.assert_called_once_with(("8.8.8.8", 443))
    context.wrap_socket.assert_called_once_with(raw, server_hostname="api.example.com")
    wire = b"".join(call.args[0] for call in tls.sendall.call_args_list)
    assert wire.startswith(b"POST /custom/v1/chat/completions HTTP/1.1")
    assert b"Host: api.example.com" in wire and wire.count(KEY.encode()) == 1
    assert b"Authorization: Bearer " + KEY.encode() in wire


def test_peer_mismatch_blocks_credentials(monkeypatch):
    raw = MagicMock()
    raw.__enter__.return_value = raw
    raw.getpeername.return_value = ("127.0.0.1", 443)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [answer("8.8.8.8")])
    monkeypatch.setattr(socket, "socket", MagicMock(return_value=raw))
    with pytest.raises(provider.ProviderError, match="blocked_address"):
        provider.post_message(BASE, KEY, {})
    raw.sendall.assert_not_called()


@pytest.mark.parametrize("error,reason", [
    (TimeoutError("private details"), "timeout"), (OSError("private details"), "network_error"),
    ((200, b"not JSON"), "invalid_response"),
    ((200, b"x" * (provider.MAX_RESPONSE + 1)), "invalid_response"),
    ((429, b'{"error":{"code":"insufficient_quota"}}'), "insufficient_quota"),
    ((400, b'{"error":{"code":"insufficient_balance"}}'), "insufficient_balance"),
])
def test_basic_failure_skips_other_checks(error, reason, monkeypatch):
    request = MagicMock()
    if isinstance(error, Exception):
        request.side_effect = error
    else:
        request.return_value = error
    monkeypatch.setattr(provider, "_request", request)
    report = run_checks(BASE, "demo", lambda: KEY)
    request.assert_called_once()
    assert report["chat"]["reason"] == reason and "private details" not in str(report)
    assert report["tools"] == report["json"] == {"status": "not_tested"}


def test_bad_tool_arguments_do_not_prevent_json_check(monkeypatch):
    fake = MagicMock(side_effect=[
        {"content": "valid"},
        {"tool_calls": [{"type": "function", "function": {
            "name": "paperlens_ping", "arguments": '{"value":true}'}}]},
        {"content": '{"value":"ok"}'},
    ])
    monkeypatch.setattr(provider, "post_message", fake)
    report = run_checks(BASE, "demo", lambda: KEY)
    assert report["tools"]["status"] == "failed"
    assert report["json"]["status"] == "passed"
    assert fake.call_count == 3
