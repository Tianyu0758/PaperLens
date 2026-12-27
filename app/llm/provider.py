"""连接测试与论文问答共用的网络边界。保存配置只检查格式，发起请求时直连核对过的公网 IP。"""

import http.client
import ipaddress
import json
import re
import socket
import ssl
import time
from urllib.parse import urlsplit

from app import observability as obs
from app.accounts.auth import AuthError

MAX_RESPONSE = 64 * 1024
TIMEOUT = 12


class ProviderError(Exception):
    """只能携带预定义的错误码，不传播服务商响应与请求头。"""

    def __init__(self, code, *, diagnostic=None):
        super().__init__(code)
        self.diagnostic = diagnostic


def _public(addr: str) -> bool:
    ip = ipaddress.ip_address(addr)
    if (not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_loopback
            or ip.is_link_local or ip.is_unspecified):
        return False
    if ip.version == 6:
        return (ip.ipv4_mapped is None and ip.sixtofour is None and ip.teredo is None
                and ip in ipaddress.ip_network("2000::/3"))
    return True


def normalize(value: str) -> str:
    """仅允许 HTTPS 基础地址，保留服务商路径的大小写。相同地址只有一个规范形式。"""
    error = AuthError(422, "请填写公网 HTTPS 基础地址，不含账号、查询参数、片段或 /chat/completions。")
    if not re.fullmatch(r"[!-~]{1,1024}", value) or any(c in value for c in "\\?#%@"):
        raise error
    try:
        url = urlsplit(value)
        host, port = url.hostname, url.port
    except ValueError:
        raise error from None
    if not host or url.scheme != "https" or port == 0 or len(host) > 253:
        raise error
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        labels = host.split(".")
        if (len(labels) < 2 or not re.search("[a-z]", labels[-1])
                or host.endswith((".localhost", ".local", ".internal", ".home.arpa", ".lan"))
                or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", s) for s in labels)):
            raise error
        # 拒绝操作系统可能当成数字地址解析的非标准 IPv4 写法。
        try:
            socket.inet_aton(host)
        except OSError:
            pass
        else:
            raise error
        authority = host
    else:
        if not _public(host):
            raise error
        authority = f"[{ip.compressed}]" if ip.version == 6 else str(ip)
    literal = f"[{host}]" if ":" in host else host
    if url.netloc.lower() != literal + (f":{port}" if port is not None else ""):
        raise error
    if port and port != 443:
        authority += f":{port}"
    path = url.path.rstrip("/")
    if ("//" in url.path or not re.fullmatch(r"[/a-zA-Z0-9_.~-]*", path)
            or any(part in (".", "..") for part in path.split("/"))
            or path.lower().endswith("/chat/completions")):
        raise error
    return f"https://{authority}{path}"


def _resolve(host: str, port: int):
    choices = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    if not choices or any(not _public(entry[4][0]) for entry in choices):
        raise ProviderError("blocked_address")
    # 只发起一次连接。优先 IPv4，保留仅提供 IPv6 的服务商。
    return next((item for item in choices if item[0] == socket.AF_INET), choices[0])


def _request(host: str, port: int, path: str, key: str, payload: dict) -> tuple[int, bytes]:
    family, kind, proto, _, address = _resolve(host, port)
    context = ssl.create_default_context()
    with socket.socket(family, kind, proto) as raw:
        raw.settimeout(TIMEOUT)
        raw.connect(address)
        peer = raw.getpeername()[0]
        if not _public(peer) or ipaddress.ip_address(peer) != ipaddress.ip_address(address[0]):
            raise ProviderError("blocked_address")
        # 固定刚才验证过的地址，证书与 SNI 使用原域名。不经过环境代理或跟随重定向。
        with context.wrap_socket(raw, server_hostname=host) as tls:
            # 连接测试是短请求，正式问答需要留出生成完整回答的时间。
            read_timeout = 120 if payload.get("max_tokens", 0) > 96 else TIMEOUT
            tls.settimeout(read_timeout)
            conn = http.client.HTTPSConnection(host, port, context=context, timeout=read_timeout)
            conn.sock = tls
            conn.auto_open = 0
            phase = "send"
            try:
                obs.mark(phase="sending")
                conn.request("POST", path, body=json.dumps(payload).encode(), headers={
                    "Content-Type": "application/json", "Accept": "application/json",
                    "Authorization": "Bearer " + key, "Connection": "close",
                })
                phase = "response"
                with conn.getresponse() as response:
                    return response.status, response.read(MAX_RESPONSE + 1)
            except TimeoutError:
                raise ProviderError("timeout", diagnostic=phase+"_timeout") from None
            except (OSError, http.client.HTTPException):
                raise ProviderError("network_error", diagnostic=phase+"_network") from None
            finally:
                conn.close()


def post_message(base_url: str, api_key: str, payload: dict) -> dict:
    """仅返回消息结构供本地判断，原始报文不会进入接口结果或日志。"""
    obs.mark(phase="preflight")
    url = urlsplit(normalize(base_url))
    started = time.perf_counter_ns()
    try:
        status, data = _request(url.hostname, url.port or 443, url.path + "/chat/completions",
                                api_key, payload)
    except TimeoutError:
        raise ProviderError("timeout", diagnostic="connect_timeout") from None
    except (OSError, http.client.HTTPException):
        raise ProviderError("network_error", diagnostic="connect_network") from None
    finally:
        obs.mark(http_ms=(time.perf_counter_ns() - started) // 1_000_000)
    obs.mark(phase="response")
    if 300 <= status < 400:
        raise ProviderError("redirect")
    if status in (401, 403):
        raise ProviderError("unauthorized")
    if status == 402:
        raise ProviderError("insufficient_balance")
    if status in (400, 429) and len(data) <= MAX_RESPONSE:
        try:
            code = json.loads(data)["error"]["code"]
        except (KeyError, ValueError, TypeError, RecursionError):
            code = None
        if code in ("insufficient_balance", "balance_not_enough"):
            raise ProviderError("insufficient_balance")
        if code == "insufficient_quota":
            raise ProviderError("insufficient_quota")
    if status == 429:
        raise ProviderError("rate_limited")
    if status == 404:
        raise ProviderError("not_found")
    if status in (400, 422):
        raise ProviderError("request_rejected")
    if status != 200:
        raise ProviderError("provider_error")
    if len(data) > MAX_RESPONSE:
        raise ProviderError("invalid_response", diagnostic="response_size")
    try:
        body = json.loads(data)
        if isinstance(body, dict):
            obs.mark_usage(body.get("usage"))
        choice = body["choices"][0]
        if choice.get("finish_reason") == "length":
            raise ProviderError("invalid_response", diagnostic="output_limit")
        message = choice["message"]
        if not isinstance(message, dict):
            raise ValueError
        return message
    except (KeyError, IndexError, ValueError, TypeError, RecursionError, AttributeError):
        raise ProviderError("invalid_response", diagnostic="response_format") from None
