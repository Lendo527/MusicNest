"""R6-C4: 事件 → 音箱 TTS 播报

设计约束（来自第六轮可拓展报告）：
  * 默认关闭（event_tts_enabled=False），只给"想让音箱说话"的用户开；
  * 不阻塞 emit：监听者只做有界入队，播报在独立 worker 里串行执行；
  * 优先级 + 静音时段：low/normal 在静音时段与"正在播放音乐"时静默，high 可穿透；
  * 冷却时间：默认 20s 一条，避免下载队列批量完成时连续打断；
  * 无真机环境只做逻辑级：文本生成/优先级/静音时段都是纯函数，便于离线用例。
"""

import asyncio
import logging
import time
from datetime import datetime
from typing import Optional

logger = logging.getLogger("musicnest.notify")

# 事件 → (优先级, 文案模板)；未列出的事件不播报
# 文案控制在 40 字以内（MiOT text_to_speech 调用侧会截断）
_TEMPLATES = {
    "download": ("low", "download"),
    "device_offline": ("high", "device_offline"),
    "cookie_invalid": ("normal", "cookie_invalid"),
    "transcode_failed": ("normal", "transcode_failed"),
    "error": ("normal", "error"),
}

_PRIORITY_RANK = {"low": 0, "normal": 1, "high": 2}

QUEUE_MAX = 8

_queue: Optional[asyncio.Queue] = None
_worker: Optional[asyncio.Task] = None
_last_spoken_at = 0.0
_spoken = 0
_skipped = 0
_last_text = ""
_last_reason = ""


def _cfg() -> dict:
    from app.config import config
    return {
        "enabled": bool(config.get("event_tts_enabled", False)),
        "events": list(config.get("event_tts_events", []) or []),
        "min_priority": str(config.get("event_tts_min_priority", "normal") or "normal"),
        "quiet_hours": str(config.get("event_tts_quiet_hours", "") or ""),
        "target_device": str(config.get("event_tts_target_device", "") or ""),
        "cooldown": int(config.get("event_tts_cooldown", 20) or 0),
        "skip_when_playing": bool(config.get("event_tts_skip_when_playing", True)),
    }


def _event_allowed(event: str, allow: list) -> bool:
    """事件白名单，支持类别前缀（与 webhook_events 语义一致）"""
    if not allow:
        return True
    return any(event == a or event.startswith(f"{a}_") for a in allow)


def parse_quiet_hours(spec: str) -> Optional[tuple[int, int]]:
    """解析静音时段 "23:00-08:00" → (start_minute, end_minute)；非法返回 None

    支持跨午夜（start > end 表示跨天）。
    """
    spec = (spec or "").strip()
    if not spec or "-" not in spec:
        return None
    try:
        left, right = spec.split("-", 1)
        sh, sm = [int(x) for x in left.strip().split(":")]
        eh, em = [int(x) for x in right.strip().split(":")]
    except (ValueError, AttributeError):
        return None
    if not (0 <= sh <= 23 and 0 <= eh <= 23 and 0 <= sm <= 59 and 0 <= em <= 59):
        return None
    return sh * 60 + sm, eh * 60 + em


def in_quiet_hours(spec: str, now: Optional[datetime] = None) -> bool:
    """当前是否落在静音时段（空/非法配置视为不静音）"""
    window = parse_quiet_hours(spec)
    if not window:
        return False
    start, end = window
    if start == end:
        return False
    ref = now or datetime.now()
    current = ref.hour * 60 + ref.minute
    if start < end:
        return start <= current < end
    return current >= start or current < end


def build_announcement(item: dict) -> Optional[tuple[str, str]]:
    """把一个事件翻译成 (播报文案, 优先级)；不需要播报时返回 None

    纯函数：只读事件本身，不看配置与时间，便于用例断言。
    """
    event = str(item.get("event", "") or "")
    spec = _TEMPLATES.get(event)
    if not spec:
        return None
    priority, kind = spec
    if kind == "download":
        status = str(item.get("status", "") or "")
        title = str(item.get("title", "") or "").strip()[:20]
        artist = str(item.get("artist", "") or "").strip()[:12]
        if status in ("success", "upgraded"):
            if title and artist:
                return f"{artist}的{title}下载完成", priority
            if title:
                return f"{title}下载完成", priority
            return "歌曲下载完成", priority
        if status == "error":
            return ("下载失败" + (f"：{title}" if title else "")), "normal"
        return None
    if kind == "device_offline":
        name = str(item.get("name", "") or item.get("device_id", "") or "").strip()[:16]
        return (f"{name}已离线" if name else "音箱已离线"), priority
    if kind == "cookie_invalid":
        return "网易云 Cookie 已失效，请到设置页重新填写", priority
    if kind == "transcode_failed":
        return "有一首歌转码失败，暂时无法播放", priority
    if kind == "error":
        return "MusicNest 发生异常，请查看日志", priority
    return None


def should_announce(item: dict, cfg: dict, playing: bool,
                    now: Optional[datetime] = None) -> tuple[bool, str]:
    """是否播报（返回 (是否播报, 跳过原因)）——纯逻辑，便于离线用例"""
    if not cfg.get("enabled"):
        return False, "未开启"
    announcement = build_announcement(item)
    if not announcement:
        return False, "事件不播报"
    _text, priority = announcement
    if not _event_allowed(str(item.get("event", "") or ""), cfg.get("events") or []):
        return False, "不在事件白名单"
    min_rank = _PRIORITY_RANK.get(str(cfg.get("min_priority", "normal")), 1)
    rank = _PRIORITY_RANK.get(priority, 1)
    if rank < min_rank:
        return False, "优先级低于阈值"
    if playing and cfg.get("skip_when_playing", True) and priority != "high":
        return False, "正在播放音乐"
    if in_quiet_hours(str(cfg.get("quiet_hours", "") or ""), now) and priority != "high":
        return False, "静音时段"
    return True, ""


def _pick_device(cfg: dict) -> str:
    if cfg.get("target_device"):
        return str(cfg["target_device"])
    import app.core as core
    state = getattr(core, "play_state", None)
    device_id = getattr(state, "device_id", "") if state is not None else ""
    if device_id:
        return device_id
    from app.config import config
    selections = config.get("device_selections", {}) or {}
    for did, selected in selections.items():
        if selected:
            return did
    return ""


def get_status() -> dict:
    return {
        "enabled": _cfg()["enabled"],
        "spoken": _spoken,
        "skipped": _skipped,
        "last_text": _last_text,
        "last_reason": _last_reason,
        "last_spoken_at": _last_spoken_at or None,
        "queue_size": _queue.qsize() if _queue is not None else 0,
    }


def on_event(item: dict) -> None:
    """事件监听者入口（由 events.emit 同步调用，必须立即返回）"""
    try:
        if not _cfg()["enabled"]:
            return
        from app.events import _loop as event_loop
        if event_loop is None or event_loop.is_closed():
            return
        asyncio.run_coroutine_threadsafe(_enqueue(item), event_loop)
    except Exception as e:
        logger.debug("[Notify] 事件入队失败: %s", e)


async def _enqueue(item: dict) -> None:
    global _queue, _worker
    if _queue is None:
        _queue = asyncio.Queue(maxsize=QUEUE_MAX)
    if _worker is None or _worker.done():
        _worker = asyncio.create_task(_worker_loop(), name="event-tts")
    try:
        _queue.put_nowait(item)
    except asyncio.QueueFull:
        # 满队列丢最旧，保留最新事件（播报价值随时间衰减）
        try:
            _queue.get_nowait()
        except Exception:
            pass
        try:
            _queue.put_nowait(item)
        except Exception:
            pass


async def _worker_loop() -> None:
    while True:
        item = await _queue.get()
        try:
            await _speak_item(item)
        except Exception as e:
            logger.debug("[Notify] 播报处理异常: %s", e)
        finally:
            _queue.task_done()


async def _speak_item(item: dict) -> None:
    global _last_spoken_at, _spoken, _skipped, _last_text, _last_reason
    cfg = _cfg()
    import app.core as core
    playing = bool(getattr(core.play_state, "is_playing", False))
    ok, reason = should_announce(item, cfg, playing)
    if not ok:
        _skipped += 1
        _last_reason = reason
        logger.debug("[Notify] 跳过播报(%s): %s", reason, item.get("event"))
        return
    if cfg.get("cooldown", 0) and time.time() - _last_spoken_at < cfg["cooldown"]:
        _skipped += 1
        _last_reason = "冷却中"
        return
    text, _priority = build_announcement(item) or ("", "")
    device_id = _pick_device(cfg)
    client = getattr(core, "miot_client", None)
    if not text or not device_id or client is None:
        _skipped += 1
        _last_reason = "无可用设备或客户端"
        return
    try:
        await client.text_to_speech(device_id, text[:40])
        _spoken += 1
        _last_spoken_at = time.time()
        _last_text = text
        _last_reason = ""
        logger.info("[Notify] 事件播报: %s", text)
    except Exception as e:
        _skipped += 1
        _last_reason = "TTS 失败"
        logger.debug("[Notify] TTS 播报失败: %s", e)
        try:
            from app.events import emit
            emit("tts_failed", device_id=device_id, reason=str(e)[:120])
        except Exception:
            pass


def register() -> None:
    """启动时注册监听者（幂等）"""
    from app.events import add_listener
    add_listener(on_event)


def unregister() -> None:
    from app.events import remove_listener
    remove_listener(on_event)
