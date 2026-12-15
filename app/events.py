"""A9 + C2: 进程内事件表 + Webhook 出口

设计约束（来自第四轮可拓展报告）：
  * 事件回调绝不能阻塞播放/拦博主链 → emit() 只做有界入队，投递在独立 worker；
  * 队列有界 + 明确丢弃策略（满了就丢并记日志，不反压主链）；
  * Webhook 单条超时 3s、最多重试 1 次；
  * URL 做 SSRF 校验：只允许 http/https，禁止 link-local / 云元数据地址。
"""

import asyncio
import ipaddress
import logging
import time
from collections import deque
from typing import Optional
from urllib.parse import urlsplit

import httpx

logger = logging.getLogger("musicnest.events")

# 最近事件（控制台/API 可读）
_recent: deque = deque(maxlen=200)
_queue: Optional[asyncio.Queue] = None
_worker: Optional[asyncio.Task] = None
_loop: Optional[asyncio.AbstractEventLoop] = None

QUEUE_MAX = 100


def bind_loop(loop: asyncio.AbstractEventLoop) -> None:
    """启动时绑定主事件循环，允许下载线程通过 run_coroutine_threadsafe 投递"""
    global _loop
    _loop = loop


def _webhook_config() -> tuple[bool, str]:
    from app.config import config
    return bool(config.get("webhook_enabled", False)), str(config.get("webhook_url", "") or "")


def validate_webhook_url(url: str) -> bool:
    """C2: Webhook URL 白名单校验（防 SSRF 到云元数据/link-local）"""
    try:
        parts = urlsplit(url)
    except Exception:
        return False
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return False
    host = parts.hostname
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return True  # 域名交给 DNS/出站策略，内网 HA 常用主机名
    if ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
        return False
    return True


def emit(event: str, **data) -> None:
    """记录事件并按需投递 Webhook（非阻塞、线程安全）"""
    item = {"event": event, "ts": time.time(), **data}
    _recent.append(item)

    enabled, url = _webhook_config()
    if not enabled or not url or not validate_webhook_url(url):
        return
    if _loop is None or _loop.is_closed():
        # 事件循环未就绪（测试/启动早期）时只记录，不投递
        return
    try:
        asyncio.run_coroutine_threadsafe(_enqueue(item), _loop)
    except Exception as e:
        logger.debug("[Events] 事件入队失败: %s", e)


async def _enqueue(item: dict) -> None:
    global _queue, _worker
    if _queue is None:
        _queue = asyncio.Queue(maxsize=QUEUE_MAX)
    if _worker is None or _worker.done():
        _worker = asyncio.create_task(_worker_loop(), name="events-webhook")
    try:
        _queue.put_nowait(item)
    except asyncio.QueueFull:
        # 明确丢弃策略：不阻塞主链，只记一条 warning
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


async def _post_webhook(item: dict) -> None:
    _, url = _webhook_config()
    if not url or not validate_webhook_url(url):
        return
    payload = {"source": "musicnest", **item}
    timeout = httpx.Timeout(3.0)
    for attempt in range(2):
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.post(url, json=payload)
            if resp.status_code < 400:
                return
            logger.debug("[Events] Webhook 返回 %s（尝试 %d/2）", resp.status_code, attempt + 1)
        except Exception as e:
            logger.debug("[Events] Webhook 请求失败（尝试 %d/2）: %s", attempt + 1, e)
        if attempt == 0:
            await asyncio.sleep(0.3)


def get_recent(limit: int = 50) -> list:
    """最近事件（最新在后），供 /api/events 与控制台排查"""
    items = list(_recent)
    if limit > 0:
        items = items[-limit:]
    return items
