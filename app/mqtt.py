"""R6-C6: MQTT 双向（状态发布 + 命令订阅，默认关闭）

设计约束（来自第六轮可拓展报告）：
  * 可选集成：`paho-mqtt` 不是运行必需依赖，未安装时功能禁用并记一条 warning，
    不影响扫描/播放/下载等主功能；
  * 默认关闭（mqtt_enabled=False），只连内网 broker，不做公网暴露、不做鉴权体系；
  * 事件发布走 events.emit 的进程内监听者，回调里只做 client.publish（非阻塞入队）；
  * 命令在 paho 网络线程收到后，用 run_coroutine_threadsafe 投递回主事件循环，
    绝不在网络线程里 await，避免阻塞 paho 的收发循环；
  * 断线由 paho loop_start 自动重连，退避 1s→60s（`_reconnect_delay` 为纯函数便于用例）。
"""

import asyncio
import json
import logging
import os
import threading
import time
from typing import Any, Optional

logger = logging.getLogger("musicnest.mqtt")

# 运行期状态（进程内单例）
_client = None
_connected = False
_registered = False
_published = 0
_commands = 0
_last_error = ""
_last_connected_at: Optional[float] = None
_connect_attempts = 0
_lock = threading.RLock()

# 测试注入点：返回一个假 client（需实现 publish/subscribe/loop_start/loop_stop 等）
_client_factory = None
_paho_available: Optional[bool] = None

# 收到命令后需要同步状态发布的事件
_STATE_EVENTS = {"play", "volume_change", "alarm_trigger", "stop"}

MIN_RECONNECT_DELAY = 1
MAX_RECONNECT_DELAY = 60


def reset_state() -> None:
    """测试用：清理运行期状态（不触碰真实连接）"""
    global _client, _connected, _registered, _published, _commands
    global _last_error, _last_connected_at, _connect_attempts
    with _lock:
        _client = None
        _connected = False
        _registered = False
        _published = 0
        _commands = 0
        _last_error = ""
        _last_connected_at = None
        _connect_attempts = 0


def paho_available() -> bool:
    """paho-mqtt 是否已安装（结果缓存，避免每次配置读取都尝试 import）"""
    global _paho_available
    if _paho_available is None:
        try:
            import importlib.util
            _paho_available = importlib.util.find_spec("paho.mqtt.client") is not None
        except Exception:
            _paho_available = False
    return _paho_available


def _cfg() -> dict:
    from app.config import config
    prefix = str(config.get("mqtt_topic_prefix", "musicnest") or "musicnest").strip().strip("/")
    return {
        "enabled": bool(config.get("mqtt_enabled", False)),
        "host": str(config.get("mqtt_host", "") or "").strip(),
        "port": int(config.get("mqtt_port", 1883) or 1883),
        "tls": bool(config.get("mqtt_tls", False)),
        "prefix": prefix or "musicnest",
        "username": str(config.get("mqtt_username", "") or ""),
        "password": str(config.get("mqtt_password", "") or ""),
    }


def topic(suffix: str = "") -> str:
    """拼接 topic：<prefix>/<suffix>（prefix 已去掉首尾斜杠）"""
    prefix = _cfg()["prefix"]
    suffix = str(suffix or "").strip("/")
    return f"{prefix}/{suffix}" if suffix else prefix


def _reconnect_delay(attempt: int) -> int:
    """指数退避（1,2,4,8,16,32,60,60...），供日志与用例断言"""
    attempt = max(0, int(attempt))
    return min(MAX_RECONNECT_DELAY, MIN_RECONNECT_DELAY * (2 ** min(attempt, 6)))


def get_status() -> dict:
    cfg = _cfg()
    return {
        "available": paho_available(),
        "enabled": cfg["enabled"],
        "running": _client is not None,
        "connected": _connected,
        "host": cfg["host"],
        "port": cfg["port"],
        "tls": cfg["tls"],
        "topic_prefix": cfg["prefix"],
        "published": _published,
        "commands": _commands,
        "connect_attempts": _connect_attempts,
        "last_connected_at": _last_connected_at,
        "last_error": _last_error,
    }


def _state_snapshot() -> dict:
    """播放/闹钟/曲库的轻量状态快照（retain 到 <prefix>/state）"""
    import app.core as core
    from app.version import __version__

    state = core.play_state
    play = state.get_state_dict(0)
    try:
        alarms = core.config.get("alarms", []) or []
        roots = core.config.music_roots()
    except Exception:
        alarms, roots = [], []
    return {
        "version": __version__,
        "ts": time.time(),
        "is_playing": bool(play.get("is_playing")),
        "song": play.get("song") or {},
        "mode": play.get("mode"),
        "volume": play.get("volume"),
        "device_id": getattr(state, "device_id", "") or "",
        "alarms": len(alarms),
        "music_paths": roots,
    }


def _publish(suffix: str, payload: Any, retain: bool = False) -> bool:
    """线程安全发布（paho client.publish 本身是异步入队，不阻塞调用方）"""
    global _published, _last_error
    client = _client
    if client is None or not _connected:
        return False
    try:
        body = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        info = client.publish(topic(suffix), body, qos=0, retain=retain)
        rc = getattr(info, "rc", 0)
        if rc not in (0, None):
            _last_error = f"publish rc={rc}"
            return False
        _published += 1
        return True
    except Exception as e:
        _last_error = str(e)[:120]
        logger.debug("[MQTT] 发布失败(%s): %s", suffix, e)
        return False


def publish_state(state: Optional[dict] = None, retain: bool = True) -> bool:
    """发布播放/闹钟状态到 <prefix>/state（retain，订阅方可立即拿到最新值）"""
    if state is None:
        try:
            state = _state_snapshot()
        except Exception as e:
            logger.debug("[MQTT] 状态快照失败: %s", e)
            return False
    return _publish("state", state, retain=retain)


def on_event(item: dict) -> None:
    """events.add_listener 回调：只做最轻量的 publish，不做 IO / await"""
    try:
        if not _cfg()["enabled"]:
            return
        event = str(item.get("event", "") or "unknown")
        payload = {"source": "musicnest", **item}
        _publish(f"event/{event}", payload)
        _publish("event", payload)
        if event in _STATE_EVENTS:
            publish_state()
    except Exception as e:
        logger.debug("[MQTT] 事件发布失败: %s", e)


def _make_client(client_id: str):
    """创建 paho client（测试可通过 `_client_factory` 注入假实现）"""
    if _client_factory is not None:
        return _client_factory(client_id)
    import paho.mqtt.client as mqtt
    if hasattr(mqtt, "CallbackAPIVersion"):
        # paho 2.x：显式选择 VERSION1，保持 (client, userdata, flags, rc) 回调签名
        return mqtt.Client(mqtt.CallbackAPIVersion.VERSION1, client_id=client_id)
    return mqtt.Client(client_id=client_id)


def _on_connect(client, userdata, flags, rc=0, properties=None) -> None:
    global _connected, _last_error, _last_connected_at, _connect_attempts
    if rc == 0:
        _connected = True
        _last_error = ""
        _last_connected_at = time.time()
        _connect_attempts = 0
        try:
            client.subscribe(topic("command/#"), qos=1)
        except Exception as e:
            _last_error = str(e)[:120]
            logger.warning("[MQTT] 订阅命令 topic 失败: %s", e)
        publish_state()
        logger.info("[MQTT] 已连接 %s:%s，订阅 %s", _cfg()["host"], _cfg()["port"], topic("command/#"))
        return
    _connected = False
    _connect_attempts += 1
    delay = _reconnect_delay(_connect_attempts)
    _last_error = f"connect rc={rc}"
    logger.warning("[MQTT] 连接失败 rc=%s，%ss 后重试", rc, delay)


def _on_disconnect(client, userdata, rc=0, properties=None) -> None:
    global _connected, _connect_attempts
    _connected = False
    if rc not in (0, None):
        _connect_attempts += 1
        delay = _reconnect_delay(_connect_attempts)
        logger.warning("[MQTT] 连接断开 rc=%s，自动重连退避 %ss", rc, delay)
    else:
        logger.info("[MQTT] 已断开")


def _on_message(client, userdata, msg) -> None:
    """命令入口：解析 JSON 后把执行投递回主事件循环（网络线程绝不 await）"""
    global _commands, _last_error
    try:
        raw = msg.payload.decode("utf-8", errors="replace")
    except Exception:
        return
    try:
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            raise ValueError("payload 必须是 JSON 对象")
    except Exception as e:
        _last_error = f"命令解析失败: {str(e)[:80]}"
        logger.debug("[MQTT] 命令解析失败: %s (%s)", e, raw[:120])
        return
    action = str(payload.get("action", "") or "").strip()
    if not action:
        _last_error = "命令缺少 action"
        return
    _commands += 1
    try:
        from app.events import _loop as loop
    except Exception:
        loop = None
    if loop is None or loop.is_closed():
        _last_error = "事件循环未就绪，命令被忽略"
        logger.debug("[MQTT] 事件循环未就绪，忽略命令: %s", action)
        return
    try:
        asyncio.run_coroutine_threadsafe(_handle_command(action, payload), loop)
    except Exception as e:
        _last_error = str(e)[:120]
        logger.debug("[MQTT] 命令投递失败: %s", e)


async def _handle_command(action: str, payload: dict) -> dict:
    """把 MQTT 命令映射到现有内部函数（复用路由处理器，不复制业务逻辑）"""
    act = str(action or "").strip().lower()
    result: dict
    try:
        if act in ("state", "status"):
            state = _state_snapshot()
            publish_state(state)
            result = {"code": 0, "data": state}
        elif act == "play":
            from app.routers import player as player_router
            body: dict = {}
            if "song_index" in payload:
                try:
                    body["song_index"] = int(payload.get("song_index") or 0)
                except (TypeError, ValueError):
                    return {"code": 1, "msg": "song_index 必须是整数"}
            if isinstance(payload.get("songs"), list):
                body["songs"] = payload["songs"]
            if payload.get("device_id"):
                body["device_id"] = str(payload["device_id"])
            result = await player_router.api_player_play(body)
        elif act == "pause":
            from app.routers import player as player_router
            result = await player_router.api_player_pause({})
        elif act == "toggle":
            from app.routers import player as player_router
            result = await player_router.api_player_toggle_play({})
        elif act == "next":
            from app.routers import player as player_router
            result = await player_router.api_player_next()
        elif act == "prev":
            from app.routers import player as player_router
            result = await player_router.api_player_prev()
        elif act == "volume":
            from app.routers import player as player_router
            result = await player_router.api_player_volume({"volume": payload.get("volume", 50)})
        elif act == "scan":
            from app.routers import library as library_router
            result = await library_router.api_music_scan()
        else:
            result = {"code": 1, "msg": f"未知命令: {act}"}
    except Exception as e:
        logger.warning("[MQTT] 命令执行失败(%s): %s", act, e)
        result = {"code": 1, "msg": str(e)[:160]}
    _publish("command/result", {"action": act, "result": result, "ts": time.time()})
    return result


def start() -> dict:
    """按配置启动 MQTT（幂等）；未启用/未安装时安全返回"""
    global _client, _registered, _last_error
    cfg = _cfg()
    if not cfg["enabled"]:
        return get_status()
    if not cfg["host"]:
        _last_error = "未配置 mqtt_host"
        logger.warning("[MQTT] 已启用但未配置 mqtt_host，跳过启动")
        return get_status()
    if not paho_available():
        _last_error = "paho-mqtt 未安装"
        logger.warning("[MQTT] 已启用但未安装 paho-mqtt（pip install paho-mqtt），MQTT 功能禁用")
        return get_status()
    with _lock:
        if _client is not None:
            return get_status()
        try:
            client_id = f"musicnest-{os.getpid()}"
            client = _make_client(client_id)
            client.on_connect = _on_connect
            client.on_disconnect = _on_disconnect
            client.on_message = _on_message
            if hasattr(client, "reconnect_delay_set"):
                client.reconnect_delay_set(MIN_RECONNECT_DELAY, MAX_RECONNECT_DELAY)
            if cfg["username"]:
                client.username_pw_set(cfg["username"], cfg["password"])
            if cfg["tls"]:
                client.tls_set()
            client.connect_async(cfg["host"], cfg["port"], keepalive=60)
            client.loop_start()
            _client = client
            _last_error = ""
        except Exception as e:
            _last_error = str(e)[:160]
            logger.warning("[MQTT] 启动失败（不影响主功能）: %s", e)
            return get_status()
    if not _registered:
        try:
            from app.events import add_listener
            add_listener(on_event)
            _registered = True
        except Exception as e:
            logger.debug("[MQTT] 事件监听注册失败: %s", e)
    logger.info("[MQTT] 已启动: %s:%s tls=%s prefix=%s",
                cfg["host"], cfg["port"], cfg["tls"], cfg["prefix"])
    return get_status()


def stop() -> None:
    """停止 MQTT（幂等）"""
    global _client, _connected, _registered
    with _lock:
        client = _client
        _client = None
        _connected = False
    if _registered:
        try:
            from app.events import remove_listener
            remove_listener(on_event)
        except Exception:
            pass
        _registered = False
    if client is None:
        return
    try:
        client.loop_stop()
    except Exception:
        pass
    try:
        client.disconnect()
    except Exception:
        pass
    logger.info("[MQTT] 已停止")


def restart() -> dict:
    """配置热更新入口：先停后启（未启用时等价于 stop）"""
    stop()
    return start()
