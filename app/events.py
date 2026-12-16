"""A9 + C2: 进程内事件表 + Webhook 出口 + SSE 订阅

设计约束（来自第四/五轮可拓展报告）：
  * 事件回调绝不能阻塞播放/拦博主链 → emit() 只做有界入队，投递在独立 worker；
  * 队列有界 + 明确丢弃策略（满了就丢并记日志，不反压主链）；
  * Webhook 单条超时 3s、最多重试 1 次；
  * URL 做 SSRF 校验：只允许 http/https，禁止 link-local / 云元数据地址；
  * R5-A8/C2：支持事件类型白名单、HMAC-SHA256 签名头、"发送测试"；
  * R5-C3：SSE 订阅者只做有界队列推送，断连即清理，不阻塞 emit。
"""

import asyncio
import hashlib
import hmac
import ipaddress
import json
import logging
import time
from collections import deque
from typing import Callable, Optional
from urllib.parse import urlsplit

import httpx

logger = logging.getLogger("musicnest.events")

# 最近事件（控制台/API 可读）
_recent: deque = deque(maxlen=200)
_queue: Optional[asyncio.Queue] = None
_worker: Optional[asyncio.Task] = None
_loop: Optional[asyncio.AbstractEventLoop] = None

# R5-C3: SSE 订阅者（每个订阅者一个有界队列）
_subscribers: set[asyncio.Queue] = set()
SUBSCRIBER_MAX = 100

# R6-C4: 进程内监听者（事件 → 音箱 TTS 播报等），回调必须是非阻塞的入队操作
_listeners: set[Callable[[dict], None]] = set()

QUEUE_MAX = 100

# R6-C3: Webhook 投递可观测性（进程内统计，供 /api/events/status 排查"事件发了但没到"）
_stats: dict = {
    "queued": 0, "delivered": 0, "failed": 0, "dropped": 0,
    "last_event": "", "last_delivery_at": None, "last_error": "",
}


def reset_stats() -> None:
    """测试用：清零投递统计"""
    for k in ("queued", "delivered", "failed", "dropped"):
        _stats[k] = 0
    _stats["last_event"] = ""
    _stats["last_delivery_at"] = None
    _stats["last_error"] = ""


def get_status() -> dict:
    """R6-C3: Webhook 出口健康度（队列积压/最近投递/最近错误/丢弃数）"""
    return {
        **_stats,
        "queue_size": _queue.qsize() if _queue is not None else 0,
        "queue_max": QUEUE_MAX,
        "subscribers": len(_subscribers),
    }


def bind_loop(loop: asyncio.AbstractEventLoop) -> None:
    """启动时绑定主事件循环，允许下载线程通过 run_coroutine_threadsafe 投递"""
    global _loop
    _loop = loop


def _webhook_config() -> dict:
    from app.config import config
    return {
        "enabled": bool(config.get("webhook_enabled", False)),
        "url": str(config.get("webhook_url", "") or ""),
        "secret": str(config.get("webhook_secret", "") or ""),
        "events": list(config.get("webhook_events", []) or []),
        "allow_loopback": bool(config.get("webhook_allow_loopback", False)),
    }


def validate_webhook_url(url: str, allow_loopback: Optional[bool] = None) -> bool:
    """C2: Webhook URL 白名单校验（防 SSRF 到云元数据/link-local）

    R5-20: 默认拒绝 loopback（127.0.0.0/8、::1）——内网其他主机可匿名修改
    webhook 配置，loopback 放行等于给了"固定 JSON 的内网探测"能力。
    需要指向本机服务时显式开启 webhook_allow_loopback。
    """
    try:
        parts = urlsplit(url)
    except Exception:
        return False
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return False
    host = parts.hostname
    if allow_loopback is None:
        try:
            allow_loopback = bool(_webhook_config().get("allow_loopback"))
        except Exception:
            allow_loopback = False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return True  # 域名交给 DNS/出站策略，内网 HA 常用主机名
    if ip.is_loopback and not allow_loopback:
        return False
    if ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
        return False
    return True


def _event_allowed(event: str, cfg: dict) -> bool:
    """事件白名单：支持精确名与类别前缀（如 download 覆盖 download_start）"""
    allow = cfg.get("events") or []
    if not allow:
        return True
    return any(event == a or event.startswith(f"{a}_") for a in allow)


def emit(event: str, **data) -> None:
    """记录事件并按需投递 Webhook/SSE（非阻塞、线程安全）"""
    item = {"event": event, "ts": time.time(), **data}
    _recent.append(item)

    # R6-C4: 进程内监听者（只做入队，不阻塞主链）
    for listener in list(_listeners):
        try:
            listener(item)
        except Exception as e:
            logger.debug("[Events] 监听者处理失败: %s", e)

    cfg = _webhook_config()
    want_webhook = bool(
        cfg["enabled"] and cfg["url"]
        and validate_webhook_url(cfg["url"], cfg.get("allow_loopback"))
        and _event_allowed(event, cfg)
    )
    if _loop is None or _loop.is_closed():
        # 事件循环未就绪（测试/启动早期）时只记录，不投递
        return
    try:
        if want_webhook:
            asyncio.run_coroutine_threadsafe(_enqueue(item), _loop)
        if _subscribers:
            asyncio.run_coroutine_threadsafe(_broadcast(item), _loop)
    except Exception as e:
        logger.debug("[Events] 事件入队失败: %s", e)


def subscribe() -> asyncio.Queue:
    """R5-C3: 注册一个 SSE 订阅者（有界队列，满了丢最旧）"""
    q: asyncio.Queue = asyncio.Queue(maxsize=SUBSCRIBER_MAX)
    _subscribers.add(q)
    return q


def unsubscribe(q: asyncio.Queue) -> None:
    _subscribers.discard(q)


def add_listener(fn: Callable[[dict], None]) -> None:
    """R6-C4: 注册进程内事件监听者（回调必须立即返回，不能做 IO）"""
    _listeners.add(fn)


def remove_listener(fn: Callable[[dict], None]) -> None:
    _listeners.discard(fn)


async def _broadcast(item: dict) -> None:
    for q in list(_subscribers):
        try:
            q.put_nowait(item)
        except asyncio.QueueFull:
            try:
                q.get_nowait()
            except Exception:
                pass
            try:
                q.put_nowait(item)
            except Exception:
                pass


async def _enqueue(item: dict) -> None:
    global _queue, _worker
    if _queue is None:
        _queue = asyncio.Queue(maxsize=QUEUE_MAX)
    if _worker is None or _worker.done():
        _worker = asyncio.create_task(_worker_loop(), name="events-webhook")
    try:
        _queue.put_nowait(item)
        _stats["queued"] += 1
    except asyncio.QueueFull:
        # 明确丢弃策略：不阻塞主链，只记一条 warning
        _stats["dropped"] += 1
        _stats["last_error"] = "Webhook 队列已满，事件被丢弃"
        logger.warning("[Events] Webhook 队列已满，丢弃事件: %s", item.get("event"))


async def _worker_loop() -> None:
    while True:
        item = await _queue.get()
        try:
            await _post_webhook(item)
        except Exception as e:
            logger.debug("[Events] Webhook 投递异常: %s", e)
        finally:
            _queue.task_done()


def _sign_body(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


async def _post_webhook(item: dict) -> bool:
    cfg = _webhook_config()
    url = cfg["url"]
    if not url or not validate_webhook_url(url, cfg.get("allow_loopback")):
        _stats["failed"] += 1
        _stats["last_error"] = "Webhook URL 未配置或未通过安全校验"
        return False
    payload = {"source": "musicnest", **item}
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if cfg.get("secret"):
        headers["X-MusicNest-Signature"] = _sign_body(cfg["secret"], body)
    headers["X-MusicNest-Event"] = str(item.get("event", ""))
    timeout = httpx.Timeout(3.0)
    last_error = ""
    for attempt in range(2):
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.post(url, content=body, headers=headers)
            if resp.status_code < 400:
                _stats["delivered"] += 1
                _stats["last_delivery_at"] = time.time()
                _stats["last_event"] = str(item.get("event", ""))
                _stats["last_error"] = ""
                return True
            last_error = f"HTTP {resp.status_code}"
            logger.debug("[Events] Webhook 返回 %s（尝试 %d/2）", resp.status_code, attempt + 1)
        except Exception as e:
            last_error = str(e)[:120]
            logger.debug("[Events] Webhook 请求失败（尝试 %d/2）: %s", attempt + 1, e)
        if attempt == 0:
            await asyncio.sleep(0.3)
    _stats["failed"] += 1
    _stats["last_error"] = last_error or "Webhook 投递失败"
    return False


async def send_test_event() -> dict:
    """R5-A8/C2: 主动发送一条测试事件，返回可诊断结果"""
    cfg = _webhook_config()
    url = cfg["url"]
    if not cfg["enabled"] or not url:
        return {"ok": False, "reason": "未启用 Webhook 或未配置 URL"}
    if not validate_webhook_url(url, cfg.get("allow_loopback")):
        return {"ok": False, "reason": "Webhook URL 未通过安全校验（link-local/元数据/loopback）"}
    ok = await _post_webhook({
        "event": "test", "ts": time.time(), "message": "MusicNest webhook 测试",
    })
    return {"ok": ok, "url": url, "signed": bool(cfg.get("secret"))}


def get_recent(limit: int = 50, event_type: str = "", since: float = 0) -> list:
    """最近事件（最新在后），供 /api/events 与控制台排查

    R5-A8: 支持按 event 类型与时间戳过滤（since 为 unix 秒）。
    """
    items = list(_recent)
    if event_type:
        items = [i for i in items if i.get("event") == event_type]
    if since:
        items = [i for i in items if float(i.get("ts") or 0) > since]
    if limit > 0:
        items = items[-limit:]
    return items
