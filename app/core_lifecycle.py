"""服务生命周期：小米客户端、轨道1/轨道2 启停、设备列表与后台循环

R6-A10：由 app/core.py 拆分而来，只做物理搬迁，逻辑未改动。
拆分模块统一通过 `_core.<name>` 晚绑定访问 core 提供的符号（函数/常量/可变全局），
使 `core.X = ...` 的 monkeypatch 与全局重绑定语义与拆分前一致。
"""

import asyncio
import contextlib
import logging
import time
from fastapi import FastAPI
from typing import Optional

from app.config import config
from app.miot.client import MinaHTTPClient

logger = logging.getLogger("musicnest")

from app import core as _core  # noqa: E402  循环导入：只做运行期属性访问

__all__ = [
    "_detect_lan_server_host",
    "_ensure_server_host",
    "lifespan",
    "_init_miot_client",
    "_monitor_lifecycle_lock",
    "_start_media_watcher",
    "_start_media_watcher_locked",
    "_stop_media_watcher",
    "_stop_media_watcher_locked",
    "_stop_monitor",
    "_stop_monitor_locked",
    "_device_refresh_loop",
    "_play_state_autosave_loop",
    "_start_monitor",
    "_start_monitor_locked",
    "_miot_init_lock",
    "_check_miot",
    "_device_list_cache",
    "_device_list_cache_at",
    "_DEVICE_LIST_CACHE_TTL",
    "_hardware_cache",
    "_get_device_list",
    "_restart_monitor_if_running",
    "_do_restart_monitor",
    "_get_target_device",
    "_get_device_hardware",
]


# ===== 生命周期 =====
def _detect_lan_server_host() -> str:
    """探测本机 LAN IP 并拼成服务地址，失败返回空串"""
    try:
        import socket
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            lan_ip = s.getsockname()[0]
        finally:
            s.close()
        if not lan_ip or lan_ip.startswith("127."):
            return ""
        return f"http://{lan_ip}:58092"
    except Exception:
        return ""


def _ensure_server_host() -> str:
    """H-1: 保证 server_host 不是 localhost。

    容器部署下 localhost 指向容器自身，音箱拉流必然失败。
    首次扫码/密码登录后立即探测一次 LAN IP，避免"重启后才出声"。
    """
    server_host = config.get("server_host", "") or ""
    if (not server_host) or ("localhost" in server_host) or ("127.0.0.1" in server_host):
        detected = _core._detect_lan_server_host()
        if detected:
            config.set("server_host", detected)
            logger.info(f"[Network] 自动检测 LAN IP: {detected} → server_host 已更新")
            return detected
        logger.warning("[Network] 无法检测 LAN IP，请手动配置「服务地址」(server_host)")
    return config.get("server_host", "") or server_host


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    """应用启动/关闭"""
    _core._app_start_time = time.time()
    logger.info("musicnest 启动中...")

    # A9/C2: 绑定事件循环，允许下载线程把事件投递到 Webhook worker
    try:
        from app.events import bind_loop
        bind_loop(asyncio.get_running_loop())
    except Exception as e:
        logger.debug(f"[Events] 事件循环绑定失败: {e}")

    # R6-C4: 事件 → 音箱 TTS 播报（默认关闭，监听者只做入队）
    try:
        from app.notify import register as _register_notify
        _register_notify()
    except Exception as e:
        logger.debug(f"[Notify] 事件播报注册失败（忽略）: {e}")

    # R6-C6: MQTT 双向（默认关闭；paho-mqtt 未安装时自动禁用，不影响主功能）
    try:
        from app.mqtt import start as _start_mqtt
        await asyncio.to_thread(_start_mqtt)
    except Exception as e:
        logger.debug(f"[MQTT] 启动失败（忽略）: {e}")

    # uvicorn 启动时会重新配置日志（dictConfig），可能覆盖我们在 _setup_debug_logging
    # 中设置的 propagate。此处重新确保 uvicorn/fastapi logger 传播到 root logger，
    # 使其错误日志也能写入 debug.log 文件。
    if config.get("debug_logging", True) and _core._debug_fh is not None:
        for name in ["uvicorn", "uvicorn.error", "uvicorn.access", "fastapi"]:
            lg = logging.getLogger(name)
            lg.propagate = True
            if not lg.handlers:
                lg.setLevel(logging.INFO)
        logger.debug("[DebugLog] 已重新应用 uvicorn/fastapi 日志 propagate 设置")

    # 初始化语音引擎
    _core._init_voice_engine()

    # R5-A1/R6-01: 先注册内置音源，再加载插件（插件同名覆盖会被注册中心拒绝）
    try:
        from app.search import get_all_providers
        await asyncio.to_thread(get_all_providers)
        from app.search.plugin_manager import ensure_plugins_loaded
        await asyncio.to_thread(ensure_plugins_loaded)
    except Exception as e:
        logger.debug(f"[Plugins] 启动期加载插件失败（忽略）: {e}")

    # N-5: 恢复上次的播放队列（只恢复状态，不自动开播）
    _core._load_play_state()

    # R5-07: 清理旧版本写入的 .nocover/.meta（旧缓存签名不带版本号）
    try:
        await asyncio.to_thread(_core._purge_legacy_cover_markers)
    except Exception as e:
        logger.debug(f"[Cover] 清理旧封面标记失败（忽略）: {e}")

    # 初始化下载数据库
    try:
        await _core.init_db()
        logger.info("下载数据库已初始化")
    except Exception as e:
        logger.error(f"下载数据库初始化失败: {e}")

    # 初始化定时扫描
    auto_scan = config.get("auto_scan_interval", 0)
    if auto_scan > 0:
        _core.scanner.set_auto_scan(auto_scan)
        logger.info(f"定时扫描已启动: 每 {auto_scan} 分钟")

    # 首次启动自动扫描（检测曲库是否为空，避免空库）
    _bg_scan_task: Optional[asyncio.Task] = None
    # 预声明后台任务，防止启动中途异常导致 shutdown 时 NameError
    _download_task: Optional[asyncio.Task] = None
    _sync_task: Optional[asyncio.Task] = None
    _device_refresh_task: Optional[asyncio.Task] = None
    _state_autosave_task: Optional[asyncio.Task] = None
    stats = _core.scanner.get_stats()
    if stats["total_songs"] == 0:
        # 先尝试从缓存加载
        if not _core.scanner._load_cache():
            logger.info("曲库为空，后台启动首次扫描...")
            async def _background_scan():
                try:
                    await _core.scanner.scan()
                    s = _core.scanner.get_stats()
                    logger.info(f"首次扫描完成: {s['total_songs']} 首歌曲, {s['total_albums']} 张专辑")
                except Exception as e:
                    logger.warning(f"首次扫描失败: {e}")
            _bg_scan_task = asyncio.create_task(_background_scan())
        else:
            s = _core.scanner.get_stats()
            logger.info(f"从缓存恢复曲库: {s['total_songs']} 首歌曲")

    # 启动下载 Worker
    from app.download.worker import set_scan_callback
    set_scan_callback(_core.scanner.scan_new)
    _core.set_scanner_ref(_core.scanner)  # 让worker共享main的scanner实例，避免缓存不同步
    _download_task = asyncio.create_task(_core.download_worker(poll_interval=5.0))
    logger.info("下载 Worker 已启动")

    # 启动歌单同步定时任务
    sync_interval = config.get("playlist_sync_interval", 1800)
    _sync_task = asyncio.create_task(_core.playlist_sync_worker(sync_interval=sync_interval))
    logger.info(f"歌单同步任务已启动, 间隔={sync_interval}s")

    # 如果已配置小米 token，自动连接
    token = config.miot_token
    user_id = config.get("miot_user_id", "")
    if token and user_id:
        await _core._init_miot_client(user_id, token)
        logger.info(f"小米客户端已初始化 (userId={user_id})")

        # 自动检测 LAN IP 作为 server_host 默认值
        _core._ensure_server_host()

        # 自动启动对话监控
        if config.get("conversation_monitor_enabled", True):
            await _core._start_monitor()

        # V-11: 设备列表低频刷新（启动失败/运行期新增设备自愈）
        _device_refresh_task = asyncio.create_task(_core._device_refresh_loop())
        # N-5: 播放状态定期落盘
        _state_autosave_task = asyncio.create_task(_core._play_state_autosave_loop())

        # 恢复闹钟任务
        _core._restore_alarms()

        # token 刷新采用纯被动 401 模式（v0.0.47 起），无需启动主动刷新循环

    # R6-B9: 多房间状态轮询（默认关闭；关闭时 start() 直接返回，不创建任务）
    try:
        from app.multiroom import multiroom
        multiroom.start()
    except Exception as e:
        logger.debug(f"[MultiRoom] 启动状态轮询失败（忽略）: {e}")

    yield

    # 关闭
    # R6-C6: 停止 MQTT 连接与事件监听
    try:
        from app.mqtt import stop as _stop_mqtt
        _stop_mqtt()
    except Exception as e:
        logger.debug(f"[MQTT] 关闭失败（忽略）: {e}")
    # 关闭共享代理客户端
    await _core._close_proxy_client()
    # R6-A9: 释放插件音源持有的客户端（内置 Provider 默认 no-op）
    try:
        from app.search.plugin_manager import plugin_manager
        await plugin_manager.aclose_all()
    except Exception as e:
        logger.debug(f"[Plugins] 关闭音源失败（忽略）: {e}")
    # B10: stop_refresh_loop 已是 no-op（纯被动 401 模式），移除死代码
    # 停止下载 Worker
    _core.stop_worker()
    if _download_task is not None:
        _download_task.cancel()
        try:
            await _download_task
        except asyncio.CancelledError:
            pass
    if _sync_task is not None:
        _sync_task.cancel()
        try:
            await _sync_task
        except asyncio.CancelledError:
            pass
    # 取消首次扫描后台任务
    if _bg_scan_task is not None and not _bg_scan_task.done():
        _bg_scan_task.cancel()
        try:
            await _bg_scan_task
        except (asyncio.CancelledError, Exception):
            pass

    # 取消定时器
    if _core._sleep_timer_task:
        await _core._safe_cancel(_core._sleep_timer_task)
    # 取消设备刷新 / 播放状态落盘任务（V-11 / N-5）
    for _task in (_device_refresh_task, _state_autosave_task):
        if _task is not None and not _task.done():
            _task.cancel()
            try:
                await _task
            except (asyncio.CancelledError, Exception):
                pass
    # 关闭前最后落盘一次播放状态
    try:
        await asyncio.to_thread(_core._persist_play_state_sync)
    except Exception:
        pass
    for aid, task in list(_core._alarm_tasks.items()):
        await _core._safe_cancel(task)
    _core._alarm_tasks.clear()
    # V-6: 成对停止轨道1/轨道2
    await _core._stop_monitor()
    # R6-B9: 停止多房间状态轮询（不影响设备当前播放）
    try:
        from app.multiroom import multiroom
        await multiroom.stop_task()
    except Exception as e:
        logger.debug(f"[MultiRoom] 停止状态轮询失败（忽略）: {e}")
    if _core.miot_client:
        await _core.miot_client.close()
    await _core.miauth.close()
    # 关闭 kuwo 共享 httpx 客户端，避免连接池泄漏
    try:
        from app.search.kuwo import close_client as kuwo_close
        await kuwo_close()
    except Exception:
        pass
    # 关闭 netease 共享 httpx 客户端
    try:
        from app.search.netease import close_client as netease_close
        await netease_close()
    except Exception:
        pass
    logger.info("musicnest 已停止")


# ===== 辅助函数 =====
async def _init_miot_client(user_id: str, service_token: str) -> None:
    # 关闭旧 client（重新登录场景），避免 httpx 连接池泄漏和 callback 累积
    if _core.miot_client is not None:
        try:
            await _core.miot_client.close()
        except Exception:
            pass
    # 清空 token_refresh 中累积的旧回调，避免对新 client 重复调用
    from app.miot.token_refresh import clear_client_callbacks
    clear_client_callbacks()
    ssecurity = config.get("miot_ssecurity", "")
    device_id = config.get("miot_device_id", "")
    _core.miot_client = _core.MinaHTTPClient(user_id, service_token, device_id, ssecurity)
    # 注入 401 自动刷新回调
    from app.miot.token_refresh import handle_token_expired
    _core.miot_client.set_token_expired_callback(
        lambda: handle_token_expired(_core.miauth)
    )


# R-17: 轨道1/轨道2 生命周期锁——配置接口与设备刷新循环并发启停时只允许一个生效
_monitor_lifecycle_lock = asyncio.Lock()


async def _start_media_watcher(devices: Optional[list[dict]] = None) -> None:
    """V-6: 独立启停轨道2（不再依附于 _start_monitor）

    关闭 media_watcher_enabled 时也会主动 stop 旧实例，避免"关了还在空转"。
    R-17: 与 _start_monitor/_stop_monitor 共用生命周期锁，防止并发启停泄漏实例。
    """
    async with _core._monitor_lifecycle_lock:
        await _core._start_media_watcher_locked(devices)


async def _start_media_watcher_locked(devices: Optional[list[dict]] = None) -> None:
    if _core.media_watcher is not None:
        try:
            await _core.media_watcher.stop()
        except Exception as e:
            logger.warning(f"[MediaWatcher] 停止旧实例失败: {e}")
        _core.media_watcher = None
    if not _core.miot_client:
        return
    if not config.get("media_watcher_enabled", True):
        logger.info("[MediaWatcher] 配置已关闭轨道2，跳过启动")
        return
    # R-4: 对话监控是主开关——关闭后不再单独拉起轨道2（monitor=None 时只会 stop 不执行指令）
    if not config.get("conversation_monitor_enabled", True):
        logger.info("[MediaWatcher] 对话监控已关闭，跳过轨道2 启动")
        return
    if devices is None:
        try:
            devices = await _core._get_device_list()
        except Exception as e:
            logger.warning(f"[MediaWatcher] 获取设备列表失败: {e}")
            devices = []
    watcher_interval = config.get("media_watcher_interval", 0.2)
    watcher = _core.MediaWatcher(_core.miot_client, _core.monitor, watcher_interval)
    watcher.register_intercept_callback("voice", _core._on_native_playback_intercept)
    # R6-B9: 拦截观察者（只记录该设备的多房间拦截状态，不改变拦截行为）
    from app.multiroom import multiroom as _multiroom

    async def _multiroom_intercept_observer(device_id: str, query=None) -> None:
        _multiroom.note_intercept(device_id, query)

    watcher.register_intercept_callback("multiroom", _multiroom_intercept_observer)
    await watcher.start(devices or [])
    _core.media_watcher = watcher
    logger.info(f"[MediaWatcher] 轨道2 已启动 (interval={watcher_interval}s, mode={watcher.get_status().get('native_guard_mode')})")


async def _stop_media_watcher() -> None:
    async with _core._monitor_lifecycle_lock:
        await _core._stop_media_watcher_locked()


async def _stop_media_watcher_locked() -> None:
    if _core.media_watcher is not None:
        try:
            await _core.media_watcher.stop()
        except Exception as e:
            logger.warning(f"[MediaWatcher] 停止失败: {e}")
        _core.media_watcher = None
        logger.info("[MediaWatcher] 轨道2 已停止")


async def _stop_monitor() -> None:
    """V-6: 成对停止轨道1 + 轨道2"""
    async with _core._monitor_lifecycle_lock:
        await _core._stop_monitor_locked()


async def _stop_monitor_locked() -> None:
    await _core._stop_media_watcher_locked()
    if _core.monitor is not None:
        try:
            await _core.monitor.stop()
        except Exception as e:
            logger.warning(f"[Monitor] 停止失败: {e}")
        _core.monitor = None
        logger.info("[Monitor] 轨道1 已停止")


async def _device_refresh_loop() -> None:
    """V-11 / A④: 设备列表低频刷新 + 失败退避重试

    - 运行期新增设备自动纳入轨道1/轨道2（此前只在启动时读一次）
    - 启动时"未发现设备"或监控意外退出后自愈重启
    - 拉取失败按 30s→60s→…→300s 退避，成功后恢复基础间隔
    """
    interval = int(config.get("monitor_device_refresh_interval", 60) or 60)
    interval = max(20, min(600, interval))
    backoff = interval
    await asyncio.sleep(min(15, interval))  # 启动后稍等，避开登录/初始化
    while True:
        # Q-9: 每轮重读配置，保存后无需重启即可生效（与 _CONFIG_NUM_RANGES 的在线可改一致）
        try:
            interval = max(20, min(600, int(config.get("monitor_device_refresh_interval", 60) or 60)))
        except (TypeError, ValueError):
            interval = 60
        healthy = False
        try:
            if _core.miot_client and config.get("conversation_monitor_enabled", True):
                devices = await _core._get_device_list(use_cache=False)
                if devices:
                    healthy = True
                    # Q-11: 按最新设备列表裁剪勾选，清掉旧账号/拼错 ID 留下的幽灵设备
                    try:
                        _valid_ids = {d.get("deviceID", "") for d in devices if d.get("deviceID")}
                        _selections = config.get("device_selections", {}) or {}
                        _pruned = {k: v for k, v in _selections.items() if k in _valid_ids}
                        if _pruned != _selections:
                            config.set("device_selections", _pruned)
                            logger.info(
                                "[Monitor] 已清理 %d 个不存在的设备勾选",
                                len(_selections) - len(_pruned),
                            )
                    except Exception as _e:
                        logger.debug(f"[Monitor] 裁剪设备勾选失败: {_e}")
                    if _core.monitor is not None:
                        _core.monitor.update_devices(devices)
                    if _core.media_watcher is not None:
                        _core.media_watcher.update_devices(devices)
                    if _core.monitor is None or not _core.monitor.is_running:
                        logger.info("[Monitor] 检测到监控未运行，自动重启")
                        await _core._start_monitor()
                    elif _core.media_watcher is None and config.get("media_watcher_enabled", True):
                        await _core._start_media_watcher(devices)
                else:
                    logger.info("[Monitor] 设备列表为空，%ds 后重试", min(backoff * 2, 300))
            elif config.get("conversation_monitor_enabled", True):
                healthy = True
            else:
                # R-4: 对话监控关闭时不再单独拉起轨道2（A③），并回收可能残留的实例，
                # 否则 ≤60s 内轨道2 会在 monitor=None 的情况下空转并对任何原生起播发 stop。
                if _core.media_watcher is not None:
                    logger.info("[Monitor] 对话监控已关闭，回收轨道2实例")
                    await _core._stop_media_watcher()
                healthy = True
        except Exception as e:
            logger.warning(f"[Monitor] 设备刷新失败: {e}")
        if healthy:
            backoff = interval
        else:
            backoff = min(max(30, backoff * 2), 300)
        await asyncio.sleep(backoff)


async def _play_state_autosave_loop() -> None:
    """N-5: 播放状态定期落盘（20s，落盘走线程避免阻塞事件循环）"""
    while True:
        await asyncio.sleep(20)
        if _core.play_state.playlist:
            await asyncio.to_thread(_core._persist_play_state_sync)


async def _start_monitor() -> None:
    async with _core._monitor_lifecycle_lock:
        await _core._start_monitor_locked()


async def _start_monitor_locked() -> None:
    if not _core.miot_client:
        return
    if not config.get("conversation_monitor_enabled", True):
        await _core._stop_monitor_locked()
        return

    # H-3: 重复登录/重开监控时先停掉旧实例，避免旧循环继续以 0.2s 轮询已关闭的 client
    await _core._stop_media_watcher_locked()
    if _core.monitor is not None:
        try:
            await _core.monitor.stop()
        except Exception as e:
            logger.warning(f"[Monitor] 停止旧实例失败: {e}")
        _core.monitor = None

    poll_interval = config.get("poll_interval", 0.2)
    _core.monitor = _core.ConversationMonitor(_core.miot_client, poll_interval)

    # 注册日志回调
    async def log_callback(device_id: str, msg: dict) -> None:
        query = msg.get("query", "")
        answer = msg.get("answer", "")
        logger.info(f"[对话] device={device_id[:8]}... query=\"{query}\" answer=\"{answer}\"")

    _core.monitor.register_callback("logger", log_callback)
    # 注册语音指令回调
    _core.monitor.register_callback("voice", _core._on_voice_message)

    # 获取设备列表并启动（强制刷新，确保启动时拿到最新列表）
    devices = await _core._get_device_list(use_cache=False)
    if devices:
        logger.info(f"发现 {len(devices)} 个设备，启动对话监控 (poll_interval={poll_interval}s)")
        await _core.monitor.start(devices)
        # 启动轨道2：媒体状态高频轮询（兜底机制）
        await _core._start_media_watcher_locked(devices)
    else:
        # V-11: 不再永久放弃——交给设备刷新任务重试，并记录错误供 /api/monitor/status 观测
        logger.warning("未发现设备，跳过对话监控（将由设备刷新任务自动重试）")
        _core.monitor.set_last_error("启动时未发现设备")


_miot_init_lock = asyncio.Lock()


async def _check_miot() -> MinaHTTPClient:
    """检查并返回 miot_client"""
    if _core.miot_client is not None:
        return _core.miot_client
    async with _core._miot_init_lock:
        # 双重检查
        if _core.miot_client is not None:
            return _core.miot_client
        token = config.miot_token
        user_id = config.get("miot_user_id", "")
        if token and user_id:
            await _core._init_miot_client(user_id, token)
        else:
            raise ValueError("小米账号未配置，请先授权登录")
    assert _core.miot_client is not None
    return _core.miot_client


# ===== 设备列表缓存（TTL 60s，避免高频远程调用） =====
_device_list_cache: list[dict] = []


_device_list_cache_at: float = 0.0


_DEVICE_LIST_CACHE_TTL = 60.0  # 秒


# 设备 hardware 型号永久缓存（设备型号不会变）
_hardware_cache: dict[str, str] = {}


async def _get_device_list(use_cache: bool = True) -> list[dict]:
    """获取设备列表（带 60s TTL 缓存）

    Args:
        use_cache: True 时优先用缓存；False 强制刷新
    """
    now = time.time()
    if use_cache and _core._device_list_cache and (now - _core._device_list_cache_at) < _core._DEVICE_LIST_CACHE_TTL:
        return _core._device_list_cache
    client = await _core._check_miot()
    devices = await client.get_device_list()
    if devices:
        _core._device_list_cache = devices
        _core._device_list_cache_at = now
    return devices or []


def _restart_monitor_if_running() -> None:
    """如果监控在运行，重启它以应用新配置。

    L-12: 保留为配置热更新入口（/api/config 变更监控相关配置时调用），
    不再是无调用点的死代码。
    """
    if _core.monitor is not None and _core.monitor.is_running:
        logger.info("监控配置已更新，正在重启监控")
        asyncio.ensure_future(_core._do_restart_monitor())


async def _do_restart_monitor() -> None:
    # 持有 _miot_init_lock 重启：防止与 logout/_start_monitor 并发交错，
    # 出现刚重建的 monitor 被 logout 置 None 或重复创建 watcher
    async with _core._miot_init_lock:
        if _core.monitor:
            await _core.monitor.stop()
            _core.monitor = None
        await _core._start_monitor()


async def _get_target_device() -> Optional[str]:
    """获取播放目标设备（P2-2: 优先使用用户选择的设备，否则第一个在线且已勾选的设备）"""
    try:
        devices = await _core._get_device_list()
        selections: dict = config.get("device_selections", {})
        preferred = config.get("preferred_device_id", "")
        if preferred:
            for d in devices:
                did = d.get("deviceID", "")
                if did == preferred and d.get("presence") == "online" and selections.get(did, False):
                    return did
        for d in devices:
            did = d.get("deviceID", "")
            if d.get("presence") == "online" and selections.get(did, False):
                return did
        return None
    except Exception:
        return None


async def _get_device_hardware(device_id: str) -> str:
    """根据 device_id 查询设备的 hardware 型号（带永久缓存，设备型号不会变）"""
    # 设备型号不会变，永久缓存
    if device_id in _core._hardware_cache:
        return _core._hardware_cache[device_id]
    try:
        devices = await _core._get_device_list()
        for d in devices:
            if d.get("deviceID", "") == device_id:
                hw = d.get("hardware", "")
                _core._hardware_cache[device_id] = hw
                return hw
        return ""
    except Exception:
        return ""
