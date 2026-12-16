"""在线音频代理与下发 URL 白名单（SSRF 纵深防御）

R6-A10：由 app/core.py 拆分而来，只做物理搬迁，逻辑未改动。
拆分模块统一通过 `_core.<name>` 晚绑定访问 core 提供的符号（函数/常量/可变全局），
使 `core.X = ...` 的 monkeypatch 与全局重绑定语义与拆分前一致。
"""

import httpx
import ipaddress
import logging
import socket
import time
from collections import OrderedDict
from typing import Optional

from app.config import config

logger = logging.getLogger("musicnest")

from app import core as _core  # noqa: E402  循环导入：只做运行期属性访问

__all__ = [
    "_online_urls",
    "KUWO_HEADERS",
    "_PROXY_ALLOWED_HOSTS",
    "_PROXY_PRIVATE_PREFIXES",
    "_is_allowed_proxy_host",
    "_validate_proxy_request_hook",
    "_local_addr_cache",
    "_local_ip_addresses",
    "_is_private_or_linklocal",
    "_is_allowed_device_play_url",
    "_proxy_client",
    "_get_proxy_client",
    "_close_proxy_client",
]


# ===== 在线音频代理 =====
# O9: _online_urls 存储 (url, timestamp) tuple，TTL 6 小时，LRU 上限 5000
_online_urls: OrderedDict[str, tuple[str, float]] = OrderedDict()


KUWO_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36",
    "Referer": "http://www.kuwo.cn/",
}


# ===== 代理目标域名白名单（SSRF 纵深防御）=====
# /api/music/proxy 只代理在线播放 URL（酷我 CDN + 网易云 CDN），域名必须命中白名单。
# 网关搜索结果虽非前端直传，但若被污染或存在开放重定向，代理可被打成 SSRF 跳板，
# 因此对初始 URL 与每一跳重定向都做域名校验。
_PROXY_ALLOWED_HOSTS = (
    "kuwo.cn", "kuwo.com",        # 酷我 API/CDN（mobi.kuwo.cn / antiserver.kuwo.cn 等）
    "music.163.com", "163.com",   # 网易云 CDN
    "126.net", "127.net",         # 网易云 CDN（m7/p2.music.126.net 等）
)


_PROXY_PRIVATE_PREFIXES = (
    "127.", "10.", "192.168.", "169.254.", "0.", "localhost", "::1",
    "172.16.", "172.17.", "172.18.", "172.19.", "172.20.", "172.21.",
    "172.22.", "172.23.", "172.24.", "172.25.", "172.26.", "172.27.",
    "172.28.", "172.29.", "172.30.", "172.31.",
)


def _is_allowed_proxy_host(url: str) -> bool:
    """校验代理目标 URL：仅 http/https 且 host 属于已知音源 CDN 白名单，拒绝内网地址。"""
    if not url or not isinstance(url, str):
        return False
    try:
        from urllib.parse import urlsplit
        u = urlsplit(url.strip())
    except Exception:
        return False
    if u.scheme not in ("http", "https"):
        return False
    host = (u.hostname or "").lower()
    if not host:
        return False
    if host.startswith(_core._PROXY_PRIVATE_PREFIXES):
        return False
    return any(host == h or host.endswith("." + h) for h in _core._PROXY_ALLOWED_HOSTS)


async def _validate_proxy_request_hook(request: httpx.Request) -> None:
    """httpx request 事件钩子：代理发起的每一跳请求（含重定向）域名都必须在白名单内。

    AsyncClient 会 await 该钩子，因此必须是 async 函数。
    """
    if not _core._is_allowed_proxy_host(str(request.url)):
        raise httpx.RequestError(f"代理目标域名不在白名单: {request.url.host}")


_local_addr_cache: tuple[float, set[str]] = (0.0, set())


def _local_ip_addresses() -> set[str]:
    """N-18: 探测本机实际地址集合（缓存 60s），用于校验下发 URL 的本机白名单"""
    now = time.time()
    cached_at, cached = _core._local_addr_cache
    if cached and now - cached_at < 60:
        return cached
    addrs = {"127.0.0.1", "::1", "localhost"}
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None):
            addrs.add(str(info[4][0]))
    except Exception:
        pass
    try:
        # UDP connect 不实际发包，仅用于拿到默认出口网卡地址
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            addrs.add(s.getsockname()[0])
    except Exception:
        pass
    _core._local_addr_cache = (now, addrs)
    return addrs


def _is_private_or_linklocal(host: str) -> bool:
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return host in ("localhost",)
    return ip.is_private or ip.is_loopback or ip.is_link_local


def _is_allowed_device_play_url(url: str) -> bool:
    """L-8: /api/device/play 下发给音箱的 URL 白名单。

    仅允许两类：本服务自身的 /api/music/ 流地址（服务地址由 server_host 决定），
    或已知音源 CDN 的公网地址；防止把音箱当跳板去拉内网/任意地址。

    N-18: server_host 可被配置面任意修改，因此私网/链路本地地址必须命中
    "本机实际地址集合"才放行，避免把 server_host 改成 169.254.169.254 之类绕过白名单。
    """
    if not url or not isinstance(url, str):
        return False
    try:
        from urllib.parse import urlsplit
        target = urlsplit(url.strip())
    except Exception:
        return False
    if target.scheme not in ("http", "https") or not target.hostname:
        return False
    server_host = config.get("server_host", "") or ""
    try:
        from urllib.parse import urlsplit as _split
        srv = _split(server_host)
        if srv.hostname and target.hostname == srv.hostname:
            host = (target.hostname or "").lower()
            if _core._is_private_or_linklocal(host) and host not in _core._local_ip_addresses():
                logger.warning(
                    "[Security] server_host=%s 不是本机地址，拒绝下发该播放 URL", host
                )
                return False
            return target.path.startswith("/api/music/")
    except Exception:
        pass
    return _core._is_allowed_proxy_host(url)


# 共享 httpx 客户端（复用连接池，避免每次代理请求都新建 TCP 连接）
_proxy_client: Optional[httpx.AsyncClient] = None


async def _get_proxy_client() -> httpx.AsyncClient:
    """获取共享的代理 httpx 客户端，复用连接池提升性能"""
    if _core._proxy_client is None or _core._proxy_client.is_closed:
        _core._proxy_client = httpx.AsyncClient(
            timeout=httpx.Timeout(60.0, connect=15.0),
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
            event_hooks={"request": [_core._validate_proxy_request_hook]},
        )
    return _core._proxy_client


async def _close_proxy_client() -> None:
    """关闭共享代理客户端（lifespan 关闭时调用）"""
    if _core._proxy_client is not None:
        await _core._proxy_client.aclose()
        _core._proxy_client = None
