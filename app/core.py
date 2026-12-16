"""musicnest - 共享运行时（配置 / 全局状态 / 辅助函数 / 生命周期）

本模块由 app/main.py 拆分而来（P2-10）：只做物理搬迁，逻辑未改动。
路由按域拆分到 app/routers/*，本模块不注册任何路由。
"""


import asyncio
import contextlib
import copy
import hashlib
import ipaddress
import json
import logging
import os
import re
import socket
import time
import uuid
from datetime import datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response

from jinja2 import Environment, FileSystemLoader

import httpx

templates_dir = Path(__file__).parent / "templates"
_jinja_env = Environment(loader=FileSystemLoader(str(templates_dir)), autoescape=True)


def _render_template(name: str, request: Request) -> HTMLResponse:
    template = _jinja_env.get_template(name)
    html = template.render({"request": request})
    return HTMLResponse(html)


from app.config import (
    DEFAULT_CONFIG,
    CONFIG_ENUM_VALUES as _CONFIG_ENUM_VALUES,
    CONFIG_IGNORED_KEYS as _CONFIG_IGNORED_KEYS,
    CONFIG_NUM_RANGES as _CONFIG_NUM_RANGES,
    CONFIG_VALIDATORS as _CONFIG_VALIDATORS,
    REDACTED_CONFIG_KEYS as _REDACTED_CONFIG_KEYS,
    config,
)
from app.version import __version__
from app.miot.auth import MiAuth, _generate_device_id
from app.miot.client import MinaHTTPClient
from app.miot.hardware import needs_music_api, needs_mp3
from app.engine.monitor import ConversationMonitor
from app.engine.media_watcher import MediaWatcher
from app.engine.voice import VoiceEngine, VoiceCommand, _default_commands
from app.search.kuwo import search_by_keyword, search as kuwo_search
from app.search.netease import (
    search as netease_search,
    verify_cookie as netease_verify_cookie,
    get_playlist_tracks as netease_get_playlist_tracks,
)
from app.music.scanner import MusicScanner, song_key
from app.download.tracker import (
    init_db,
    add_task,
    get_tasks,
    get_task_by_id,
    get_download_stats,
    update_task_status,
    delete_task,
    clear_finished_tasks,
    cancel_task,
    retry_all_failed,
    is_synced,
    get_synced_ids,
    record_sync,
    toggle_favorite,
    get_favorite_filepaths,
    is_favorite,
    record_play_history,
    get_history_filepaths,
    get_history_entries,
    get_history_counts,
)
from app.download.worker import download_worker, playlist_sync_worker, stop_worker, set_scanner_ref

# A12: 入口模块继续对外暴露这些名字（routers 从 app.core 导入），
# 显式声明为公共 API，避免被静态检查误判为 unused import。
__all__ = [
    "DEFAULT_CONFIG", "config", "logger", "miauth", "miot_client", "monitor",
    "media_watcher", "scanner", "voice_engine", "play_state", "PlayMode",
    "lifespan",
    # 由本模块转出给 app/routers/* 的符号
    "__version__", "_generate_device_id",
    "netease_search", "netease_verify_cookie", "netease_get_playlist_tracks",
    "kuwo_search", "search_by_keyword",
    "init_db", "add_task", "get_tasks", "get_task_by_id", "get_download_stats",
    "update_task_status", "delete_task", "clear_finished_tasks", "cancel_task",
    "retry_all_failed", "is_synced", "get_synced_ids", "record_sync",
    "toggle_favorite", "get_favorite_filepaths", "is_favorite",
    "record_play_history", "get_history_filepaths", "get_history_entries",
    "get_history_counts",
    "download_worker", "playlist_sync_worker", "stop_worker", "set_scanner_ref",
    "song_key", "MusicScanner", "MinaHTTPClient", "VoiceCommand",
]

logging.getLogger().setLevel(logging.INFO)
# 压制 httpx 的 HTTP Request 日志
logging.getLogger("httpx").setLevel(logging.WARNING)

logger = logging.getLogger("musicnest")

# ===== 调试日志 =====
_DEBUG_LOG_PATH = "/data/debug.log"
# A8: 进程启动时间（/healthz uptime）
_APP_STARTED_AT = time.time()
# C1: 最近一次语音指令的执行结果（供 /api/voice/intent 返回 result_text）
_last_voice_result: str = ""
_debug_fh: Optional[logging.FileHandler] = None

def _setup_debug_logging():
    """设置调试日志文件，输出所有 DEBUG 级别日志

    幂等：重复调用不会重复添加 handler，避免日志重复输出。
    """
    global _debug_fh
    root = logging.getLogger()

    # 如果已存在 handler，先移除（避免重复添加 + 支持重新配置）
    if _debug_fh is not None:
        try:
            root.removeHandler(_debug_fh)
            _debug_fh.close()
        except Exception:
            pass
        _debug_fh = None

    if not config.get("debug_logging", True):
        logger.info("[DebugLog] 调试日志已关闭")
        return

    try:
        # A8: 日志轮转（20MB × 5），避免 NAS 长期运行把磁盘写满
        from logging.handlers import RotatingFileHandler
        fh = RotatingFileHandler(
            _DEBUG_LOG_PATH, mode="a", maxBytes=20 * 1024 * 1024,
            backupCount=5, encoding="utf-8",
        )
        fh.setLevel(logging.DEBUG)
        fh.setFormatter(logging.Formatter(
            "%(asctime)s [%(levelname)s] [%(name)s] %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S"
        ))
        # 给 root logger 添加文件 handler（捕获所有模块的日志）
        root.addHandler(fh)
        _debug_fh = fh
        # 设置所有 musicnest 相关 logger 到 DEBUG 级别
        # 注意：部分模块使用 logging.getLogger(__name__)，logger 名称为模块路径
        for name in [
            # 使用自定义 logger 名的模块
            "musicnest", "musicnest.voice", "musicnest.kuwo",
            "musicnest.auth", "musicnest.config", "musicnest.netease",
            "musicnest.token_refresh", "musicnest.download", "musicnest.tracker",
            # 使用 __name__ 的模块（logger 名 = 模块路径）
            "app.miot.client",
            "app.engine.monitor", "app.engine.media_watcher", "app.engine.player",
            "app.music.scanner",
        ]:
            logging.getLogger(name).setLevel(logging.DEBUG)
        # 确保第三方库的 ERROR 级别日志也能被捕获（web 端报错的关键来源）
        # 设置 propagate=True 使 uvicorn/fastapi 日志传播到 root logger（写入 debug.log）
        for name in ["uvicorn", "uvicorn.error", "uvicorn.access", "fastapi"]:
            lg = logging.getLogger(name)
            lg.setLevel(logging.INFO)
            lg.propagate = True
        logger.info("[DebugLog] 调试日志已启用: %s", _DEBUG_LOG_PATH)
    except Exception as e:
        logger.warning("[DebugLog] 调试日志设置失败: %s", e)

_setup_debug_logging()

netease_cookie = config.get("netease_cookie", "") or config.get("netease", {}).get("cookie", "")
if netease_cookie:
    logger.info("[Netease] Cookie 状态: 已配置 (%d 字符)", len(netease_cookie))
else:
    logger.info("[Netease] Cookie 状态: 未配置，下载受限")

# ===== 全局服务实例 =====
miauth = MiAuth()
_saved_device_id = config.get("miot_device_id", "")
if _saved_device_id:
    miauth.set_device_id(_saved_device_id)
miot_client: MinaHTTPClient | None = None
monitor: ConversationMonitor | None = None
media_watcher: MediaWatcher | None = None
scanner = MusicScanner(config.get("music_path", "/music"))
voice_engine = VoiceEngine()






# ===== 播放状态（全局） =====

# 播放队列窗口字段（R5-14：轮询只回传渲染/播放必需字段）
_PLAYLIST_WINDOW_KEYS = (
    "_idx", "filepath", "title", "artist", "album", "duration", "cover_url", "format",
)


class PlayMode(str, Enum):
    SINGLE = "single"            # 单曲播放（播完停）
    SINGLE_LOOP = "single_loop"  # 单曲循环
    LIST = "list"                # 列表播放（播完停）
    LIST_LOOP = "list_loop"      # 列表循环
    SHUFFLE = "shuffle"          # 随机播放


# 播放模式图标映射
PLAY_MODE_ICONS = {
    PlayMode.SINGLE: "bi-music-note",
    PlayMode.SINGLE_LOOP: "bi-arrow-repeat",
    PlayMode.LIST: "bi-list",
    PlayMode.LIST_LOOP: "bi-arrow-repeat",
    PlayMode.SHUFFLE: "bi-shuffle",
}

# 播放模式切换顺序
_PLAY_MODE_ORDER = [
    PlayMode.SINGLE,
    PlayMode.SINGLE_LOOP,
    PlayMode.LIST,
    PlayMode.LIST_LOOP,
    PlayMode.SHUFFLE,
]


class PlayState:
    def __init__(self):
        self.current_index: Optional[int] = None   # 当前歌曲索引
        self.playlist: list = []                    # 完整歌单 [{title, artist, filepath, ...}]
        self.mode: PlayMode = PlayMode.SINGLE       # 播放模式
        self.is_playing: bool = False               # 是否正在播放
        self.device_id: Optional[str] = None         # 播放设备ID
        self.volume: int = 50                       # 当前音量 0-100
        self.duration: int = 0                      # 当前歌曲时长（秒）
        self._play_start_time: float = 0.0           # 当前曲开始时间戳（monotonic秒），用于本地进度估算
        self._pause_elapsed: float = 0.0             # 暂停时已播放的秒数，恢复时用于回退 _play_start_time
        self._loop_zero_count: int = 0               # 连续 position=0 计数，用于单曲循环检测防误判
        self.source: str = "device"                  # R6-05: 状态来源 device / local（本机播放）

    def current_song(self) -> Optional[dict]:
        # R6-09: 队列可能被脚本写入非 dict 元素，current_song 始终返回 dict/None
        if self.current_index is not None and 0 <= self.current_index < len(self.playlist):
            song = self.playlist[self.current_index]
            return song if isinstance(song, dict) else None
        return None

    def _get_next_index(self) -> Optional[int]:
        length = len(self.playlist)
        if length == 0 or self.current_index is None:
            return None
        if self.mode == PlayMode.SINGLE:
            return None  # 单曲播完停
        elif self.mode == PlayMode.SINGLE_LOOP:
            return self.current_index  # 单曲循环
        elif self.mode == PlayMode.LIST:
            nxt = self.current_index + 1
            return nxt if nxt < length else None
        elif self.mode == PlayMode.LIST_LOOP:
            return (self.current_index + 1) % length
        elif self.mode == PlayMode.SHUFFLE:
            if length == 1:
                return 0
            import random as _random
            # 排除当前歌曲，避免"下一首"返回正在播放的曲
            candidates = [i for i in range(length) if i != self.current_index]
            return _random.choice(candidates)
        return None

    def _get_prev_index(self) -> Optional[int]:
        length = len(self.playlist)
        if length == 0 or self.current_index is None:
            return None
        # SHUFFLE 模式下"上一首"重播当前歌曲（无历史记录可回退）
        if self.mode == PlayMode.SHUFFLE:
            return self.current_index
        prev = self.current_index - 1
        if prev < 0:
            # 根据模式决定是否回绕
            if self.mode == PlayMode.LIST_LOOP:
                return length - 1
            return None
        return prev

    def get_state_dict(self, playlist_limit: Optional[int] = None) -> dict:
        """Q-5/R5-11/R5-14: 只返回 current_index 附近的队列窗口

        `/api/player/state` 被前端每 5s 轮询，2 万首队列时全量返回约 2MB/次。
        默认截取 current_index 周围 60 首（约 16KB，含 playlist_offset/truncated），
        队列明细由 /api/player/playlist 按需获取。
        limit=0 表示不要队列（只返回状态）。
        """
        song = self.current_song()
        playlist = self.playlist
        total = len(playlist)
        offset = 0
        truncated = False
        limit = playlist_limit if isinstance(playlist_limit, int) else 60
        if limit <= 0:
            offset = self.current_index if isinstance(self.current_index, int) else 0
            playlist = []
            truncated = total > 0
        elif total > limit:
            idx = self.current_index if isinstance(self.current_index, int) else 0
            start = max(0, min(idx - limit // 2, total - limit))
            # R5-14: 窗口只保留前端渲染/播放必需字段（完整元数据走
            # /api/player/playlist），60 首约 10KB，满足“轮询 <20KB”目标。
            playlist = [
                {k: s[k] for k in _PLAYLIST_WINDOW_KEYS if k in s}
                for s in playlist[start:start + limit]
                if isinstance(s, dict)
            ]
            offset = start
            truncated = True
        else:
            # R6-09: 非窗口分支同样过滤非 dict 元素，避免 state.playlist 出现字符串
            playlist = [s for s in playlist if isinstance(s, dict)]
        return {
            "current_index": self.current_index,
            "song": song,
            "source": self.source,
            "playlist_length": total,
            "playlist": playlist,
            "playlist_offset": offset,
            "playlist_truncated": truncated,
            "mode": self.mode.value,
            "mode_icon": PLAY_MODE_ICONS.get(self.mode, "bi-music-note"),
            "is_playing": self.is_playing,
            "volume": self.volume,
            "duration": self.duration,
        }

    def stop_playing(self) -> None:
        """停止播放，重置所有运行时状态"""
        self.is_playing = False
        self._play_start_time = 0.0
        self._pause_elapsed = 0.0


play_state = PlayState()
_play_lock = asyncio.Lock()  # 保护 play_state 跨 await 并发修改的关键序列


# ===== N-5: 播放状态轻量持久化 =====
# 重启后"下一首/上一首/快进/播完这首停/什么歌"仍能工作；只恢复状态，不自动开播。
_PLAY_STATE_PATH = Path(os.environ.get("DB_PATH", "/data/musicnest.db")).parent / "play_state.json"
_play_state_save_task: Optional[asyncio.Task] = None


def _play_state_window(size: int = 500) -> tuple[list, int]:
    """N-14: 按 current_index 截取快照窗口，并把下标平移到窗口内

    旧实现固定取 `playlist[-500:]`，但 current_index 是全局下标，
    队列 >500 首时重启会判定越界并静默归 0。
    """
    playlist = play_state.playlist or []
    idx = play_state.current_index if isinstance(play_state.current_index, int) else 0
    if len(playlist) <= size:
        return list(playlist), idx
    start = max(0, min(idx - size // 2, len(playlist) - size))
    return playlist[start:start + size], idx - start


def _play_state_snapshot() -> dict:
    window, win_index = _play_state_window()
    return {
        "current_index": win_index,
        "device_id": play_state.device_id,
        "mode": play_state.mode.value,
        "volume": play_state.volume,
        "duration": play_state.duration,
        "playlist": window,
        "saved_at": time.time(),
    }


def _persist_play_state_sync() -> None:
    try:
        _PLAY_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = _PLAY_STATE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(_play_state_snapshot(), ensure_ascii=False), encoding="utf-8")
        tmp.replace(_PLAY_STATE_PATH)
    except Exception as e:
        logger.debug(f"[PlayState] 持久化失败: {e}")


async def _persist_play_state_soon() -> None:
    """去抖持久化：短时间内的多次变更只落盘一次"""
    global _play_state_save_task
    await asyncio.sleep(0.5)
    await asyncio.to_thread(_persist_play_state_sync)
    _play_state_save_task = None


def _schedule_play_state_save() -> None:
    global _play_state_save_task
    try:
        if _play_state_save_task is None or _play_state_save_task.done():
            _play_state_save_task = asyncio.create_task(_persist_play_state_soon())
    except RuntimeError:
        pass  # 无事件循环（同步上下文）时跳过


def _load_play_state() -> None:
    """启动时恢复播放队列（不自动开播）"""
    try:
        if not _PLAY_STATE_PATH.exists():
            return
        data = json.loads(_PLAY_STATE_PATH.read_text(encoding="utf-8"))
        playlist = data.get("playlist")
        if not isinstance(playlist, list):
            playlist = []
        playlist = [s for s in playlist if isinstance(s, dict)]
        play_state.playlist = playlist
        idx = data.get("current_index")
        if isinstance(idx, int) and 0 <= idx < len(playlist):
            play_state.current_index = idx
        else:
            play_state.current_index = 0 if playlist else None
        dev = data.get("device_id")
        play_state.device_id = dev if isinstance(dev, str) and dev else None
        for m in PlayMode:
            if m.value == data.get("mode"):
                play_state.mode = m
                break
        vol = data.get("volume")
        if isinstance(vol, int) and 0 <= vol <= 100:
            play_state.volume = vol
        dur = data.get("duration")
        if isinstance(dur, (int, float)) and dur >= 0:
            play_state.duration = int(dur)
        play_state.is_playing = False
        logger.info(
            "[PlayState] 已恢复播放状态: %d 首 index=%s mode=%s device=%s",
            len(playlist), play_state.current_index, play_state.mode.value,
            (play_state.device_id or "")[:12],
        )
    except Exception as e:
        logger.warning(f"[PlayState] 恢复失败: {e}")


from collections import OrderedDict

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
    if host.startswith(_PROXY_PRIVATE_PREFIXES):
        return False
    return any(host == h or host.endswith("." + h) for h in _PROXY_ALLOWED_HOSTS)


async def _validate_proxy_request_hook(request: httpx.Request) -> None:
    """httpx request 事件钩子：代理发起的每一跳请求（含重定向）域名都必须在白名单内。

    AsyncClient 会 await 该钩子，因此必须是 async 函数。
    """
    if not _is_allowed_proxy_host(str(request.url)):
        raise httpx.RequestError(f"代理目标域名不在白名单: {request.url.host}")


_local_addr_cache: tuple[float, set[str]] = (0.0, set())


def _local_ip_addresses() -> set[str]:
    """N-18: 探测本机实际地址集合（缓存 60s），用于校验下发 URL 的本机白名单"""
    global _local_addr_cache
    now = time.time()
    cached_at, cached = _local_addr_cache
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
    _local_addr_cache = (now, addrs)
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
            if _is_private_or_linklocal(host) and host not in _local_ip_addresses():
                logger.warning(
                    "[Security] server_host=%s 不是本机地址，拒绝下发该播放 URL", host
                )
                return False
            return target.path.startswith("/api/music/")
    except Exception:
        pass
    return _is_allowed_proxy_host(url)


# 共享 httpx 客户端（复用连接池，避免每次代理请求都新建 TCP 连接）
_proxy_client: Optional[httpx.AsyncClient] = None


async def _get_proxy_client() -> httpx.AsyncClient:
    """获取共享的代理 httpx 客户端，复用连接池提升性能"""
    global _proxy_client
    if _proxy_client is None or _proxy_client.is_closed:
        _proxy_client = httpx.AsyncClient(
            timeout=httpx.Timeout(60.0, connect=15.0),
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
            event_hooks={"request": [_validate_proxy_request_hook]},
        )
    return _proxy_client


async def _close_proxy_client() -> None:
    """关闭共享代理客户端（lifespan 关闭时调用）"""
    global _proxy_client
    if _proxy_client is not None:
        await _proxy_client.aclose()
        _proxy_client = None


# ===== 睡眠定时 =====
# F5: 升级为支持多种停止条件的统一调度器
# - duration: X 分钟后停止（兼容原有逻辑）
# - end_of_song: 播完当前歌曲后停止
# - end_of_album: 播完当前专辑后停止

_sleep_timer_task: Optional[asyncio.Task] = None
_sleep_timer_remaining: int = 0  # 剩余秒数，用于前端轮询（duration 模式）
_sleep_timer_mode: str = ""  # 当前定时模式：duration / end_of_song / end_of_album
_sleep_timer_target_album: str = ""  # end_of_album 模式记录目标专辑名
_sleep_timer_start_song: str = ""  # 记录启动时的歌曲名（避免立即触发）
_sleep_fade_active: bool = False  # R6-B2: 淡出进行中标志，duck/恢复不得把音量拉回去


def is_sleep_fading() -> bool:
    """R6-B2: 睡眠淡出是否正在执行（供 media_watcher 的 duck 仲裁使用）"""
    return _sleep_fade_active


async def _sleep_fade_out_and_stop(device_id: str) -> None:
    """B2: 睡眠定时到点淡出后停止（sleep_fade_seconds=0 时直接停止）

    淡出期间统一走这里设音量，避免其它音量写入把音量拉回去打断淡出。
    R6-B2: 用 _sleep_fade_active 与 MediaWatcher 的 duck/restore 做仲裁。
    """
    global _sleep_fade_active
    fade = int(config.get("sleep_fade_seconds", 10) or 0)
    client = await _check_miot()
    if client and device_id and fade > 0:
        _sleep_fade_active = True
        try:
            start_vol = int(play_state.volume or 0)
            step = max(1, int(start_vol / max(1, fade)))
            vol = start_vol
            while vol > 0:
                vol = max(0, vol - step)
                await client.set_volume(device_id, vol)
                await asyncio.sleep(1)
        except Exception as e:
            logger.debug(f"[Timer] 淡出失败（继续停止）: {e}")
        finally:
            _sleep_fade_active = False
    if client and device_id:
        await client.stop_all_media(device_id)


async def _sleep_timer(minutes: int):
    """倒计时后停止播放（duration 模式，兼容原有接口）"""
    global _sleep_timer_remaining, _sleep_timer_mode, _sleep_timer_task
    try:
        total_seconds = minutes * 60
        for remaining in range(total_seconds, 0, -1):
            _sleep_timer_remaining = remaining
            await asyncio.sleep(1)
        _sleep_timer_remaining = 0
        try:
            client = await _check_miot()
            if client and play_state.device_id:
                # B2: 先淡出再停止，避免睡前被突然掐断
                await _sleep_fade_out_and_stop(play_state.device_id)
                async with _play_lock:
                    play_state.stop_playing()
                logger.info("[Timer] 睡眠定时结束，已停止所有媒体播放")
        except Exception as e:
            logger.error(f"[Timer] 停止播放失败: {e}", exc_info=True)
    finally:
        # L-4: 倒计时结束后重置模式与任务引用，避免状态里残留 mode=duration
        _sleep_timer_mode = ""
        _sleep_timer_remaining = 0
        _sleep_timer_task = None


async def _sleep_timer_smart(mode: str):
    """F5: 智能睡眠定时器 — 监听播放状态变化触发停止

    Args:
        mode: "end_of_song" — 当前歌曲结束后停止
              "end_of_album" — 当前专辑所有歌曲结束后停止
    """
    global _sleep_timer_target_album, _sleep_timer_start_song, _sleep_timer_task, _sleep_timer_mode, _sleep_timer_remaining
    # 记录启动时的歌曲和专辑
    current_song = play_state.current_song()
    if not current_song:
        logger.warning("[Timer] 智能定时器启动时无播放歌曲，取消")
        return
    _sleep_timer_start_song = current_song.get("title", "")
    if mode == "end_of_album":
        _sleep_timer_target_album = current_song.get("album", "")

    logger.info(f"[Timer] 智能定时器启动: mode={mode} song={_sleep_timer_start_song} album={_sleep_timer_target_album}")

    # 轮询监听播放状态变化
    last_song_title = _sleep_timer_start_song
    # 目标专辑内已播过的曲目（用于列表循环模式下检测"专辑播完从头开始"）
    seen_album_titles: set = {_sleep_timer_start_song}
    my_task = asyncio.current_task()
    while True:
        await asyncio.sleep(2.0)
        # 检查是否被取消或被新 task 替换（避免旧 task 醒来后误操作）
        if _sleep_timer_task is not my_task:
            return
        try:
            current = play_state.current_song()
            # 只在真正停止时才触发：
            # - current 为 None 表示歌单播完
            # - _play_start_time==0 且 is_playing=False 表示被 stop_playing 清零（暂停时 _play_start_time 保留）
            if not current or (not play_state.is_playing and play_state._play_start_time == 0):
                logger.info("[Timer] 智能定时器: 播放已停止")
                break
            current_title = current.get("title", "")
            # 单曲循环模式下标题永不变化（音箱自己重播同一首），无法靠标题切换判定
            # 本曲结束：用播放进度超过时长（+3s 容差兜底元数据误差）判定重播点
            if (mode == "end_of_song"
                    and play_state.duration > 0
                    and play_state.is_playing
                    and play_state._play_start_time > 0):
                from app.music.lyrics import estimate_play_position
                pos = estimate_play_position(
                    play_state._play_start_time, play_state.duration,
                    play_state.is_playing, play_state._pause_elapsed,
                )
                if pos >= play_state.duration + 3:
                    logger.info(f"[Timer] 智能定时器: 播放进度已超过歌曲时长（{int(pos)}s/{play_state.duration}s），视为本曲结束")
                    break
            # 歌曲变化检测
            if current_title != last_song_title:
                if mode == "end_of_song":
                    # 歌曲切换 = 当前歌曲已结束
                    logger.info(f"[Timer] 智能定时器: 歌曲已结束 ({last_song_title} -> {current_title})")
                    break
                elif mode == "end_of_album":
                    # 专辑变化 = 当前专辑已结束
                    current_album = current.get("album", "")
                    if current_album != _sleep_timer_target_album:
                        logger.info(f"[Timer] 智能定时器: 专辑已结束 ({_sleep_timer_target_album} -> {current_album})")
                        break
                    # 同专辑内出现播过的曲目 = 列表循环模式下专辑已播完一轮
                    if current_title in seen_album_titles:
                        logger.info(f"[Timer] 智能定时器: 专辑内曲目 {current_title!r} 重复出现（已循环一轮），视为专辑结束")
                        break
                    seen_album_titles.add(current_title)
                    # 同专辑下一首，继续监听
                    last_song_title = current_title
            else:
                last_song_title = current_title
        except asyncio.CancelledError:
            return
        except Exception as e:
            logger.warning(f"[Timer] 智能定时器监听异常: {e}")

    # 执行停止
    try:
        client = await _check_miot()
        if client and play_state.device_id:
            # B2: 智能定时同样淡出后停止
            await _sleep_fade_out_and_stop(play_state.device_id)
            async with _play_lock:
                play_state.stop_playing()
            logger.info(f"[Timer] 智能定时器触发停止: mode={mode}")
    except Exception as e:
        logger.error(f"[Timer] 智能定时器停止失败: {e}", exc_info=True)
    finally:
        # 只在当前 task 仍是活跃 task 时才清理，避免清清新启动 task 的状态
        if _sleep_timer_task is my_task:
            _sleep_timer_task = None
            _sleep_timer_mode = ""
            _sleep_timer_target_album = ""
            _sleep_timer_start_song = ""
            _sleep_timer_remaining = 0


# ===== 闹钟 =====

_alarm_tasks: dict[str, asyncio.Task] = {}
_background_tasks: set = set()  # 强引用，防止后台任务被 GC 回收

def _create_background_task(coro, name: str = ""):
    """创建后台任务并自动记录异常"""
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    def _on_done(t: asyncio.Task):
        _background_tasks.discard(t)
        if t.cancelled():
            return
        if t.exception():
            logger.error(f"[Background] 任务 {name} 异常: {t.exception()}", exc_info=t.exception())
    task.add_done_callback(_on_done)
    return task

async def _safe_cancel(task):
    """安全取消任务：cancel 后 await，避免 task 未被 await 产生的 warning"""
    if task and not task.done():
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:
            pass


class _NativeSuppressor:
    """持续压制小爱版异步启动的上下文管理器。

    问题：小爱收到"播放XX"后，stop_all_media 停掉 TTS，但网易云试听版会异步启动，
    单次 stop 停不掉这个异步启动。搜索期间（1-2秒）小爱版会播放。
    更严重的是，搜索完成后到 play_music_url 发送之间还有 3-5 秒空窗期
    （URL处理、等待stop_task、获取hardware），小爱版会在此期间异步启动。

    方案：压制循环覆盖"搜索 + URL处理 + 等待stop + 获取hardware"整个流程，
    每0.3秒 fire-and-forget 一次轻量 stop。

    R-3/N-4: 改为可显式 `await suppressor.stop()` 的对象——
    在真正下发 play 之前先停掉压制循环并等待所有在途 stop 落定，
    避免"最后一批 stop 在 REPLACE_ALL 之后到达"把自己刚起播的音频停掉。

    用法:
        async with _suppress_native(device_id) as suppressor:
            result = await search(...)
        # 或在块内显式结束压制后再 play：
        async with _suppress_native(device_id) as suppressor:
            await _play_online_song(..., suppress=suppressor)
    """

    def __init__(self, device_id: str):
        self.device_id = device_id
        self._client = None
        self._loop_task: Optional[asyncio.Task] = None
        self._stop_tasks: list = []
        self._stopped = False

    async def __aenter__(self) -> "_NativeSuppressor":
        try:
            self._client = await _check_miot()
        except Exception:
            self._client = None
        if not self._client:
            return self
        # 轻量 stop：只发1个 stop UBus 请求（不是 stop_all_media 的6个），
        # 避免每0.3秒×6个请求=每秒20个UBus请求导致请求积压
        self._stop_tasks.append(asyncio.create_task(self._light_stop()))
        self._loop_task = asyncio.create_task(self._suppress_loop())
        return self

    async def _light_stop(self):
        try:
            await asyncio.wait_for(
                self._client._ubus_request(
                    self.device_id, "player_play_operation", "mediaplayer",
                    {"action": "stop", "media": "1"}
                ),
                timeout=2.0,
            )
        except Exception:
            pass  # fire-and-forget，忽略超时和错误

    async def _suppress_loop(self):
        while True:
            self._stop_tasks.append(asyncio.create_task(self._light_stop()))
            await asyncio.sleep(0.3)

    async def stop(self, timeout: float = 5.0) -> None:
        """停止压制循环并等待在途 stop 落定（幂等）

        R-3: 不再在超时后 cancel 未完成的 stop——取消协程不等于服务端没收到，
        宁可多等一会儿也要保证 play 之前最后一批 stop 已经落定。
        """
        if self._stopped:
            return
        self._stopped = True
        await _safe_cancel(self._loop_task)
        self._loop_task = None
        if self._stop_tasks:
            await asyncio.wait(self._stop_tasks, timeout=timeout)
            pending = [t for t in self._stop_tasks if not t.done()]
            if pending:
                logger.warning(
                    "[Suppress] %d 个 stop 请求未在 %.1fs 内完成，可能晚于本次 play 到达",
                    len(pending), timeout,
                )
            self._stop_tasks = []

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        await self.stop()
        return False


def _suppress_native(device_id: str) -> _NativeSuppressor:
    """创建原生播放压制上下文（见 _NativeSuppressor）"""
    return _NativeSuppressor(device_id)


async def _alarm_fade_in(device_id: str, target: int, seconds: int) -> None:
    """B1: 闹钟渐入——每秒提升 1 档，避免突然最大音量"""

    async def _run():
        client = await _check_miot()
        if not client or seconds <= 0:
            return
        step = max(1, int(target / max(1, seconds)))
        vol = 0
        while vol < target:
            vol = min(target, vol + step)
            try:
                await client.set_volume(device_id, vol)
            except Exception:
                return
            await asyncio.sleep(1)

    _create_background_task(_run(), "alarm_fade_in")


async def _alarm_loop(alarm_id: str, hour: int, minute: int, days: list[int],
                      song_index: Optional[int] = None, playlist_id: str = "",
                      volume: Optional[int] = None, fade_in: int = 0,
                      date: str = ""):
    """闹钟循环，每天指定时间触发（B1: 支持歌单/音量/渐入/一次性日期）"""
    logger.info(f"[Alarm] 闹钟已启动: id={alarm_id} time={hour:02d}:{minute:02d} days={days} song_index={song_index}")
    try:
        while True:
            now = datetime.now()
            target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if target <= now:
                target += timedelta(days=1)
            wait_seconds = (target - now).total_seconds()
            if wait_seconds < 1:
                wait_seconds = 60  # 避免瞬时重复触发
            # 上限 1 小时，确保任务取消信号能及时响应（避免 24 小时 sleep 阻塞 cancel）
            wait_seconds = min(wait_seconds, 3600)
            await asyncio.sleep(wait_seconds)

            # 截断 sleep 后可能未到目标时间，需校验避免提前触发
            now_after_sleep = datetime.now()
            if now_after_sleep < target:
                # 还没到闹钟时间（被 1 小时上限截断），继续等待
                continue

            # 检查星期匹配（0=Mon ... 6=Sun）
            if days and target.weekday() not in days:
                continue

            # B1: 一次性日期闹钟（YYYY-MM-DD）——过期即退出，只在当天触发
            if date:
                today = datetime.now().strftime("%Y-%m-%d")
                if today > date:
                    logger.info(f"[Alarm] 一次性闹钟已过期，停止: id={alarm_id} date={date}")
                    return
                if today != date:
                    continue

            try:
                client = await _check_miot()
                # 用局部变量，避免闹钟触发覆盖用户当前选择的播放设备
                alarm_device_id = play_state.device_id
                if not client or not alarm_device_id:
                    # 尝试获取设备
                    alarm_device_id = await _get_target_device()
                    if not alarm_device_id:
                        logger.warning(f"[Alarm] 闹钟 id={alarm_id} 无可用播放设备，跳过")
                        continue

                # 先停掉音箱所有媒体通道，确保闹钟能完全接管播放
                await client.stop_all_media(alarm_device_id)
                ok = False

                # B1: 闹钟音量（fade_in>0 时先静音，播放成功后渐入）
                alarm_volume: Optional[int] = None
                if volume is not None:
                    try:
                        alarm_volume = max(0, min(100, int(volume)))
                        await client.set_volume(alarm_device_id, 0 if fade_in else alarm_volume)
                    except Exception:
                        alarm_volume = None

                # B1: 歌单闹钟优先于单曲索引
                alarm_songs: list = []
                if playlist_id:
                    pl = next(
                        (p for p in config.get("playlists", []) if p.get("id") == playlist_id), None
                    )
                    if pl:
                        alarm_songs = await asyncio.to_thread(_playlist_songs_from_config, pl)
                        if not alarm_songs:
                            logger.warning(f"[Alarm] 闹钟歌单 {playlist_id} 为空或歌曲已移除")
                    else:
                        logger.warning(f"[Alarm] 闹钟歌单 {playlist_id} 不存在，回退单曲/默认队列")

                if alarm_songs:
                    async with _suppress_native(alarm_device_id) as suppressor:
                        await suppressor.stop()
                        ok = await _play_song_list_on_device(alarm_device_id, alarm_songs, 0)
                    async with _play_lock:
                        play_state.is_playing = ok
                        if ok:
                            play_state.device_id = alarm_device_id
                    if ok and alarm_volume is not None and fade_in:
                        await _alarm_fade_in(alarm_device_id, alarm_volume, int(fade_in))
                    logger.info(f"[Alarm] 闹钟触发: id={alarm_id} 播放歌单 {playlist_id} ok={ok}")
                elif song_index is not None:
                    # 确保 playlist 有歌曲（防止启动后未播放过任何歌曲）
                    # Q-3/R-11: 锁内只做校验与状态赋值，_play_on_device 的设备 IO 移到锁外，
                    # 避免闹钟触发时 /api/player/state、语音回调等排队等锁最长 15s。
                    playlist_ready = False
                    async with _play_lock:
                        if not play_state.playlist:
                            play_state.playlist = scanner.get_songs(limit=500)
                        if not play_state.playlist:
                            logger.warning(f"[Alarm] 闹钟 id={alarm_id} 曲库为空，无法播放")
                        else:
                            # 校验 song_index 边界（曲库变化后可能失效）
                            if song_index < 0 or song_index >= len(play_state.playlist):
                                logger.warning(f"[Alarm] 闹钟 id={alarm_id} song_index={song_index} 越界(playlist={len(play_state.playlist)})，改用第一首")
                                song_index = 0
                            # 必须设置 current_index，否则 _play_on_device 内部 current_song() 用旧索引
                            play_state.current_index = song_index
                            _alarm_song = play_state.current_song() or {}
                            if miot_client:
                                miot_client.mark_own_play(
                                    alarm_device_id, _alarm_song.get("title"), _alarm_song.get("duration")
                                )
                            playlist_ready = True
                    if not playlist_ready:
                        continue
                    # 闹钟同样纳入原生压制，避免小爱原生版在 play 之前出声。
                    # R5-02: 压制必须在真正下发 play 之前显式结束——否则最后一批
                    # stop 会在 play 之后到达，把刚起播的闹钟停掉。
                    async with _suppress_native(alarm_device_id) as suppressor:
                        await suppressor.stop()
                        ok = await _play_on_device(alarm_device_id, song_index)
                    async with _play_lock:
                        play_state.is_playing = ok
                        if ok:
                            play_state.device_id = alarm_device_id  # 播放成功后才写回
                            logger.info(f"[Alarm] 闹钟触发: id={alarm_id} 播放歌曲 index={song_index}")
                        else:
                            logger.warning(f"[Alarm] 闹钟 id={alarm_id} 播放失败")
                    if ok and alarm_volume is not None and fade_in:
                        await _alarm_fade_in(alarm_device_id, alarm_volume, int(fade_in))
                else:
                    # 播放第一首可用歌曲
                    songs = scanner.get_songs(limit=1)
                    if songs:
                        async with _play_lock:
                            play_state.playlist = scanner.get_songs(limit=500)
                            play_state.current_index = 0
                            _alarm_song = play_state.current_song() or {}
                            if miot_client:
                                miot_client.mark_own_play(
                                    alarm_device_id, _alarm_song.get("title"), _alarm_song.get("duration")
                                )
                        async with _suppress_native(alarm_device_id) as suppressor:
                            await suppressor.stop()
                            ok = await _play_on_device(alarm_device_id, 0)
                        async with _play_lock:
                            play_state.is_playing = ok
                            if ok:
                                play_state.device_id = alarm_device_id  # 播放成功后才写回
                        if ok and alarm_volume is not None and fade_in:
                            await _alarm_fade_in(alarm_device_id, alarm_volume, int(fade_in))
                        logger.info(f"[Alarm] 闹钟触发: id={alarm_id} 播放默认歌单")
                    else:
                        logger.warning(f"[Alarm] 闹钟 id={alarm_id} 曲库为空，无法播放")

                # B1: 一次性闹钟触发后自动关闭
                if date:
                    alarms = config.get("alarms", [])
                    for a in alarms:
                        if a.get("id") == alarm_id:
                            a["enabled"] = False
                    config.set("alarms", alarms)
                    logger.info(f"[Alarm] 一次性闹钟已触发并关闭: id={alarm_id} date={date}")
                    return
                # B1: 播放失败时把 fade_in 预置的 0 音量恢复，避免"静音失败"
                if not ok and alarm_volume is not None and fade_in:
                    try:
                        await client.set_volume(alarm_device_id, alarm_volume)
                    except Exception:
                        pass
                # R6-C2: 闹钟触发事件（HA/通知/前端 toast 的公共地基）
                try:
                    from app.events import emit
                    emit(
                        "alarm_trigger", alarm_id=alarm_id, hour=hour, minute=minute,
                        playlist_id=playlist_id or "", song_index=song_index,
                        device_id=alarm_device_id, ok=bool(ok),
                    )
                except Exception:
                    pass
            except Exception as e:
                logger.error(f"[Alarm] 闹钟触发失败: {e}", exc_info=True)
    except asyncio.CancelledError:
        logger.info(f"[Alarm] 闹钟 {alarm_id} 已取消")
        raise
    except Exception as e:
        logger.error(f"[Alarm] 闹钟 {alarm_id} 致命错误: {e}", exc_info=True)
    finally:
        _alarm_tasks.pop(alarm_id, None)




def _restore_alarms():
    """从配置恢复闹钟任务"""
    alarms = config.get("alarms", [])
    for alarm in alarms:
        if not alarm.get("enabled", True):
            continue
        aid = alarm.get("id")
        if not aid:
            logger.warning(f"[Alarm] 跳过无 id 的闹钟配置: {alarm}")
            continue
        hour = alarm.get("hour", 8)
        minute = alarm.get("minute", 0)
        days = alarm.get("days", [])
        song_index = alarm.get("song_index")
        if aid in _alarm_tasks:
            _alarm_tasks[aid].cancel()
        task = asyncio.create_task(_alarm_loop(
            aid, hour, minute, days, song_index,
            playlist_id=str(alarm.get("playlist_id", "") or ""),
            volume=alarm.get("volume"),
            fade_in=int(alarm.get("fade_in", 0) or 0),
            date=str(alarm.get("date", "") or ""),
        ))
        _alarm_tasks[aid] = task
        logger.info(f"[Alarm] 恢复闹钟: id={aid} {hour:02d}:{minute:02d}")


# ===== 语音指令管理 =====

def _init_voice_engine() -> None:
    """从配置恢复语音指令"""
    saved = config.get("voice_commands", [])
    if saved and isinstance(saved, list):
        commands = []
        for item in saved:
            try:
                cmd_type = item.get("type", "play_song")
                keywords = item.get("keywords", [])
                # H-2: 跳过坏配置（null/字符串 keywords 会让语音链路整体失效）
                if not isinstance(keywords, list) or not keywords \
                        or not all(isinstance(k, str) and k.strip() for k in keywords):
                    raise ValueError("keywords 非法")
                cmd = VoiceCommand(
                    type=cmd_type,
                    keywords=keywords,
                    param=item.get("param"),
                    enabled=item.get("enabled", True),
                    id=item.get("id"),
                )
                # 兼容旧配置：set_play_mode/set_volume 缺 param 时补默认值
                if not cmd.param:
                    _default_params = {
                        "set_play_mode": "random",
                        "set_volume": "absolute",
                    }
                    if cmd_type in _default_params:
                        cmd.param = _default_params[cmd_type]
                commands.append(cmd)
            except Exception as e:
                logger.warning(f"[VoiceCmd] 跳过格式错误的指令配置: {item}, err={e}")
                continue
        if commands:
            # N-7: 为每条指令补稳定 id（旧配置没有 id），前端按 id 编辑/删除
            for cmd in commands:
                if not cmd.id:
                    cmd.id = uuid.uuid4().hex[:12]
            # N-8: 按 (type, param, keywords) 去重，清理历史重复项（保留第一条）
            seen: set[tuple] = set()
            deduped = []
            for cmd in commands:
                key = (cmd.type, cmd.param or "", tuple(cmd.keywords))
                if key in seen:
                    logger.info(f"[VoiceCmd] 清理重复指令: type={cmd.type} param={cmd.param} keywords={cmd.keywords}")
                    continue
                seen.add(key)
                deduped.append(cmd)
            commands = deduped
            # 确保 play_song 包含 "播放" 关键词
            for cmd in commands:
                if cmd.type == "play_song" and "播放" not in cmd.keywords:
                    cmd.keywords.append("播放")
                    logger.info("[VoiceCmd] 已补全 play_song 关键词: 添加\"播放\"")
            # 版本升级：自动补充旧配置中缺失的新增指令（按 type+param 去重，不覆盖用户同类型的变体）
            existing_keys = {(cmd.type, cmd.param or "") for cmd in commands}
            added = []
            for default_cmd in _default_commands():
                if (default_cmd.type, default_cmd.param or "") not in existing_keys:
                    default_cmd.id = uuid.uuid4().hex[:12]
                    commands.append(default_cmd)
                    added.append(default_cmd.type)
                    logger.info(f"[VoiceCmd] 自动补充新增指令: type={default_cmd.type} param={default_cmd.param}")
            voice_engine.set_commands(commands)
            # 补充了新指令则立即持久化，避免每次启动重复补充
            if added:
                config.set("voice_commands", _serialize_commands())
        else:
            voice_engine.set_commands(_default_commands())
    else:
        voice_engine.set_commands(_default_commands())

    voice_engine.enabled = config.get("voice_engine_enabled", True)
    logger.info(f"[VoiceEngine] 初始化完成: {len(voice_engine.commands)} 条指令, enabled={voice_engine.enabled}")


def _serialize_commands() -> list[dict]:
    """把当前指令序列化到配置（N-7：缺 id 的指令补一个稳定 id 并写回内存对象）"""
    for _cmd in voice_engine.commands:
        if not getattr(_cmd, "id", None):
            _cmd.id = uuid.uuid4().hex[:12]
    return [
        {
            "type": cmd.type,
            "keywords": cmd.keywords,
            "param": cmd.param,
            "enabled": cmd.enabled,
            "id": cmd.id or "",
        }
        for cmd in voice_engine.commands
    ]


def _is_voice_cmd_enabled(cmd_type: str) -> bool:
    """检查某类语音指令是否启用（正则指令的 enabled 检查）。

    正则指令（F5睡眠定时/F14 seek/歌手播放等）在 main.py 中用正则直接匹配，
    不经过 VoiceEngine 关键词匹配。用户可在前端管理界面禁用对应 type，
    此函数查询 voice_engine.commands 中该 type 的 enabled 状态。
    """
    for cmd in voice_engine.commands:
        if cmd.type == cmd_type:
            return cmd.enabled
    return True  # 未找到配置，默认启用


# 中文数字映射（用于音量语音指令解析）
_CN_DIGITS = {'零': 0, '一': 1, '二': 2, '两': 2, '三': 3, '四': 4, '五': 5,
              '六': 6, '七': 7, '八': 8, '九': 9}

def _parse_cn_number(text: str) -> Optional[int]:
    """解析中文数字，支持 '三十' '二十三' '五十' '一百' '一百零五' '两百' 等"""
    text = text.strip()
    if not text:
        return None
    # 百分之前缀
    text = text.replace('百分之', '').replace('%', '').strip()
    # 先尝试阿拉伯数字
    nums = re.findall(r'\d+', text)
    if nums:
        return int(nums[0])
    if text == '半':
        return 50
    # 标准中文数字解析：数字 + 十/百单位逐段累加
    # 例：一百零五 → 1*100 + 5 = 105；两百 → 2*100 = 200；二十三 → 2*10 + 3 = 23
    result = 0      # 已累计值
    current = 0     # 当前段数字（单位前的乘数）
    has_cn = False
    for ch in text:
        if ch in _CN_DIGITS:
            has_cn = True
            current = _CN_DIGITS[ch]
        elif ch == '十':
            has_cn = True
            result += (current or 1) * 10
            current = 0
        elif ch == '百':
            has_cn = True
            result += (current or 1) * 100
            current = 0
    result += current
    return result if has_cn else None


# R5-16: 静音/关掉类说法映射到 0 音量（此前无法解析，试说显示"命中"但实际不执行）
_MUTE_WORDS = ("静音", "关掉", "关闭", "关了", "别出声", "没声音")


def _volume_from_command(arg: str, keyword: str = "") -> Optional[int]:
    """R6-10: 从指令参数/命中关键词解析目标音量

    单独说"静音"时 argument 为空，需要回退到关键词本身才能映射到 0。
    """
    return _parse_volume_argument(arg if (arg or "").strip() else keyword)


def _parse_volume_argument(arg: str) -> Optional[int]:
    """把音量指令参数解析成整数（可能超出 0-100，由调用方 clamp/提示）

    供语音执行链与 /api/voice/test 的"可执行性"判断共用，避免 dry-run
    说"命中"、真机却不动作。
    """
    text = (arg or "").strip()
    if not text:
        return None
    if any(w in text for w in _MUTE_WORDS):
        return 0
    if any(w in text for w in ("最大", "最响")):
        return 100
    val = _parse_cn_number(text)
    if val is None:
        nums = re.findall(r"\d+", text)
        val = int(nums[0]) if nums else None
    return val


async def _play_online_song(
    device_id: str,
    keyword: str,
    stop_task: Optional["asyncio.Task"] = None,
    mark_query_handled: bool = False,
    original_query: str = "",
    suppress: Optional["_NativeSuppressor"] = None,
) -> tuple[bool, Optional[dict], Optional[dict]]:
    """在线搜索并播放歌曲（建议在 _suppress_native 上下文内调用）

    统一 play_song / set_play_mode 两个分支的在线播放逻辑：
    并行获取 hardware + 搜索 → 校验 URL → 代理 URL → 等待 stop → mark_own_play → play_music_url

    R-3/N-4: 下发 play 前先 `await suppress.stop()`，保证压制循环的最后一批 stop
    已经落定，避免 stop 晚于 REPLACE_ALL 到达把自己刚起播的音频停掉；
    并接入 0.6s 状态校验（与本地路径 _play_with_verify 对齐）。

    Args:
        device_id: 目标设备 ID
        keyword: 搜索关键词
        stop_task: 可选的 stop_all_media 后台任务，在 play 前等待其完成
        mark_query_handled: 是否在 play 前调用 monitor.mark_query_handled
        original_query: 原始用户语音文本，用于 mark_query_handled 精确匹配；
                        留空时退回到 keyword（仅用于无原始 query 的场景）
        suppress: 调用方持有的压制上下文；play 前会显式结束压制

    Returns:
        (ok, song_dict, song_data):
            ok=播放是否成功,
            song_dict=用于 play_state 的歌曲字典（None 表示无可用结果）,
            song_data=原始搜索结果数据（None 表示搜索失败）
    """
    if not miot_client:
        logger.warning("[VoiceCmd] 未登录小米账号，无法在线播放")
        return False, None, None

    # 并行获取 hardware，与搜索同时进行（避免串行等待 2 秒）
    hardware_task = asyncio.create_task(_get_device_hardware(device_id))
    # F1: 启用聚合搜索时并发查询酷我+网易云，否则用单源酷我
    if config.get("aggregate_search_enabled", True):
        from app.search.aggregate import aggregate_search_by_keyword
        kw_result = await aggregate_search_by_keyword(keyword)
    else:
        kw_result = await search_by_keyword(keyword)
    if kw_result.get("code") != 0 or not kw_result.get("data"):
        logger.info(f"[VoiceCmd] 在线搜索无结果: {keyword}")
        hardware_task.cancel()
        return False, None, None

    # 兼容两种返回结构：play_song 返回单个 dict，set_play_mode 返回 list
    raw_data = kw_result["data"]
    if isinstance(raw_data, list):
        if not raw_data:
            hardware_task.cancel()
            return False, None, None
        song_data = raw_data[0]
    else:
        song_data = raw_data

    play_url_raw = song_data.get("url", "")
    if not play_url_raw or not play_url_raw.startswith("http"):
        logger.info(f"[VoiceCmd] 在线歌曲无可用 URL: {keyword}")
        hardware_task.cancel()
        return False, None, None

    # 构造 song_dict（用于 play_state）
    song_dict = {
        "title": song_data.get("title", keyword),
        "artist": song_data.get("artist", ""),
        "filepath": play_url_raw,
        "album": song_data.get("album", ""),
        "cover_url": song_data.get("cover_url", ""),
        "duration": song_data.get("duration", 0),
    }

    # 代理 URL（_online_urls TTL+LRU 缓存，上限 5000，TTL 6 小时）
    server_host = config.get("server_host", "http://localhost:58092")
    url_hash = hashlib.md5(play_url_raw.encode()).hexdigest()[:16]
    _online_urls[url_hash] = (play_url_raw, time.time())
    _online_urls.move_to_end(url_hash)
    if len(_online_urls) > 5000:
        _online_urls.popitem(last=False)
    proxied_url = f"{server_host}/api/music/proxy/{url_hash}"
    logger.info(f"[VoiceCmd] 在线歌曲代理: {play_url_raw[:60]}... -> /api/music/proxy/{url_hash}")

    # 确保 stop_all_media 在 play 之前完成
    if stop_task:
        try:
            await asyncio.wait_for(stop_task, timeout=3.5)
        except Exception as e:
            logger.warning(f"[VoiceCmd] stop_all_media 等待失败: {e}")

    hardware = await hardware_task
    # 提前 mark_own_play：告诉 MediaWatcher "我正在处理"，避免在 play_music_url
    # 执行期间（UBus 请求需 1-2 秒）MediaWatcher 检测到原生播放并触发重复拦截。
    # B 档：同时写入曲目指纹，内容不一致时轨道2 仍按原生处理
    _online_title = None
    _online_duration = None
    if isinstance(song_dict, dict):
        _online_title = song_dict.get("title")
    if isinstance(song_data, dict):
        _online_title = _online_title or song_data.get("title")
        _online_duration = song_data.get("duration")
    miot_client.mark_own_play(device_id, _online_title, _online_duration)
    # 提前 mark_query_handled：避免 play 执行期间 MediaWatcher 反查到未处理 query 重复触发
    # 必须传原始用户语音文本（如"放一首周杰伦的晴天"），而非搜索词（如"晴天"），
    # 因为 monitor 用精确字符串匹配 message_buffer 中的原始 query
    if mark_query_handled and monitor:
        monitor.mark_query_handled(device_id, original_query or keyword)

    # R-3/N-4: 压制循环必须先停掉并等待在途 stop 落定，再发 play。
    # 否则 play_music_url 的 UBus 往返（1~2s）期间循环仍在发 stop，
    # 最后一批 stop 可能在 REPLACE_ALL 之后到达，把自己刚起播的音频停掉。
    if suppress is not None:
        await suppress.stop()

    if needs_music_api(hardware):
        play_call = lambda: miot_client.play_music_url(device_id, proxied_url)  # noqa: E731
    else:
        play_call = lambda: miot_client.play_url(device_id, proxied_url)  # noqa: E731

    ok = await play_call()
    if ok:
        # C⑤/R-3: 在线路径同样做 0.6s 状态校验，被外部抢占时补发一次
        await asyncio.sleep(0.6)
        try:
            raw = await asyncio.wait_for(miot_client.get_player_status(device_id), timeout=3.0)
            status = _parse_player_info(raw).get("status")
        except Exception as e:
            logger.debug(f"[VoiceCmd] 在线起播校验查询失败（忽略）: {e}")
            status = 1
        if status != 1:
            logger.warning(
                "[VoiceCmd] 在线起播后 0.6s 状态校验为 %s，补发一次播放: device=%s",
                status, device_id[:12],
            )
            ok = await play_call()
    return ok, song_dict, song_data


async def _voice_speak(device_id: str, text: str) -> None:
    """P0-4: 语音反馈（默认关闭）。仅用于查询类/失败类结果，播报不打断音乐由压制流程处理"""
    if not text or not config.get("voice_feedback_enabled", False):
        return
    client = miot_client
    if not client or not device_id:
        return
    try:
        await client.text_to_speech(device_id, text[:40])
    except Exception as e:
        logger.debug(f"[VoiceCmd] TTS 反馈失败: {e}")
        # R6-C2: TTS 失败事件（播报链路异常不再只留在 debug 日志里）
        try:
            from app.events import emit
            emit("tts_failed", device_id=device_id, reason=str(e)[:120])
        except Exception:
            pass


def _match_playlist_by_name(name: str) -> Optional[dict]:
    """P0-3: 按名称匹配 Web 歌单（精确 → 包含 → difflib 近似）"""
    name = (name or "").strip()
    playlists = config.get("playlists", []) or []
    if not name or not playlists:
        return None

    def _norm(s: str) -> str:
        return re.sub(r"[\s\"'“”‘’]+", "", s or "").lower()

    target = _norm(name)
    if not target:
        return None
    for pl in playlists:
        if _norm(pl.get("name", "")) == target:
            return pl
    for pl in playlists:
        pn = _norm(pl.get("name", ""))
        if pn and (pn in target or target in pn):
            return pl
    import difflib
    by_norm = {_norm(pl.get("name", "")): pl for pl in playlists}
    close = difflib.get_close_matches(target, list(by_norm.keys()), n=1, cutoff=0.5)
    if close:
        return by_norm[close[0]]
    return None


def _playlist_songs_from_config(pl: dict) -> list[dict]:
    """把歌单里的 filepath 列表还原为歌曲字典（丢弃已不存在的文件）"""
    songs = []
    for fp in (pl.get("songs") or []):
        song = scanner.get_song_by_filepath(fp)
        if song:
            songs.append(song)
    return songs


async def _play_song_list_on_device(device_id: str, songs: list[dict], start_index: int = 0) -> bool:
    """把给定歌曲列表设为当前播放队列并在设备上起播

    V-12: 状态更新在锁内，设备 IO（1~2s 的 UBus 往返）放到锁外，
    避免阻塞 /api/player/state 等读接口。
    """
    if not songs:
        return False
    start_index = max(0, min(start_index, len(songs) - 1))
    async with _play_lock:
        play_state.playlist = list(songs)
        play_state.current_index = start_index
        play_state.device_id = device_id
        song = play_state.current_song() or {}
        if miot_client:
            miot_client.mark_own_play(device_id, song.get("title"), song.get("duration"))
        _schedule_play_state_save()
    ok = await _play_on_device(device_id, start_index)
    async with _play_lock:
        if ok:
            play_state.is_playing = True
            play_state._play_start_time = time.monotonic()
    return ok


# ===== R6-A6: 语音执行链 handler 注册表 =====
# 执行链拆成两组注册表：
#   * 正则前置指令（定时/闹钟/查询/seek/按歌手）：_VOICE_REGEX_HANDLERS
#   * VoiceEngine 匹配指令（play/transport/mode/volume/alarm/download）：_VOICE_EXEC_HANDLERS
# 新增一条语音指令只需实现 handler 并注册一行，不必再往单函数 if/elif 里加分支。
# 沙箱无真机，执行行为由 tests/test_voice_exec.py 的假设备用例做逻辑级回归。

# 按歌手播放时排除代词/形容词，避免"播放我的歌"等误匹配
_ARTIST_BLACKLIST = frozenset({
    "我", "你", "他", "她", "它", "这", "那", "一些", "点", "首", "首儿",
    "这首", "那首", "这些", "那些", "哪些", "大家", "全部", "所有", "各种",
})


async def _find_song_index_by_hint(song_hint: str) -> Optional[int]:
    """按歌名提示在本地曲库中定位索引（闹钟创建用，失败返回 None）"""
    results = await asyncio.to_thread(scanner.search, song_hint)
    if not results:
        return None
    all_songs = scanner.get_songs(limit=500)
    for i, s in enumerate(all_songs):
        if s.get("filepath") == results[0].get("filepath"):
            return i
    return None


def _register_alarm(hour: int, minute: int, song_hint: str, song_index: Optional[int]) -> str:
    """创建闹钟任务并落盘配置，返回 alarm_id（语音正则与引擎两条路径共用）"""
    alarm_id = str(uuid.uuid4())[:8]
    days: list = []  # 默认每天
    task = asyncio.create_task(_alarm_loop(alarm_id, hour, minute, days, song_index))
    _alarm_tasks[alarm_id] = task
    alarms = config.get("alarms", [])
    alarms.append({
        "id": alarm_id, "hour": hour, "minute": minute,
        "days": days, "song_index": song_index, "enabled": True,
        "song_hint": song_hint or "",
    })
    config.set("alarms", alarms)
    return alarm_id


# ── 正则前置指令：probe 返回 None 表示未命中/已停用，非 None 时交给 handler ──

def _probe_sleep_timer(query: str):
    if not _is_voice_cmd_enabled("sleep_timer"):
        return None
    return _parse_timer_minutes(query)


def _probe_sleep_timer_end_song(query: str):
    if not _is_voice_cmd_enabled("sleep_timer_end_song"):
        return None
    if re.search(r'播完.{0,4}(这首|这首歌|当前.{0,2}歌).{0,4}(停|停止|关闭|结束)', query):
        return "end_of_song"
    return None


def _probe_sleep_timer_end_album(query: str):
    if not _is_voice_cmd_enabled("sleep_timer_end_album"):
        return None
    if re.search(r'播完.{0,4}(这张专辑|这个专辑|当前.{0,2}专辑|整张专辑).{0,4}(停|停止|关闭|结束)', query):
        return "end_of_album"
    return None


def _probe_cancel_timer(query: str):
    if not _is_voice_cmd_enabled("cancel_timer"):
        return None
    return True if re.search(r'取消(?:睡眠)?定时|关掉定时|停掉定时', query) else None


def _probe_create_alarm(query: str):
    if not _is_voice_cmd_enabled("create_alarm"):
        return None
    return _parse_alarm_from_query(query)


def _probe_query_current_song(query: str):
    if not _is_voice_cmd_enabled("query_current_song"):
        return None
    matched = re.search(
        r'(什么|啥|哪).{0,4}(歌|曲子|音乐)|现在.{0,4}放.{0,4}啥|当前.{0,4}歌曲', query
    )
    return True if matched else None


def _probe_seek_forward(query: str):
    if not _is_voice_cmd_enabled("seek_forward"):
        return None
    matched = re.search(r'(快进|前进|向前)(\d+)(秒|s)', query)
    if not matched:
        return None
    return ("forward", int(matched.group(2)))


def _probe_seek_backward(query: str):
    if not _is_voice_cmd_enabled("seek_backward"):
        return None
    matched = re.search(r'(后退|倒退|回退|向后)(\d+)(秒|s)', query)
    if not matched:
        return None
    return ("backward", int(matched.group(2)))


def _probe_seek_start(query: str):
    if not _is_voice_cmd_enabled("seek_start"):
        return None
    return ("start", 0) if re.search(r'回到开头|从头.{0,2}(开始|播放)|重新开始', query) else None


def _probe_play_artist(query: str):
    if not _is_voice_cmd_enabled("play_artist"):
        return None
    matched = re.search(r'播放(.+?)的(?:歌|歌曲|音乐|曲子)', query)
    if not matched:
        return None
    artist_name = matched.group(1).strip()
    if len(artist_name) >= 2 and artist_name not in _ARTIST_BLACKLIST:
        return artist_name
    return None


# ===== R6-B7: 按专辑 / 按年代风格播放（走 A6 注册表，不再复制 if/elif） =====

# 年代/风格关键词（命中后按 title/album/artist 文本匹配；曲库无 genre/year tag 时只能文本推断）
_STYLE_KEYWORDS = (
    "摇滚", "民谣", "流行", "爵士", "古典", "电子", "说唱", "嘻哈", "轻音乐", "纯音乐",
    "儿歌", "钢琴曲", "钢琴", "粤语", "国语", "英文", "日语", "韩语", "古风", "金属",
    "朋克", "乡村", "蓝调", "R&B", "DJ", "舞曲", "怀旧", "经典老歌",
)

_DECADE_CN = {
    "五十": 1950, "六十": 1960, "七十": 1970, "八十": 1980,
    "九十": 1990, "零零": 2000, "一零": 2010, "二零": 2020,
}

_QUERY_PREFIX_RE = re.compile(
    r'^(?:请|帮我|麻烦)?\s*(?:播放|放一首|放首|来一首|来首|来点|听点|放点|整点|放)\s*'
)


def _album_tracks(album_name: str, artist_name: str = "") -> list[dict]:
    """按专辑名（可选歌手）在本地曲库取曲目；专辑名支持包含匹配"""
    album_kw = (album_name or "").strip().lower()
    artist_kw = (artist_name or "").strip().lower()
    if not album_kw:
        return []
    songs = scanner.get_songs(limit=20000)
    out = []
    for s in songs:
        album = (s.get("album") or "").lower()
        if album_kw not in album:
            continue
        if artist_kw and artist_kw not in (s.get("artist") or "").lower():
            continue
        out.append(s)
    return out


def _decade_range(word: str) -> Optional[tuple[int, int]]:
    """把 "80年代"/"1980年代"/"八十年代" 解析成 (start_year, end_year)"""
    word = word.strip()
    m = re.search(r'(\d{4})\s*年代', word)
    if m:
        start = int(m.group(1))
        return start, start + 9
    m = re.search(r'(\d{2})\s*年代', word)
    if m:
        two = int(m.group(1))
        start = 1900 + two if two >= 30 else 2000 + two
        return start, start + 9
    for cn, start in _DECADE_CN.items():
        if f"{cn}年代" in word:
            return start, start + 9
    return None


def _style_tracks(keyword: str) -> list[dict]:
    """按年代/风格取本地曲目（文本推断：专辑/标题/歌手包含关键词或年份）"""
    songs = scanner.get_songs(limit=20000)
    decade = _decade_range(keyword)
    if decade:
        start, end = decade
        out = []
        for s in songs:
            text = f"{s.get('album') or ''} {s.get('title') or ''}"
            years = [int(y) for y in re.findall(r'(19\d{2}|20\d{2})', text)]
            if any(start <= y <= end for y in years):
                out.append(s)
        return out
    kw = (keyword or "").strip().lower()
    if not kw:
        return []
    return [
        s for s in songs
        if kw in (s.get("album") or "").lower()
        or kw in (s.get("title") or "").lower()
        or kw in (s.get("artist") or "").lower()
    ]


def _probe_play_album(query: str):
    """识别"播放专辑 X" / "播放周杰伦的范特西"（后者要求专辑名在曲库真实存在）"""
    if not _is_voice_cmd_enabled("play_album"):
        return None
    # 1) 显式带"专辑/唱片"：播放专辑 范特西 / 播放周杰伦的专辑 范特西
    m = re.search(r'(?:播放|放)(?:一下|一张|整张)?\s*(?:专辑|唱片)\s*(.+)$', query)
    if m:
        name = m.group(1).strip()
        if name and _album_tracks(name):
            return {"album": name, "artist": ""}
        return None
    m = re.search(r'(?:播放|放)(.+?)的(?:专辑|唱片)\s*(.*)$', query)
    if m:
        artist = m.group(1).strip()
        name = m.group(2).strip()
        if name and _album_tracks(name, artist):
            return {"album": name, "artist": artist}
        return None
    # 2) "播放A的B"：仅当 B 命中曲库专辑名时才认为是专辑，否则交给 play_song
    m = re.search(r'^(?:请|帮我|麻烦)?\s*(?:播放|放)\s*(.+?)的(.+)$', query)
    if m:
        artist = m.group(1).strip()
        name = m.group(2).strip()
        if name and artist and _album_tracks(name, artist):
            return {"album": name, "artist": artist}
    return None


def _probe_play_style(query: str):
    """识别"播放80年代的歌" / "来点摇滚"（命中不到曲目时返回 None 继续走后续指令）"""
    if not _is_voice_cmd_enabled("play_style"):
        return None
    tail = _QUERY_PREFIX_RE.sub("", query).strip()
    if not tail:
        return None
    # 去掉尾部的"的歌/歌曲/的音乐/的"
    core_tail = re.sub(r'的?(?:歌曲|歌|音乐|曲子)$', '', tail).strip()
    if not core_tail:
        return None
    if re.search(r'\d{2,4}\s*年代', core_tail) or any(
        f"{cn}年代" in core_tail for cn in _DECADE_CN
    ):
        if _style_tracks(core_tail):
            return {"keyword": core_tail, "kind": "decade"}
        return None
    for kw in _STYLE_KEYWORDS:
        if kw.lower() in core_tail.lower():
            if _style_tracks(kw):
                return {"keyword": kw, "kind": "style"}
            return None
    return None


async def _exec_sleep_timer(device_id: str, query: str, minutes: int) -> None:
    """X 分钟后停止播放"""
    global _sleep_timer_task, _sleep_timer_mode
    if _sleep_timer_task:
        await _safe_cancel(_sleep_timer_task)
    _sleep_timer_mode = "duration"
    _sleep_timer_task = asyncio.create_task(_sleep_timer(minutes))
    logger.info(f"[VoiceCmd] 睡眠定时: {minutes} 分钟")


async def _exec_sleep_timer_end(device_id: str, query: str, mode: str) -> None:
    """播完这首 / 播完当前专辑就停"""
    global _sleep_timer_task, _sleep_timer_mode, _sleep_timer_remaining
    if _sleep_timer_task:
        await _safe_cancel(_sleep_timer_task)
    _sleep_timer_mode = mode
    _sleep_timer_remaining = 0
    _sleep_timer_task = asyncio.create_task(_sleep_timer_smart(mode))
    if mode == "end_of_song":
        logger.info("[VoiceCmd] 智能定时: 播完当前歌曲后停止")
    else:
        logger.info("[VoiceCmd] 智能定时: 播完当前专辑后停止")


async def _exec_cancel_timer(device_id: str, query: str, _payload) -> None:
    global _sleep_timer_task, _sleep_timer_mode, _sleep_timer_remaining
    if _sleep_timer_task:
        await _safe_cancel(_sleep_timer_task)
        _sleep_timer_task = None
    _sleep_timer_mode = ""
    _sleep_timer_remaining = 0
    logger.info("[VoiceCmd] 取消睡眠定时")


async def _exec_alarm_from_query(device_id: str, query: str, alarm_match: tuple) -> None:
    """正则路径创建闹钟（"每天早上X点播放" / "X点播放XXX"）"""
    hour_val, minute_val, song_hint = alarm_match
    song_index = await _find_song_index_by_hint(song_hint) if song_hint else None
    _register_alarm(hour_val, minute_val, song_hint or "", song_index)
    logger.info(
        f"[VoiceCmd] 创建闹钟: {hour_val:02d}:{minute_val:02d}"
        f"{' 歌曲:' + song_hint if song_hint else ''}"
    )


async def _exec_query_current_song(device_id: str, query: str, _payload) -> None:
    """播报当前歌曲信息（TTS 受 voice_feedback_enabled 控制）"""
    song = play_state.current_song()
    if song:
        title = song.get("title", "未知")
        artist = song.get("artist", "未知歌手")
        album = song.get("album", "")
        info = f"当前播放: {artist} - {title}"
        if album:
            info += f" (专辑: {album})"
        logger.info(f"[VoiceCmd] 歌曲信息查询: {info}")
        # P0-4: 开启语音反馈时播报歌手+歌名
        await _voice_speak(device_id, f"{artist} 的 {title}" if artist else title)
        # 通过日志反馈（TTS 已移除，用户在 Web UI 可见）
        if monitor:
            monitor.mark_query_handled(device_id, query)
        return
    logger.info("[VoiceCmd] 歌曲信息查询: 当前无播放")
    await _voice_speak(device_id, "当前没有播放中的歌曲")
    if monitor:
        monitor.mark_query_handled(device_id, query)


async def _exec_seek(device_id: str, query: str, payload: tuple) -> None:
    """快进 / 后退 / 回到开头（统一 3s 请求级超时，避免卡住回调队列）"""
    direction, seconds = payload
    if miot_client and play_state.device_id:
        try:
            if direction == "start":
                await asyncio.wait_for(
                    miot_client.seek(play_state.device_id, 0), timeout=3.0
                )
                logger.info("[VoiceCmd] 回到开头")
            else:
                # 获取当前进度（用 _parse_player_info 解析 UBus 响应中的 info JSON）
                # R-12: 加请求级超时，避免接口抖动时单条 seek 占住回调队列 15s
                progress_resp = await asyncio.wait_for(
                    miot_client.get_player_status(play_state.device_id), timeout=3.0
                )
                if progress_resp:
                    info = _parse_player_info(progress_resp)
                    if direction == "forward":
                        pos = info["position"] + seconds
                        # 上界 clamp：快进不能越过歌曲时长（duration 未知时不做上界限制）
                        duration = info.get("duration", 0)
                        if duration and duration > 0:
                            pos = min(pos, duration)
                        pos = max(0, pos)
                        label = "快进"
                    else:
                        pos = max(0, info["position"] - seconds)
                        label = "后退"
                    # Q-13: seek 动作本身也加 3s 超时
                    await asyncio.wait_for(
                        miot_client.seek(play_state.device_id, int(pos)), timeout=3.0
                    )
                    logger.info(f"[VoiceCmd] {label} {seconds}s -> pos={int(pos)}s")
        except Exception as e:
            label = "回到开头" if direction == "start" else ("快进" if direction == "forward" else "后退")
            logger.warning(f"[VoiceCmd] {label}失败: {e}")
    if monitor:
        monitor.mark_query_handled(device_id, query)


async def _exec_play_artist(device_id: str, query: str, artist_name: str) -> None:
    """播放 XX 的歌：本地曲库按歌手搜索并起播"""
    local_results = await asyncio.to_thread(scanner.search, artist_name)
    artist_results = [
        s for s in local_results
        if artist_name.lower() in s.get("artist", "").lower()
    ]
    if artist_results:
        playlist = [{
            "title": s.get("title", ""),
            "artist": s.get("artist", ""),
            "album": s.get("album", ""),
            "filepath": s.get("filepath", ""),
            "duration": s.get("duration", 0),
        } for s in artist_results]
        async with _play_lock:
            play_state.playlist = playlist
            play_state.current_index = 0
            play_state.device_id = device_id
        if miot_client:
            # R5-02: 压制循环必须在 play 之前结束
            async with _suppress_native(device_id) as suppressor:
                await suppressor.stop()
                ok = await _play_on_device(device_id, 0)
                if ok:
                    async with _play_lock:
                        play_state.is_playing = True
                        play_state._play_start_time = time.monotonic()
                    logger.info(f"[VoiceCmd] 按歌手播放: {artist_name} ({len(playlist)} 首)")
    else:
        logger.info(f"[VoiceCmd] 本地无歌手 {artist_name} 的歌曲")
    if monitor:
        monitor.mark_query_handled(device_id, query)


async def _play_voice_song_list(device_id: str, songs: list[dict], label: str) -> None:
    """R6-B7: 按专辑/年代风格起播（压制窗口与按歌手播放保持一致）"""
    if not songs:
        logger.info(f"[VoiceCmd] 本地无匹配曲目: {label}")
        return
    playlist = [{
        "title": s.get("title", ""),
        "artist": s.get("artist", ""),
        "album": s.get("album", ""),
        "filepath": s.get("filepath", ""),
        "duration": s.get("duration", 0),
    } for s in songs[:200]]
    async with _play_lock:
        play_state.playlist = playlist
        play_state.current_index = 0
        play_state.device_id = device_id
    if miot_client:
        # R5-02: 压制循环必须在 play 之前结束
        async with _suppress_native(device_id) as suppressor:
            await suppressor.stop()
            ok = await _play_on_device(device_id, 0)
            if ok:
                async with _play_lock:
                    play_state.is_playing = True
                    play_state._play_start_time = time.monotonic()
                logger.info(f"[VoiceCmd] {label} ({len(playlist)} 首)")


async def _exec_play_album(device_id: str, query: str, payload: dict) -> None:
    """R6-B7: 播放专辑（payload: {album, artist?}）"""
    album = str(payload.get("album", "") or "")
    artist = str(payload.get("artist", "") or "")
    songs = _album_tracks(album, artist)
    await _play_voice_song_list(
        device_id, songs, f"按专辑播放: {artist + ' - ' if artist else ''}{album}"
    )
    if monitor:
        monitor.mark_query_handled(device_id, query)


async def _exec_play_style(device_id: str, query: str, payload: dict) -> None:
    """R6-B7: 播放年代/风格（payload: {keyword, kind}）"""
    keyword = str(payload.get("keyword", "") or "")
    songs = _style_tracks(keyword)
    await _play_voice_song_list(device_id, songs, f"按年代/风格播放: {keyword}")
    if monitor:
        monitor.mark_query_handled(device_id, query)


# 顺序即匹配优先级（与拆分前完全一致）
_VOICE_REGEX_HANDLERS = (
    ("sleep_timer", _probe_sleep_timer, _exec_sleep_timer),
    ("sleep_timer_end_song", _probe_sleep_timer_end_song, _exec_sleep_timer_end),
    ("sleep_timer_end_album", _probe_sleep_timer_end_album, _exec_sleep_timer_end),
    ("cancel_timer", _probe_cancel_timer, _exec_cancel_timer),
    ("create_alarm", _probe_create_alarm, _exec_alarm_from_query),
    ("query_current_song", _probe_query_current_song, _exec_query_current_song),
    ("seek_forward", _probe_seek_forward, _exec_seek),
    ("seek_backward", _probe_seek_backward, _exec_seek),
    ("seek_start", _probe_seek_start, _exec_seek),
    # R6-B7: 专辑 / 年代风格必须排在 play_artist 之前——"播放80年代的歌"会被
    # "播放(.+)的歌" 误当成歌手名；专辑 probe 只在曲库真实存在该专辑时命中
    ("play_album", _probe_play_album, _exec_play_album),
    ("play_style", _probe_play_style, _exec_play_style),
    ("play_artist", _probe_play_artist, _exec_play_artist),
)


async def _run_voice_regex_handlers(device_id: str, query: str) -> bool:
    """按注册顺序跑正则前置指令；命中一条即返回 True（与旧 if/elif 的 return 语义一致）"""
    for cmd_type, probe, handler in _VOICE_REGEX_HANDLERS:
        payload = probe(query)
        if payload is None:
            continue
        await handler(device_id, query, payload)
        return True
    return False


# ── VoiceEngine 匹配后的执行 handler ──

async def _exec_play_song(device_id: str, query: str, result) -> Optional[str]:
    """播放歌曲（本地命中优先，未命中走在线）；该分支自行收尾，返回 None 表示跳过公共收尾"""
    # 立即启动 stop_all_media（抢先劫持，打断小爱原生播放）
    # 注意：不能 fire-and-forget，否则 stop 命令可能在 play_music_url 之后到达音箱，
    # 把刚启动的播放给停掉（本地播放路径的竞态条件）。
    # 在线路径因 kuwo 搜索耗时，stop 会在 play 之前完成；本地路径必须显式 await。
    stop_task = None
    if miot_client and device_id:
        stop_task = _create_background_task(miot_client.stop_all_media(device_id), "stop_all_media")

    song_name = result.argument or query
    # online_only_voice 开关：语音指令只走在线播放（避免NAS转码耗时），web页面点播不受影响
    online_only_voice = config.get("online_only_voice", False)
    if online_only_voice:
        local_results = []
        logger.info(f"[VoiceCmd] online_only_voice 已开启，跳过本地搜索直接走在线: {song_name}")
    else:
        local_results = await asyncio.to_thread(scanner.search, song_name)

    if local_results:
        # 本地命中：压制循环覆盖"等待stop_all_media + 状态更新"，
        # V-7: play_music_url 放到压制结束之后下发，避免水印音在压制窗口外起播。
        real_index = 0
        target = local_results[0]
        async with _suppress_native(device_id):
            # 等 stop_all_media 完成，确保 stop 命令在 play 之前到达音箱
            if stop_task:
                try:
                    await asyncio.wait_for(stop_task, timeout=3.5)
                except Exception as e:
                    logger.warning(f"[VoiceCmd] stop_all_media 等待失败: {e}")

            # 本地命中：直接 play_url
            all_songs = scanner.get_songs(limit=5000)
            target_path = target.get("filepath", "")
            real_index = next(
                (i for i, s in enumerate(all_songs) if s.get("filepath") == target_path), None
            )
            async with _play_lock:
                if real_index is None:
                    real_index = 0
                    play_state.playlist = list(local_results)
                else:
                    play_state.playlist = list(all_songs)
                # 传赋值后的 playlist 对象本身（而非 all_songs）：
                # enrich 内通过身份校验防止 await 期间歌单被替换后写错位置
                new_playlist = play_state.playlist
                play_state.current_index = real_index
                play_state.device_id = device_id

                # 元数据查询改 fire-and-forget（不阻塞播放）
                _create_background_task(_enrich_playlist_metadata(song_name, real_index, new_playlist), "enrich_metadata")

                # 记录下发曲目指纹（B 档）：轨道2 用它区分"自己下发的同一首"与"原生起播的另一首"
                if miot_client:
                    miot_client.mark_own_play(device_id, target.get("title"), target.get("duration"))

                # 提前 mark_query_handled：避免 _play_on_device 执行期间 MediaWatcher 反查到未处理 query 重复触发
                if monitor:
                    monitor.mark_query_handled(device_id, query)
                _schedule_play_state_save()

        # V-7/V-12: 压制结束、锁释放后再下发播放；C⑤: 带一次状态校验重试
        ok = await _play_with_verify(device_id, real_index)
        async with _play_lock:
            if ok:
                play_state.is_playing = True
                play_state._play_start_time = time.monotonic()
        if ok:
            logger.info(f"[VoiceCmd] 本地播放: {target.get('title', song_name)}")
        return None

    # N-3: 播放意图里常混入非音乐内容（"播放新闻/今天天气"），
    # 本地没有对应歌曲时不要再去在线音源搜出无关结果。
    _NON_MUSIC_NOUNS = (
        "新闻", "广播", "天气", "预报", "评书", "相声", "故事", "电台",
        "播客", "有声书", "广播剧", "小说", "英语", "课程", "闹钟",
    )
    if any(k in song_name for k in _NON_MUSIC_NOUNS):
        logger.info(f"[VoiceCmd] 播放意图含非音乐内容，跳过接管: {song_name!r}")
        if monitor:
            monitor.mark_query_handled(device_id, query)
        return None
    # 本地未命中：在线搜索
    # R-3/N-4: 压制循环只覆盖"搜索 + URL处理 + 等待stop"，
    # play 由 _play_online_song 在压制结束后下发（含 0.6s 状态校验）。
    async with _suppress_native(device_id) as suppressor:
        ok, song, song_data = await _play_online_song(
            device_id, song_name, stop_task=stop_task, mark_query_handled=True,
            original_query=query, suppress=suppressor,
        )
        if song:
            async with _play_lock:
                if ok:
                    play_state.playlist = [song]
                    play_state.current_index = 0
                    play_state.device_id = device_id
                    play_state.duration = int(song_data.get("duration", 0))
                    play_state.is_playing = True
                    play_state._play_start_time = time.monotonic()
                    logger.info(f"[VoiceCmd] 在线播放: {song['artist']} - {song['title']}")
                else:
                    logger.warning(f"[VoiceCmd] 在线播放失败: {song['title']}")

    if monitor:
        monitor.mark_query_handled(device_id, query)
    return None


async def _exec_next(device_id: str, query: str, result) -> str:
    next_idx = play_state._get_next_index()
    # SINGLE 模式下 _get_next_index 返回 None，但用户明确要求"下一首"时应强制切到下一首
    if next_idx is None and play_state.mode == PlayMode.SINGLE and play_state.playlist:
        nxt = (play_state.current_index or 0) + 1
        if nxt < len(play_state.playlist):
            next_idx = nxt
    device = play_state.device_id or device_id
    if next_idx is not None and device:
        # V-7: 上下首同样纳入原生压制；V-12: 设备 IO 放到锁外
        async with _suppress_native(device):
            if miot_client:
                await miot_client.stop_all_media(device)
            async with _play_lock:
                play_state.current_index = next_idx
                song = play_state.current_song() or {}
                if miot_client:
                    miot_client.mark_own_play(device, song.get("title"), song.get("duration"))
                _schedule_play_state_save()
        ok = await _play_on_device(device, next_idx)
        async with _play_lock:
            if ok:
                play_state.is_playing = True
                song = play_state.current_song()
                song_title = song.get("title", "") if song else ""
                return f"已切换到《{song_title}》"
            return "切换失败"
    if play_state.playlist:
        # 已 stop_all_media 但无下一曲，同步停止状态
        if miot_client and device:
            await miot_client.stop_all_media(device)
        async with _play_lock:
            play_state.stop_playing()
        return "没有下一首了"
    return "播放列表为空"


async def _exec_previous(device_id: str, query: str, result) -> str:
    prev_idx = play_state._get_prev_index()
    device = play_state.device_id or device_id
    if prev_idx is not None and device:
        async with _suppress_native(device):
            if miot_client:
                await miot_client.stop_all_media(device)
            async with _play_lock:
                play_state.current_index = prev_idx
                song = play_state.current_song() or {}
                if miot_client:
                    miot_client.mark_own_play(device, song.get("title"), song.get("duration"))
                _schedule_play_state_save()
        ok = await _play_on_device(device, prev_idx)
        async with _play_lock:
            if ok:
                play_state.is_playing = True
                song = play_state.current_song()
                song_title = song.get("title", "") if song else ""
                return f"已切换到《{song_title}》"
            return "切换失败"
    if play_state.current_index is not None and device:
        # 已是第一首，重播当前
        async with _suppress_native(device):
            if miot_client:
                await miot_client.stop_all_media(device)
        ok = await _play_on_device(device, play_state.current_index)
        async with _play_lock:
            if ok:
                play_state.is_playing = True
        return "已是第一首，重新播放" if ok else "重播失败"
    # 已 stop_all_media 但无当前歌曲，同步停止状态
    if miot_client and device:
        await miot_client.stop_all_media(device)
    async with _play_lock:
        play_state.stop_playing()
    return "没有正在播放的歌曲"


async def _exec_stop(device_id: str, query: str, result) -> str:
    if miot_client:
        await miot_client.stop_all_media(device_id)
    async with _play_lock:
        play_state.stop_playing()
    return "已停止播放"


async def _exec_play_playlist(device_id: str, query: str, result) -> str:
    """P0-3: 支持"播放歌单 睡前"点名 Web 歌单（含模糊匹配与序位）"""
    arg = (result.argument or "").strip()
    start_index = 0
    # 解析序位："第三首" / "第3首"
    ordinal_match = re.search(r'第?\s*([零一二两三四五六七八九十百\d]+)\s*首', arg or "")
    if ordinal_match:
        ordinal = _parse_cn_number(ordinal_match.group(1))
        if ordinal and ordinal > 0:
            start_index = ordinal - 1
        arg = (arg[:ordinal_match.start()] + arg[ordinal_match.end():]).strip()
    arg = re.sub(r'^(的|歌单)', '', arg).strip()

    target_playlist = _match_playlist_by_name(arg) if arg else None
    if arg and target_playlist is None:
        names = [pl.get("name", "") for pl in config.get("playlists", [])]
        if names:
            return f"没有找到歌单「{arg}」，现有歌单：{'、'.join(names[:5])}"
        return "还没有创建歌单，请先在网页的歌单管理中创建"

    if target_playlist is not None:
        songs = await asyncio.to_thread(_playlist_songs_from_config, target_playlist)
        playlist_label = target_playlist.get("name", arg)
        if not songs:
            songs = []
            return f"歌单「{playlist_label}」为空或歌曲已移除"
    else:
        songs = scanner.get_songs(limit=500)
        playlist_label = ""
    if songs:
        # V-7: 歌单播放同样纳入原生压制，play 在压制结束后下发
        async with _suppress_native(device_id):
            if miot_client and device_id:
                await miot_client.stop_all_media(device_id)
        ok = await _play_song_list_on_device(device_id, songs, start_index)
        if ok:
            return f"正在播放歌单「{playlist_label}」" if playlist_label else "正在播放歌单"
        return "播放失败"
    return ""


async def _exec_play_favorite(device_id: str, query: str, result) -> str:
    """P1-7: "播放我喜欢的" → 收藏列表"""
    paths = await get_favorite_filepaths()
    songs = await asyncio.to_thread(_songs_with_index, paths) if paths else []
    if not songs:
        return "还没有收藏歌曲，可以在网页音乐库里点小心心收藏"
    async with _suppress_native(device_id):
        if miot_client and device_id:
            await miot_client.stop_all_media(device_id)
    ok = await _play_song_list_on_device(device_id, songs, 0)
    return "正在播放我的收藏" if ok else "播放失败"


async def _exec_play_recent(device_id: str, query: str, result) -> str:
    """P1-7: "播放最近播放" → 播放历史"""
    paths = await get_history_filepaths(50)
    songs = await asyncio.to_thread(_songs_with_index, paths) if paths else []
    if not songs:
        return "还没有播放记录"
    async with _suppress_native(device_id):
        if miot_client and device_id:
            await miot_client.stop_all_media(device_id)
    ok = await _play_song_list_on_device(device_id, songs, 0)
    return "正在播放最近播放" if ok else "播放失败"


async def _exec_set_play_mode(device_id: str, query: str, result) -> str:
    param = result.command.param
    mode_map = {
        "random": PlayMode.SHUFFLE,
        "single": PlayMode.SINGLE_LOOP,
        "loop": PlayMode.LIST_LOOP,
        "order": PlayMode.LIST,
    }
    mode_names = {"random": "随机", "single": "单曲循环", "loop": "列表循环", "order": "顺序"}

    # "循环播放XXX" 带歌曲名时，用户期望单曲循环（循环播放这首歌）
    # 否则"循环播放"（不带歌曲名）仍为列表循环
    arg = (result.argument or "").strip()
    if param == "loop" and arg:
        param = "single"
        logger.info(f"[VoiceCmd] 带歌曲名的'循环播放'识别为单曲循环: {arg}")

    if param in mode_map:
        async with _play_lock:
            play_state.mode = mode_map[param]
        logger.info(f"[VoiceCmd] 播放模式切换为: {play_state.mode.value}")
        result_text = f"已切换到{mode_names.get(param, param)}模式"
    else:
        result_text = "模式切换失败"

    # 特殊处理："循环播放XXX" / "随机播放XXX" 等，XXX 是歌曲名时，切换模式后播放该歌曲
    if arg and miot_client and device_id:
        logger.info(f"[VoiceCmd] set_play_mode 带歌曲名，尝试播放: {arg}")
        # 启动 stop_all_media（set_play_mode 分支没有 stop_task，这里创建）
        stop_task2 = _create_background_task(miot_client.stop_all_media(device_id), "stop_all_media")
        # 复用 play_song 的处理逻辑
        if config.get("online_only_voice", False):
            local_results = []
        else:
            local_results = await asyncio.to_thread(scanner.search, arg)
        if local_results:
            try:
                await asyncio.wait_for(stop_task2, timeout=3.5)
            except Exception as e:
                logger.warning(f"[VoiceCmd] stop_all_media 等待失败: {e}")
            all_songs = scanner.get_songs(limit=5000)
            target = local_results[0]
            target_path = target.get("filepath", "")
            real_index = next(
                (i for i, s in enumerate(all_songs) if s.get("filepath") == target_path), None
            )
            # R-11: 本地分支补压制；锁内只做状态赋值，设备 IO 移到锁外
            ok = False
            # R5-02: 先结束压制循环再下发 play，避免 stop 晚于 play 把自己停掉
            async with _suppress_native(device_id) as suppressor:
                async with _play_lock:
                    if real_index is None:
                        real_index = 0
                        play_state.playlist = list(local_results)
                    else:
                        play_state.playlist = list(all_songs)
                    play_state.current_index = real_index
                    play_state.device_id = device_id
                    # 提前 mark_own_play：避免 MediaWatcher 误拦截
                    if miot_client:
                        miot_client.mark_own_play(device_id)
                await suppressor.stop()
                ok = await _play_on_device(device_id, real_index)
                async with _play_lock:
                    if ok:
                        play_state.is_playing = True
            if ok:
                logger.info(f"[VoiceCmd] 模式+本地播放: {target.get('title', arg)}")
                result_text = f"已切换到{mode_names.get(param, param)}模式，播放 {target.get('title', arg)}"
        else:
            # 在线搜索（压制循环覆盖搜索+处理，play 在压制结束后下发）
            async with _suppress_native(device_id) as suppressor:
                ok, song_dict, song_data = await _play_online_song(
                    device_id, arg, stop_task=stop_task2,
                    mark_query_handled=True, original_query=query,
                    suppress=suppressor,
                )
                if song_dict:
                    async with _play_lock:
                        play_state.playlist = [song_dict]
                        play_state.current_index = 0
                        play_state.device_id = device_id
                        play_state.duration = int(song_data.get("duration", 0) or 0)
                        if ok:
                            play_state.is_playing = True
                            play_state._play_start_time = time.monotonic()
                            logger.info(f"[VoiceCmd] 模式+在线播放: {song_dict.get('artist')} - {song_dict.get('title')}")
                            result_text = f"已切换到{mode_names.get(param, param)}模式，播放 {song_dict.get('title', arg)}"
    return result_text


async def _exec_set_volume(device_id: str, query: str, result) -> str:
    param = result.command.param
    arg = result.argument
    parsed = None
    if param == "absolute":
        # 支持中文数字（如"百分之三十" → 30）、阿拉伯数字与"静音/关闭音量"
        parsed = _volume_from_command(arg, result.keyword)
        vol = parsed if parsed is not None else play_state.volume
    elif param == "up":
        vol = min(100, play_state.volume + 10)
    elif param == "down":
        vol = max(0, play_state.volume - 10)
    else:
        vol = play_state.volume

    # R6-10: 超范围明确 clamp，并把实际生效值告诉用户（不再静默）
    clamped = min(100, max(0, vol))
    if clamped != vol:
        logger.info(f"[VoiceCmd] 音量 {vol} 超出 0-100，已限制为 {clamped}")
        vol = clamped
    if miot_client:
        await miot_client.set_volume(device_id, vol)
    async with _play_lock:
        play_state.volume = vol
    # R6-C2: 音量变化事件（来源 voice，便于 HA/面板同步）
    try:
        from app.events import emit
        emit("volume_change", device_id=device_id, volume=vol, source="voice")
    except Exception:
        pass
    logger.info(f"[VoiceCmd] 音量设置为: {vol} (arg={arg!r})")
    if parsed is not None and parsed > 100:
        return f"音量已调到{vol}（最大100）"
    return f"音量已调到{vol}"


async def _exec_create_alarm(device_id: str, query: str, result) -> str:
    alarm_text = result.argument
    alarm_match = _parse_alarm_from_query(alarm_text) if alarm_text else None
    if not alarm_match:
        return "没听清闹钟时间，试试说「设置闹钟 每天早上8点播放」"
    hour_val, minute_val, song_hint = alarm_match
    song_index = await _find_song_index_by_hint(song_hint) if song_hint else None
    _register_alarm(hour_val, minute_val, song_hint or "", song_index)
    log_msg = f"创建闹钟: 每天 {hour_val:02d}:{minute_val:02d}"
    if song_hint:
        log_msg += f" 歌曲: {song_hint}"
    logger.info(f"[VoiceCmd] {log_msg}")
    song_info = f" 播放《{song_hint}》" if song_hint else ""
    return f"已创建闹钟，每天 {hour_val:02d}:{minute_val:02d}{song_info}"


async def _exec_download_current(device_id: str, query: str, result) -> str:
    """下载当前播放的歌曲：判断是否本地，非本地走下载流程"""
    song = play_state.current_song()
    if not song:
        return "没有正在播放的歌曲"
    filepath = song.get("filepath", "")
    # 判断是否本地歌曲：filepath 在 scanner 中存在
    is_local = bool(filepath) and scanner.get_index_by_filepath(filepath) is not None
    if is_local:
        return "当前歌曲已在本地，无需下载"
    # 在线播放的歌曲，从标题+歌手构建搜索词
    title = song.get("title") or song.get("display_title") or ""
    artist = song.get("artist") or song.get("display_artist") or ""
    keyword = f"{artist} {title}".strip() if artist else title
    if not keyword:
        return "无法获取当前歌曲信息"
    # 后台执行避免阻塞语音回调链
    _create_background_task(_download_via_kuwo(keyword), "voice_download_current")
    return f"正在后台下载: {keyword}"


async def _exec_download(device_id: str, query: str, result) -> str:
    """直接下载指定歌曲：argument 为搜索词"""
    keyword = result.argument
    if not keyword:
        return "请告诉我要下载哪首歌，比如「下载 周杰伦 青花瓷」"
    _create_background_task(_download_via_kuwo(keyword), "voice_download")
    return f"正在后台下载: {keyword}"


# 指令类型 → handler（新增指令：实现 handler + 在此注册一行）
_VOICE_EXEC_HANDLERS = {
    "play_song": _exec_play_song,
    "play_playlist": _exec_play_playlist,
    "play_favorite": _exec_play_favorite,
    "play_recent": _exec_play_recent,
    "next": _exec_next,
    "previous": _exec_previous,
    "stop": _exec_stop,
    "set_play_mode": _exec_set_play_mode,
    "set_volume": _exec_set_volume,
    "create_alarm": _exec_create_alarm,
    "download_current": _exec_download_current,
    "download": _exec_download,
}


async def _on_voice_message(device_id: str, msg: dict, _claimed: bool = False) -> None:
    """语音消息回调：VoiceEngine 匹配 → 执行播放控制 + 睡眠定时/闹钟

    R6-A6: 执行链不再是 785 行 if/elif，改为"正则前置注册表 + 引擎指令注册表"分发；
    本函数只保留去重/认领、统一异常处理与结果收尾。

    _claimed=True 表示调用方（轨道2拦截路径）已通过 try_claim_query 原子认领，
    此处不再重复认领。
    """
    # 检查设备是否已勾选
    selections: dict = config.get("device_selections", {})
    if not selections.get(device_id, False):
        logger.info(f"[VoiceCmd] 设备未勾选，跳过: device={device_id[:12]}...")
        return
    query = msg.get("query", "")
    if not query:
        return

    # C1: 每次执行前清空上一次结果，避免 /api/voice/intent 返回陈旧文案
    global _last_voice_result
    _last_voice_result = ""

    # V-9: 多设备回声去重——同一句话 3 秒内已在其它设备处理过则跳过
    # R-7: 用消息自身 timestamp（说话时刻）而非处理时刻计时
    _msg_ts = msg.get("timestamp_ms")
    if _is_cross_device_duplicate(
        device_id, query, (_msg_ts / 1000.0) if isinstance(_msg_ts, (int, float)) else None
    ):
        logger.info(
            "[VoiceCmd] 多设备重复指令，跳过: device=%s query=%r",
            device_id[:12], query[:40]
        )
        return

    # 去重：原子认领。双轨道（对话监控/媒体拦截）并发到达同一 query 时
    # 只有先到者认领成功，消除"检查→数秒处理→标记"窗口内另一轨道重复执行
    # （重复执行曾导致重复创建闹钟/孤儿睡眠定时器/播放互相打断）
    # Q-1/R-6: 认领窗口不再按"消息时间戳"过滤（within_sec=0）。
    # 回调队列串行消费，前几条在线点播各耗时 5~10s 时，第 4 条出队时距其
    # timestamp 已超过 30s，按消息时间过滤会静默丢弃指令。
    # 入队处（monitor._poll_device）已按 MESSAGE_TTL_SEC 做过 age 过滤，足够防止重放。
    if not _claimed and monitor and not monitor.try_claim_query(
        device_id, query, within_sec=0, message_ts=_msg_ts if isinstance(_msg_ts, int) else None
    ):
        logger.debug(f"[VoiceCmd] query 已被处理，跳过: device={device_id[:12]}... query={query[:40]!r}")
        return

    # === 正则前置指令（睡眠定时 / 闹钟 / 查询 / seek / 按歌手）===
    # 各指令可通过前端管理界面禁用（probe 内检查 _is_voice_cmd_enabled）
    if await _run_voice_regex_handlers(device_id, query):
        return

    # === 通用语音引擎 ===
    result = voice_engine.handle_message(query)
    if not result:
        # P2-1: 未命中任何指令，但含明确播放意图时，把整句当搜索词兜底一次
        if miot_client and device_id and re.search(r'播放|放一首|放首|来一首|来首|想听|放点|放个', query):
            fuzzy_kw = re.sub(
                r'^(请|帮我|麻烦)?\s*(播放|放一首|放首|来一首|来首|想听|放点|放个)\s*', '', query
            ).strip() or query
            logger.info(f"[VoiceCmd] 未命中指令，按播放意图兜底搜索: {fuzzy_kw!r}")
            stop_task = _create_background_task(miot_client.stop_all_media(device_id), "stop_all_media")
            async with _suppress_native(device_id) as suppressor:
                local_results = []
                if not config.get("online_only_voice", False):
                    local_results = await asyncio.to_thread(scanner.fuzzy_search, fuzzy_kw)
                if local_results:
                    try:
                        await asyncio.wait_for(stop_task, timeout=3.5)
                    except Exception:
                        pass
                    if monitor:
                        monitor.mark_query_handled(device_id, query)
                    # R5-02: 下发 play 前先结束压制，避免 stop 晚到把自己停掉
                    await suppressor.stop()
                    ok = await _play_song_list_on_device(device_id, local_results, 0)
                    logger.info(f"[VoiceCmd] 兜底本地播放: {fuzzy_kw} ok={ok}")
                    return
                ok, song, song_data = await _play_online_song(
                    device_id, fuzzy_kw, stop_task=stop_task,
                    mark_query_handled=True, original_query=query,
                    suppress=suppressor,
                )
                if song and ok:
                    async with _play_lock:
                        play_state.playlist = [song]
                        play_state.current_index = 0
                        play_state.device_id = device_id
                        play_state.duration = int(song_data.get("duration", 0) or 0)
                        play_state.is_playing = True
                        play_state._play_start_time = time.monotonic()
                    logger.info(f"[VoiceCmd] 兜底在线播放: {song.get('artist')} - {song.get('title')}")
                    return

        # 未匹配任何指令：用户与小爱聊天（如问天气）打断了音乐
        # 触发 smart_resume：等待 TTS 结束后自动恢复播放
        if play_state.is_playing and play_state.current_song() and miot_client:
            _schedule_smart_resume(device_id)
            logger.info(f"[SmartResume] 检测到播放被打断，启动智能恢复任务: query={query[:40]!r}")
        return
    logger.info(f"[VoiceCmd] 命中: type={result.command.type} keyword={result.keyword} arg={result.argument}")

    result_text = ""

    try:
        handler = _VOICE_EXEC_HANDLERS.get(result.command.type)
        if handler is None:
            # N-2: 命中关键词但该 type 没有执行分支（内置指令未实现/配置里手工新增了未知 type），
            # 以前会静默什么都不做（用户以为"小爱没反应"），这里显式告警并回一句提示。
            logger.warning(
                "[VoiceCmd] 未实现的指令类型: type=%r keyword=%r query=%r",
                result.command.type, result.keyword, query[:60],
            )
            result_text = f"指令 {result.command.type} 暂未实现"
        else:
            result_text = await handler(device_id, query, result)
            if result_text is None:
                # play_song 分支自行 mark_query_handled 并收尾（与拆分前 return 语义一致）
                return

    except Exception as e:
        logger.error(f"[VoiceCmd] 指令执行异常: {e}", exc_info=True)
        if not result_text:
            result_text = "指令执行失败"

    # 全局标记 query 为已处理
    # 防止 MediaWatcher 检测到播放状态变化后反查到未处理的 query 并重复触发拦截
    if monitor and query:
        monitor.mark_query_handled(device_id, query)

    # 仅记录日志，不再 TTS 播报（TTS 已移除）
    # C1: 记录最近一次执行结果，供通用文本意图 API 返回
    _last_voice_result = result_text or ""

    # O6: 搜索无结果/URL 无效时记录明确提示，便于用户在 Web UI 日志中定位问题
    if result_text:
        logger.info(f"[VoiceCmd] 结果: {result_text}")
        # P0-4: 失败/无结果类提示开启语音反馈时播报一句，避免"小爱没反应"的误解
        if any(k in result_text for k in ("失败", "没有", "未找到", "无法", "不存在", "为空")):
            await _voice_speak(device_id, result_text)
    elif not play_state.is_playing:
        # 搜索无结果且未播放时，记录提示
        logger.warning(f"[VoiceCmd] 语音指令 '{query}' 未能触发播放（可能搜索无结果或 URL 无效）")


async def _enrich_playlist_metadata(song_name: str, real_index: int, playlist: list) -> None:
    """后台补全播放列表中的在线元数据（fire-and-forget，不阻塞播放）

    从酷我/网易云获取封面、歌手、标题等显示字段，写入 playlist[real_index]。
    失败静默，不影响播放。

    playlist 必须传入赋值给 play_state.playlist 的那个列表对象本身：
    await 搜索期间 playlist 可能被其他协程整体替换（如新的播放指令），
    锁内通过身份（is）校验，只有仍是同一个列表时才写入，
    避免把旧歌单的元数据写进新歌单的同位置。
    """
    try:
        kw_search = await search_by_keyword(song_name)
        if kw_search.get("code") == 0 and kw_search.get("data"):
            online = kw_search["data"]
            if real_index is not None and real_index < len(playlist):
                async with _play_lock:
                    # 锁内身份校验：playlist 在 await 期间可能已被整体替换
                    if play_state.playlist is playlist and real_index < len(playlist):
                        enriched = dict(playlist[real_index])
                        if online.get("cover_url"):
                            enriched["cover_url"] = online["cover_url"]
                        if online.get("artist"):
                            enriched["display_artist"] = online["artist"]
                        if online.get("title"):
                            enriched["display_title"] = online["title"]
                        playlist[real_index] = enriched
                        logger.info(
                            f"[VoiceCmd] 在线元数据已补充: title={online.get('title')} artist={online.get('artist')}"
                        )
    except Exception as e:
        logger.debug(f"[VoiceCmd] 在线元数据查询失败: {e}")


async def _download_via_kuwo(keyword: str) -> str:
    """通过酷我搜索并加入下载队列（语音指令复用）

    流程：搜索 keyword → 取首个匹配 → add_task 入库 → worker 自动处理下载（图片/歌词/最佳音质）
    使用 skip_formats=True 加速搜索，具体格式由 worker 调 query_song_by_id 精确查询时获取。

    Args:
        keyword: 搜索关键词（歌名或"歌手 歌名"）

    Returns:
        结果消息（用于日志记录）
    """
    if not keyword:
        return "请告诉我要下载哪首歌"
    try:
        results = await kuwo_search(keyword, limit=1, skip_formats=True)
    except Exception as e:
        logger.error(f"[VoiceCmd] 酷我搜索失败: {e}", exc_info=True)
        return f"搜索失败: {e}"
    if not results:
        return f"没找到歌曲: {keyword}"
    r = results[0]
    pure_id = r.id.replace("kuwo_", "")
    if not pure_id:
        return "歌曲 ID 无效"
    task_id = f"kuwo_voice_{pure_id}_{int(time.time())}"
    # 音质选择：默认 flac（worker 内部会回退到 mp3 如果 flac 不可用）
    flac_priority = config.get("download", {}).get("flac_priority", True)
    fmt = "flac" if flac_priority else "mp3"
    try:
        await add_task(
            task_id=task_id,
            source="kuwo",
            music_id=pure_id,
            title=r.title,
            artist=r.artist,
            album=r.album,
            cover_url=r.cover or "",
            format_type=fmt,
        )
        logger.info(f"[VoiceCmd] 已加入下载队列: {r.artist} - {r.title} (task_id={task_id}, fmt={fmt})")
        return f"已加入下载: {r.artist} - {r.title}"
    except Exception as e:
        logger.error(f"[VoiceCmd] 加入下载队列失败: {e}", exc_info=True)
        return f"下载失败: {e}"


async def _on_native_playback_intercept(device_id: str, query: Optional[str]) -> None:
    """轨道2（media_watcher）检测到原生播放时的拦截回调

    Args:
        device_id: 设备 ID
        query: 反查到的最近对话 query（可能为 None）
    """
    if not query:
        return

    # A9: 拦截事件（Webhook 可订阅；默认关闭时只进内存事件表）
    try:
        from app.events import emit
        emit("intercept", device_id=device_id, query=query)
    except Exception:
        pass

    # 复用 _on_voice_message 的逻辑（_claimed=True：media_watcher 已原子认领该 query）
    logger.info(f"[MediaWatcher] 触发拦截: device={device_id[:12]}... query={query!r}")
    await _on_voice_message(device_id, {"query": query, "answer": ""}, _claimed=True)


async def _smart_resume_playback(device_id: str, timeout: int = 30) -> None:
    """语音打断后智能恢复播放

    场景：用户问"今天天气"等非音乐问题，小爱 TTS 回答打断了音乐。
    逻辑（参考 songloft-plugin-miot 的 smart_resume）:
    1. 等待 3 秒让 TTS 开始
    2. 轮询设备状态每 2 秒
    3. 检测 status != 1（设备空闲）→ 重新推送当前歌曲 URL
    4. 超时但设备仍在播放 → 说明已自动恢复，不重发 URL
    """
    if not play_state.is_playing or not play_state.current_song():
        return
    # N-6: 记录发起时的曲目，恢复前若已被切歌则放弃本次恢复
    scheduled_index = play_state.current_index
    client = await _check_miot()
    if not client:
        return

    # 等待 3 秒让 TTS 开始播报
    await asyncio.sleep(3)
    if not play_state.is_playing:
        return

    poll_interval = 2.0
    start_time = time.monotonic()
    device_became_idle = False

    while time.monotonic() - start_time < timeout:
        if not play_state.is_playing:
            return
        try:
            # R-12: 状态查询加 3s 超时，避免接口抖动把恢复任务卡在单次请求上
            raw = await asyncio.wait_for(client.get_player_status(device_id), timeout=3.0)
            info = _parse_player_info(raw)
        except Exception as e:
            logger.debug(f"[SmartResume] 状态轮询失败: {e}")
            await asyncio.sleep(poll_interval)
            continue
        # status != 1 表示设备空闲（TTS 结束）
        if info["status"] != 1:
            device_became_idle = True
            break
        await asyncio.sleep(poll_interval)

    if not play_state.is_playing:
        return

    if not device_became_idle:
        # 超时：设备一直在播放，说明已自动恢复，无需重发
        logger.info("[SmartResume] 设备仍在播放，跳过恢复")
        return

    # 设备空闲（TTS 结束），重新推送当前歌曲 URL
    if play_state.current_index is None:
        return
    song = play_state.current_song()
    if not song:
        return
    logger.info(f"[SmartResume] 检测到设备空闲，恢复播放: {song.get('title', '')}")
    # V-12: 设备 IO 放到锁外；N-6: 期间已被切歌则放弃恢复
    async with _play_lock:
        resume_index = play_state.current_index
        if resume_index != scheduled_index:
            logger.info("[SmartResume] 期间已切歌，放弃本次恢复")
            return
    ok = await _play_on_device(device_id, resume_index)
    async with _play_lock:
        if ok:
            play_state._play_start_time = time.monotonic()
            play_state.is_playing = True
            logger.info("[SmartResume] 播放已恢复")


def _parse_timer_minutes(query: str) -> Optional[int]:
    """从语音文本中解析睡眠定时分钟数，如 '30分钟后停止播放' / '三十分钟后停止' -> 30

    N-1: 支持中文数字与"半小时/一个小时"等口语表达（此前只认阿拉伯数字，
    "三十分钟后停止播放"会命中 sleep_timer 却没有执行分支，表现为完全静默）。
    """
    def _num(text: str) -> Optional[int]:
        text = (text or "").strip()
        if not text:
            return None
        if "半" in text:
            return 30
        cn = _parse_cn_number(text)
        if cn is not None:
            return cn
        m = re.search(r"\d+", text)
        return int(m.group(0)) if m else None

    # X 分钟(后)停止/关闭；X 小时(后)停止
    m = re.search(r'([零一二两三四五六七八九十百半\d]+)\s*个?\s*分钟?\s*后?\s*(?:停止|关闭|停|关)', query)
    if m:
        return _num(m.group(1))
    m = re.search(r'([零一二两三四五六七八九十百半\d]+)\s*个?\s*小时\s*后?\s*(?:停止|关闭|停|关)', query)
    if m:
        if "半" in m.group(1):
            return 30
        hours = _num(m.group(1))
        return hours * 60 if hours else None
    m = re.search(r'定时\s*([零一二两三四五六七八九十百半\d]+)\s*个?\s*分钟?', query)
    if m:
        return _num(m.group(1))
    m = re.search(r'([零一二两三四五六七八九十百半\d]+)\s*个?\s*分钟?\s*后?自动停止', query)
    if m:
        return _num(m.group(1))
    return None


def _parse_alarm_from_query(query: str) -> Optional[tuple[int, int, Optional[str]]]:
    """从语音文本中解析闹钟时间，如 '每天早上8点播放' -> (8, 0, None)

    支持 12 小时制：下午/晚上 X 点 → hour + 12（13~23 点）。
    中午 X 点视为 12 点（中午12点 = 12:00，中午1点 = 13:00）。
    """
    # 检测时段修饰词
    period_match = re.search(r'(早上|上午|中午|下午|晚上|傍晚|清晨)', query)
    period = period_match.group(1) if period_match else ""

    def _apply_period(hour: int) -> int:
        """根据时段修饰词转换小时数（12小时制 → 24小时制）"""
        if period in ("下午", "晚上", "傍晚") and 1 <= hour <= 11:
            return hour + 12
        if period == "晚上" and hour == 12:
            return 0  # 晚上12点 = 午夜0点（不转换会被当成正午12点）
        if period == "中午" and hour == 12:
            return 12  # 中午12点 = 12:00
        if period == "中午" and 1 <= hour <= 11:
            return hour + 12  # 中午1点 = 13:00
        return hour

    def _try_pattern(pattern: str) -> Optional[tuple[int, int, Optional[str]]]:
        m = re.search(pattern, query)
        if not m:
            return None
        hour = int(m.group(1))
        minute = int(m.group(2)) if m.group(2) else 0
        song = m.group(3).strip() if m.group(3) else None
        hour = _apply_period(hour)
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return (hour, minute, song)
        return None

    # 模式1: 每天早上X点Y分播放 或 X点Y分播放XXX
    result = _try_pattern(r'每[天日](?:早上|上午|中午|下午|晚上|傍晚|清晨)?\s*(\d{1,2})\s*点\s*(?:\s*(\d{1,2})\s*分)?\s*(?:播放|放)(?:歌曲?\s*)?(.+)?')
    if result:
        return result
    # 模式2: X点播放（也捕获歌曲名，支持"早上8点播放周杰伦"无"每天"前缀）
    result = _try_pattern(r'(?:每[天日])?\s*(?:早上|上午|中午|下午|晚上|傍晚|清晨)?\s*(\d{1,2})\s*点\s*(?:\s*(\d{1,2})\s*分)?\s*(?:播放|放)(?:歌曲?\s*)?(.+)?')
    return result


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
        detected = _detect_lan_server_host()
        if detected:
            config.set("server_host", detected)
            logger.info(f"[Network] 自动检测 LAN IP: {detected} → server_host 已更新")
            return detected
        logger.warning("[Network] 无法检测 LAN IP，请手动配置「服务地址」(server_host)")
    return config.get("server_host", "") or server_host


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    """应用启动/关闭"""
    global _app_start_time
    _app_start_time = time.time()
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

    # uvicorn 启动时会重新配置日志（dictConfig），可能覆盖我们在 _setup_debug_logging
    # 中设置的 propagate。此处重新确保 uvicorn/fastapi logger 传播到 root logger，
    # 使其错误日志也能写入 debug.log 文件。
    if config.get("debug_logging", True) and _debug_fh is not None:
        for name in ["uvicorn", "uvicorn.error", "uvicorn.access", "fastapi"]:
            lg = logging.getLogger(name)
            lg.propagate = True
            if not lg.handlers:
                lg.setLevel(logging.INFO)
        logger.debug("[DebugLog] 已重新应用 uvicorn/fastapi 日志 propagate 设置")

    # 初始化语音引擎
    _init_voice_engine()

    # R5-A1/R6-01: 先注册内置音源，再加载插件（插件同名覆盖会被注册中心拒绝）
    try:
        from app.search import get_all_providers
        await asyncio.to_thread(get_all_providers)
        from app.search.plugin_manager import ensure_plugins_loaded
        await asyncio.to_thread(ensure_plugins_loaded)
    except Exception as e:
        logger.debug(f"[Plugins] 启动期加载插件失败（忽略）: {e}")

    # N-5: 恢复上次的播放队列（只恢复状态，不自动开播）
    _load_play_state()

    # R5-07: 清理旧版本写入的 .nocover/.meta（旧缓存签名不带版本号）
    try:
        await asyncio.to_thread(_purge_legacy_cover_markers)
    except Exception as e:
        logger.debug(f"[Cover] 清理旧封面标记失败（忽略）: {e}")

    # 初始化下载数据库
    try:
        await init_db()
        logger.info("下载数据库已初始化")
    except Exception as e:
        logger.error(f"下载数据库初始化失败: {e}")

    # 初始化定时扫描
    auto_scan = config.get("auto_scan_interval", 0)
    if auto_scan > 0:
        scanner.set_auto_scan(auto_scan)
        logger.info(f"定时扫描已启动: 每 {auto_scan} 分钟")

    # 首次启动自动扫描（检测曲库是否为空，避免空库）
    _bg_scan_task: Optional[asyncio.Task] = None
    # 预声明后台任务，防止启动中途异常导致 shutdown 时 NameError
    _download_task: Optional[asyncio.Task] = None
    _sync_task: Optional[asyncio.Task] = None
    _device_refresh_task: Optional[asyncio.Task] = None
    _state_autosave_task: Optional[asyncio.Task] = None
    stats = scanner.get_stats()
    if stats["total_songs"] == 0:
        # 先尝试从缓存加载
        if not scanner._load_cache():
            logger.info("曲库为空，后台启动首次扫描...")
            async def _background_scan():
                try:
                    await scanner.scan()
                    s = scanner.get_stats()
                    logger.info(f"首次扫描完成: {s['total_songs']} 首歌曲, {s['total_albums']} 张专辑")
                except Exception as e:
                    logger.warning(f"首次扫描失败: {e}")
            _bg_scan_task = asyncio.create_task(_background_scan())
        else:
            s = scanner.get_stats()
            logger.info(f"从缓存恢复曲库: {s['total_songs']} 首歌曲")

    # 启动下载 Worker
    from app.download.worker import set_scan_callback
    set_scan_callback(scanner.scan_new)
    set_scanner_ref(scanner)  # 让worker共享main的scanner实例，避免缓存不同步
    _download_task = asyncio.create_task(download_worker(poll_interval=5.0))
    logger.info("下载 Worker 已启动")

    # 启动歌单同步定时任务
    sync_interval = config.get("playlist_sync_interval", 1800)
    _sync_task = asyncio.create_task(playlist_sync_worker(sync_interval=sync_interval))
    logger.info(f"歌单同步任务已启动, 间隔={sync_interval}s")

    # 如果已配置小米 token，自动连接
    token = config.miot_token
    user_id = config.get("miot_user_id", "")
    if token and user_id:
        await _init_miot_client(user_id, token)
        logger.info(f"小米客户端已初始化 (userId={user_id})")

        # 自动检测 LAN IP 作为 server_host 默认值
        _ensure_server_host()

        # 自动启动对话监控
        if config.get("conversation_monitor_enabled", True):
            await _start_monitor()

        # V-11: 设备列表低频刷新（启动失败/运行期新增设备自愈）
        _device_refresh_task = asyncio.create_task(_device_refresh_loop())
        # N-5: 播放状态定期落盘
        _state_autosave_task = asyncio.create_task(_play_state_autosave_loop())

        # 恢复闹钟任务
        _restore_alarms()

        # token 刷新采用纯被动 401 模式（v0.0.47 起），无需启动主动刷新循环

    yield

    # 关闭
    # 关闭共享代理客户端
    await _close_proxy_client()
    # R6-A9: 释放插件音源持有的客户端（内置 Provider 默认 no-op）
    try:
        from app.search.plugin_manager import plugin_manager
        await plugin_manager.aclose_all()
    except Exception as e:
        logger.debug(f"[Plugins] 关闭音源失败（忽略）: {e}")
    # B10: stop_refresh_loop 已是 no-op（纯被动 401 模式），移除死代码
    # 停止下载 Worker
    stop_worker()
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
    if _sleep_timer_task:
        await _safe_cancel(_sleep_timer_task)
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
        await asyncio.to_thread(_persist_play_state_sync)
    except Exception:
        pass
    for aid, task in list(_alarm_tasks.items()):
        await _safe_cancel(task)
    _alarm_tasks.clear()
    # V-6: 成对停止轨道1/轨道2
    await _stop_monitor()
    if miot_client:
        await miot_client.close()
    await miauth.close()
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
    global miot_client
    # 关闭旧 client（重新登录场景），避免 httpx 连接池泄漏和 callback 累积
    if miot_client is not None:
        try:
            await miot_client.close()
        except Exception:
            pass
    # 清空 token_refresh 中累积的旧回调，避免对新 client 重复调用
    from app.miot.token_refresh import clear_client_callbacks
    clear_client_callbacks()
    ssecurity = config.get("miot_ssecurity", "")
    device_id = config.get("miot_device_id", "")
    miot_client = MinaHTTPClient(user_id, service_token, device_id, ssecurity)
    # 注入 401 自动刷新回调
    from app.miot.token_refresh import handle_token_expired
    miot_client.set_token_expired_callback(
        lambda: handle_token_expired(miauth)
    )


# R-17: 轨道1/轨道2 生命周期锁——配置接口与设备刷新循环并发启停时只允许一个生效
_monitor_lifecycle_lock = asyncio.Lock()


async def _start_media_watcher(devices: Optional[list[dict]] = None) -> None:
    """V-6: 独立启停轨道2（不再依附于 _start_monitor）

    关闭 media_watcher_enabled 时也会主动 stop 旧实例，避免"关了还在空转"。
    R-17: 与 _start_monitor/_stop_monitor 共用生命周期锁，防止并发启停泄漏实例。
    """
    async with _monitor_lifecycle_lock:
        await _start_media_watcher_locked(devices)


async def _start_media_watcher_locked(devices: Optional[list[dict]] = None) -> None:
    global media_watcher
    if media_watcher is not None:
        try:
            await media_watcher.stop()
        except Exception as e:
            logger.warning(f"[MediaWatcher] 停止旧实例失败: {e}")
        media_watcher = None
    if not miot_client:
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
            devices = await _get_device_list()
        except Exception as e:
            logger.warning(f"[MediaWatcher] 获取设备列表失败: {e}")
            devices = []
    watcher_interval = config.get("media_watcher_interval", 0.2)
    watcher = MediaWatcher(miot_client, monitor, watcher_interval)
    watcher.register_intercept_callback("voice", _on_native_playback_intercept)
    await watcher.start(devices or [])
    media_watcher = watcher
    logger.info(f"[MediaWatcher] 轨道2 已启动 (interval={watcher_interval}s, mode={watcher.get_status().get('native_guard_mode')})")


async def _stop_media_watcher() -> None:
    async with _monitor_lifecycle_lock:
        await _stop_media_watcher_locked()


async def _stop_media_watcher_locked() -> None:
    global media_watcher
    if media_watcher is not None:
        try:
            await media_watcher.stop()
        except Exception as e:
            logger.warning(f"[MediaWatcher] 停止失败: {e}")
        media_watcher = None
        logger.info("[MediaWatcher] 轨道2 已停止")


async def _stop_monitor() -> None:
    """V-6: 成对停止轨道1 + 轨道2"""
    async with _monitor_lifecycle_lock:
        await _stop_monitor_locked()


async def _stop_monitor_locked() -> None:
    global monitor
    await _stop_media_watcher_locked()
    if monitor is not None:
        try:
            await monitor.stop()
        except Exception as e:
            logger.warning(f"[Monitor] 停止失败: {e}")
        monitor = None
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
            if miot_client and config.get("conversation_monitor_enabled", True):
                devices = await _get_device_list(use_cache=False)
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
                    if monitor is not None:
                        monitor.update_devices(devices)
                    if media_watcher is not None:
                        media_watcher.update_devices(devices)
                    if monitor is None or not monitor.is_running:
                        logger.info("[Monitor] 检测到监控未运行，自动重启")
                        await _start_monitor()
                    elif media_watcher is None and config.get("media_watcher_enabled", True):
                        await _start_media_watcher(devices)
                else:
                    logger.info("[Monitor] 设备列表为空，%ds 后重试", min(backoff * 2, 300))
            elif config.get("conversation_monitor_enabled", True):
                healthy = True
            else:
                # R-4: 对话监控关闭时不再单独拉起轨道2（A③），并回收可能残留的实例，
                # 否则 ≤60s 内轨道2 会在 monitor=None 的情况下空转并对任何原生起播发 stop。
                if media_watcher is not None:
                    logger.info("[Monitor] 对话监控已关闭，回收轨道2实例")
                    await _stop_media_watcher()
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
        if play_state.playlist:
            await asyncio.to_thread(_persist_play_state_sync)


# V-9: 同一句话可能在多台设备上同时被识别（回声/AI 服务多设备同步）
_voice_dedup: dict[str, tuple[float, str]] = {}

# N-6: smart_resume 单例（多次打断只保留一个恢复任务，避免并发重播互相打断）
_smart_resume_task: Optional[asyncio.Task] = None


def _schedule_smart_resume(device_id: str) -> None:
    """N-6: 智能恢复任务单例化"""
    global _smart_resume_task
    if _smart_resume_task is not None and not _smart_resume_task.done():
        logger.info("[SmartResume] 已有恢复任务在运行，跳过重复创建")
        return
    try:
        _smart_resume_task = asyncio.create_task(_smart_resume_playback(device_id))
    except RuntimeError:
        pass


def _is_cross_device_duplicate(device_id: str, query: str, msg_ts: Optional[float] = None) -> bool:
    """V-9: 同一句语音在 3 秒内已在其它设备处理过则视为重复

    R-7: 去重时间取消息自身的 timestamp（说话时刻），而不是"处理时刻"。
    回调队列化后一条指令可能排队数秒，按处理时刻计时会让双设备都执行。
    """
    q = (query or "").strip()
    if not q:
        return False
    now = time.time()
    stamp = msg_ts if (isinstance(msg_ts, (int, float)) and msg_ts > 0) else now
    for k, (ts, _dev) in list(_voice_dedup.items()):
        if now - ts > 60:
            _voice_dedup.pop(k, None)
    prev = _voice_dedup.get(q)
    if prev and abs(stamp - prev[0]) <= 3.0 and prev[1] != device_id:
        return True
    # 保留更早（说话时刻）的时间戳，避免后处理的设备覆盖前一条
    if not prev or stamp <= prev[0] or prev[1] == device_id:
        _voice_dedup[q] = (stamp, device_id)
    return False


async def _start_monitor() -> None:
    async with _monitor_lifecycle_lock:
        await _start_monitor_locked()


async def _start_monitor_locked() -> None:
    global monitor
    if not miot_client:
        return
    if not config.get("conversation_monitor_enabled", True):
        await _stop_monitor_locked()
        return

    # H-3: 重复登录/重开监控时先停掉旧实例，避免旧循环继续以 0.2s 轮询已关闭的 client
    await _stop_media_watcher_locked()
    if monitor is not None:
        try:
            await monitor.stop()
        except Exception as e:
            logger.warning(f"[Monitor] 停止旧实例失败: {e}")
        monitor = None

    poll_interval = config.get("poll_interval", 0.2)
    monitor = ConversationMonitor(miot_client, poll_interval)

    # 注册日志回调
    async def log_callback(device_id: str, msg: dict) -> None:
        query = msg.get("query", "")
        answer = msg.get("answer", "")
        logger.info(f"[对话] device={device_id[:8]}... query=\"{query}\" answer=\"{answer}\"")

    monitor.register_callback("logger", log_callback)
    # 注册语音指令回调
    monitor.register_callback("voice", _on_voice_message)

    # 获取设备列表并启动（强制刷新，确保启动时拿到最新列表）
    devices = await _get_device_list(use_cache=False)
    if devices:
        logger.info(f"发现 {len(devices)} 个设备，启动对话监控 (poll_interval={poll_interval}s)")
        await monitor.start(devices)
        # 启动轨道2：媒体状态高频轮询（兜底机制）
        await _start_media_watcher_locked(devices)
    else:
        # V-11: 不再永久放弃——交给设备刷新任务重试，并记录错误供 /api/monitor/status 观测
        logger.warning("未发现设备，跳过对话监控（将由设备刷新任务自动重试）")
        monitor.set_last_error("启动时未发现设备")


_miot_init_lock = asyncio.Lock()

async def _check_miot() -> MinaHTTPClient:
    """检查并返回 miot_client"""
    if miot_client is not None:
        return miot_client
    async with _miot_init_lock:
        # 双重检查
        if miot_client is not None:
            return miot_client
        token = config.miot_token
        user_id = config.get("miot_user_id", "")
        if token and user_id:
            await _init_miot_client(user_id, token)
        else:
            raise ValueError("小米账号未配置，请先授权登录")
    assert miot_client is not None
    return miot_client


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
    global _device_list_cache, _device_list_cache_at
    now = time.time()
    if use_cache and _device_list_cache and (now - _device_list_cache_at) < _DEVICE_LIST_CACHE_TTL:
        return _device_list_cache
    client = await _check_miot()
    devices = await client.get_device_list()
    if devices:
        _device_list_cache = devices
        _device_list_cache_at = now
    return devices or []


def _restart_monitor_if_running() -> None:
    """如果监控在运行，重启它以应用新配置。

    L-12: 保留为配置热更新入口（/api/config 变更监控相关配置时调用），
    不再是无调用点的死代码。
    """
    if monitor is not None and monitor.is_running:
        logger.info("监控配置已更新，正在重启监控")
        asyncio.ensure_future(_do_restart_monitor())


async def _do_restart_monitor() -> None:
    global monitor
    # 持有 _miot_init_lock 重启：防止与 logout/_start_monitor 并发交错，
    # 出现刚重建的 monitor 被 logout 置 None 或重复创建 watcher
    async with _miot_init_lock:
        if monitor:
            await monitor.stop()
            monitor = None
        await _start_monitor()


# ===== 路由区内的辅助函数/常量（P2-10 迁移到 core） =====

def _redact_log_text(text: str) -> str:
    """日志脱敏：屏蔽 Cookie / token / ssecurity 等凭据值"""
    text = re.sub(r'(?i)(cookie["\']?\s*[:=]\s*)([^\s,;]{6,})', r'\1******', text)
    text = re.sub(r'(?i)((?:serviceToken|passToken|ssecurity|access_token)["\']?\s*[:=]\s*)([^\s,;&]{6,})', r'\1******', text)
    return text


# F11: 统计仪表板 — 整合库统计+下载统计+系统状态
_app_start_time: float = 0.0  # 在 lifespan 中设置


def _is_token_invalid_cached() -> bool:
    """缓存检查 token 是否失效"""
    try:
        from app.miot.token_refresh import is_token_invalid
        return is_token_invalid()
    except Exception:
        return False


def _songs_with_index(filepaths: list[str]) -> list[dict]:
    """把 filepath 列表映射为带 `_idx`（音乐库全量索引）的歌曲字典列表"""
    by_path: dict[str, tuple[int, dict]] = {}
    for i, s in enumerate(scanner.iter_songs()):
        by_path[s.get("filepath", "")] = (i, s)
    out = []
    for fp in filepaths:
        item = by_path.get(fp)
        if not item:
            continue
        idx, song = item
        song = dict(song)
        song["_idx"] = idx
        song["favorite"] = True
        out.append(song)
    return out


TRANSCODE_CACHE_DIR = Path("/data/musicnest_transcode")  # 持久化路径，避免容器重启丢失缓存
# 第二轮顺手修复：原注释吞掉了下面的赋值，导致清理函数走到这里时 NameError
TRANSCODE_CACHE_MAX_BYTES = 1024 * 1024 * 1024  # 1GB


_transcode_locks: dict[str, asyncio.Lock] = {}  # per-file 转码锁，防止并发转码同一文件


# 转码状态追踪: file_hash -> {"status": "transcoding"|"done"|"failed", "started_at": float, "completed_at": float, "filepath": str}
_transcode_status: dict[str, dict] = {}


# _transcode_status 的最大条目数，防止大曲库场景下无限增长（内存泄漏）
_TRANSCODE_STATUS_MAX = 500


async def _cleanup_transcode_cache() -> None:
    """清理转码缓存：总大小超过 1GB 时，按 mtime 升序删除最久未访问的文件。

    用 mtime 作为"最后访问时间"：缓存命中时 os.utime 更新 mtime，
    清理时按 mtime 升序（最老的先删）。
    """
    try:
        files = [(p, p.stat()) for p in TRANSCODE_CACHE_DIR.glob("*.mp3") if p.is_file()]
        total = sum(st.st_size for _, st in files)
        if total <= TRANSCODE_CACHE_MAX_BYTES:
            _cleanup_transcode_status_index()
            return
        # 按 mtime 升序（最久未访问的在前）
        files.sort(key=lambda x: x[1].st_mtime)
        removed = 0
        freed = 0
        for p, st in files:
            if total <= TRANSCODE_CACHE_MAX_BYTES:
                break
            size = st.st_size
            with contextlib.suppress(FileNotFoundError):
                p.unlink()
            total -= size
            freed += size
            removed += 1
            # 同步清理 _transcode_status 索引（文件名格式 {file_hash}_v2.mp3）
            file_hash = p.stem.removesuffix("_v2")
            with contextlib.suppress(KeyError):
                _transcode_status.pop(file_hash, None)
            _transcode_locks.pop(file_hash, None)
        if removed:
            logger.info(f"[Transcode] 缓存清理: 删除 {removed} 个文件, 释放 {freed // 1024 // 1024}MB, 当前 {total // 1024 // 1024}MB")
        _cleanup_transcode_status_index()
    except Exception as e:
        logger.warning(f"[Transcode] 缓存清理失败: {e}")


def _cleanup_transcode_status_index() -> None:
    """清理 _transcode_status 中已完成/失败的旧条目，防止字典无限增长。

    仅保留最近 _TRANSCODE_STATUS_MAX 条已完成记录，正在转码中的条目不清理。
    """
    if len(_transcode_status) <= _TRANSCODE_STATUS_MAX:
        return
    # 分离正在转码的和已完成的
    done_items = [(k, v) for k, v in _transcode_status.items() if v.get("status") != "transcoding"]
    # 已完成条目按 completed_at 升序，删除最老的
    done_items.sort(key=lambda x: x[1].get("completed_at", 0))
    remove_count = len(_transcode_status) - _TRANSCODE_STATUS_MAX
    for k, _ in done_items[:remove_count]:
        _transcode_status.pop(k, None)
        _transcode_locks.pop(k, None)


async def _ensure_transcode_cached(filepath: str) -> None:
    """确保转码缓存就绪：若未缓存则预转码整个文件并等待完成。

    使用 per-file asyncio.Lock 确保同一文件只转码一次，
    多个协程（play前预热、HTTP请求）可以并发等待同一文件的转码完成。

    原子写入：ffmpeg 输出到 xxx.mp3.tmp，完成后 rename 到 xxx.mp3。
    这样 xxx.mp3 存在就意味着转码完成，不会读到不完整的文件。
    """
    file_hash = hashlib.md5(filepath.encode()).hexdigest()[:16]
    TRANSCODE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    # 文件名含版本后缀 v2：v1 的缓存用错误ffmpeg参数（含封面图）生成，文件膨胀3倍
    # v2 加 -vn 跳过封面图，文件大小正确
    tmp_path = TRANSCODE_CACHE_DIR / f"{file_hash}_v2.mp3"
    tmp_part = TRANSCODE_CACHE_DIR / f"{file_hash}_v2.mp3.part"  # 转码中的临时文件

    # 快速路径：缓存命中（xxx.mp3 存在 = 转码完成，无需加锁）
    if os.path.isfile(tmp_path):
        with contextlib.suppress(OSError):
            os.utime(tmp_path, None)
        _transcode_status[file_hash] = {"status": "done", "filepath": filepath, "started_at": 0, "completed_at": os.path.getmtime(tmp_path)}
        logger.debug(f"[Transcode] 缓存命中: {tmp_path}")
        return

    # 加锁，确保同一文件只转码一次（其他协程等待）
    if file_hash not in _transcode_locks:
        _transcode_locks[file_hash] = asyncio.Lock()
    async with _transcode_locks[file_hash]:
        # 双重检查：可能其他协程已经转码完成
        if os.path.isfile(tmp_path):
            with contextlib.suppress(OSError):
                os.utime(tmp_path, None)
            _transcode_status[file_hash] = {"status": "done", "filepath": filepath, "started_at": 0, "completed_at": os.path.getmtime(tmp_path)}
            logger.debug(f"[Transcode] 缓存命中(锁内): {tmp_path}")
            return

        # 预转码整个文件并等待完成（写入 .part 文件，完成后 rename）
        logger.info(f"[Transcode] 预转码开始: {filepath}")
        _transcode_status[file_hash] = {"status": "transcoding", "filepath": filepath, "started_at": time.time(), "completed_at": 0}
        # 清理可能残留的 .part 文件
        with contextlib.suppress(FileNotFoundError):
            os.remove(tmp_part)
        # 先获取源文件时长（用于日志诊断和估算转码耗时）
        probe_proc = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", filepath,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        probe_stdout = b""
        try:
            probe_stdout, _ = await probe_proc.communicate()
        finally:
            if probe_proc.returncode is None:
                try:
                    probe_proc.kill()
                except ProcessLookupError:
                    pass
                await probe_proc.wait()
        src_duration = float(probe_stdout.decode().strip()) if probe_stdout.decode().strip() else 0
        if src_duration > 0:
            logger.info(f"[Transcode] 源文件时长: {src_duration:.1f}s, 预计 96k MP3 约 {int(src_duration * 96000 / 8)} 字节")
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-loglevel", "error", "-i", filepath,
            "-vn",  # 跳过视频流（FLAC封面图），否则封面图被编码进MP3导致文件膨胀3倍
            "-codec:a", "libmp3lame", "-b:a", "96k",
            "-ar", "44100", "-ac", "2",
            "-f", "mp3", str(tmp_part),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await proc.communicate()
        finally:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()
        if proc.returncode != 0:
            stderr_text = stderr.decode("utf-8", errors="replace")[-800:] if stderr else ""
            logger.warning(f"[Transcode] 预转码失败 code={proc.returncode} stderr={stderr_text}")
            with contextlib.suppress(FileNotFoundError):
                os.remove(tmp_part)
            prev = _transcode_status.get(file_hash, {})
            _transcode_status[file_hash] = {"status": "failed", "filepath": filepath, "started_at": prev.get("started_at", 0), "completed_at": time.time()}
            # R6-C2: 转码失败事件（前端/HA 可提示"这首歌放不了"）
            try:
                from app.events import emit
                emit("transcode_failed", filepath=filepath, code=proc.returncode,
                     error=stderr_text[:120])
            except Exception:
                pass
            return
        # 原子 rename：.part → .mp3（rename 后 xxx.mp3 才存在，保证读到的是完整文件）
        os.replace(tmp_part, tmp_path)
        actual_size = os.path.getsize(tmp_path)
        actual_br = int(actual_size * 8 / src_duration) if src_duration > 0 else 0
        logger.info(f"[Transcode] 预转码完成: {tmp_path} size={actual_size} duration={src_duration:.1f}s bitrate={actual_br}bps")
        if src_duration > 0 and actual_br > 120000:  # 实际比特率远超 96k
            logger.warning(f"[Transcode] ⚠️ 实际比特率 {actual_br}bps 远超目标 96000bps，检查 ffmpeg 参数")
        prev = _transcode_status.get(file_hash, {})
        _transcode_status[file_hash] = {"status": "done", "filepath": filepath, "started_at": prev.get("started_at", 0), "completed_at": time.time()}
        # 写入新缓存后清理超额（fire-and-forget）
        _create_background_task(_cleanup_transcode_cache(), "cleanup_transcode")


# 封面缓存清理节流时间戳（清理需 glob+stat 全部缓存文件，放线程执行并限频）
_last_cover_cleanup_at: float = 0.0

# 第二轮顺手修复：该常量此前只有引用没有定义（NameError 隐患）
_COVER_CACHE_MAX_BYTES = 512 * 1024 * 1024  # 512MB

# Q-4: 封面缓存目录与无效标记的过期时间（无封面曲目不再永久短路）
_COVER_CACHE_DIR = Path("/tmp/musicnest_cover")
_NOCOVER_TTL_SEC = 7 * 24 * 3600
# R5-07: 缓存签名版本。旧版本写入的 .meta 没有版本前缀，且对应 .nocover
# 是"ffmpeg 因 .part 扩展名失败"造成的误判；升级后必须整体丢弃一次。
_COVER_CACHE_VERSION = "v2"


def _purge_legacy_cover_markers(cache_dir: Path = None) -> int:
    """R5-07: 启动时清理旧版本留下的 .nocover/.meta（避免修复后仍 7 天不出图）

    只删除"签名不带当前版本前缀"的标记；jpg 缓存保留，命中后会重新校验签名。
    返回清理的标记数量。
    """
    directory = cache_dir or _COVER_CACHE_DIR
    if not directory.exists():
        return 0
    removed = 0
    prefix = f"{_COVER_CACHE_VERSION}:"
    try:
        for meta in directory.glob("*.meta"):
            try:
                fresh = meta.read_text(encoding="utf-8").strip().startswith(prefix)
            except OSError:
                fresh = False
            if fresh:
                continue
            with contextlib.suppress(OSError):
                meta.unlink(missing_ok=True)
            with contextlib.suppress(OSError):
                meta.with_suffix(".nocover").unlink(missing_ok=True)
            removed += 1
    except Exception:
        return removed
    if removed:
        logger.info(f"[Cover] 已清理 {removed} 条旧版本封面标记（升级后重建）")
    return removed


def _cover_cache_key(filepath: str) -> str:
    """封面缓存键：路径哈希（mtime/size 记录在同名 .meta，用于失效判断）"""
    return hashlib.md5((filepath or "").encode()).hexdigest()


def _invalidate_cover_cache(filepath: str) -> None:
    """Q-4: 删除某首歌的封面缓存（元数据写入/删除/重下后调用）

    缓存键是路径哈希，因此同名路径重下、内嵌封面更新后必须显式失效，
    否则会一直返回旧图或默认图。
    """
    key = _cover_cache_key(filepath)
    for suffix in (".jpg", ".nocover", ".meta"):
        with contextlib.suppress(OSError):
            (_COVER_CACHE_DIR / f"{key}{suffix}").unlink(missing_ok=True)


def _cleanup_cover_cache(cache_dir: Path) -> None:
    """清理封面缓存目录：总大小超过上限时按 mtime 升序删除最老的 jpg，
    并清理过期的 .nocover/.meta（Q-4：无封面标记不再无限增长）。"""
    try:
        now = time.time()
        files = [(p, p.stat()) for p in cache_dir.glob("*.jpg") if p.is_file()]
        total = sum(st.st_size for _, st in files)
        if total > _COVER_CACHE_MAX_BYTES:
            files.sort(key=lambda x: x[1].st_mtime)
            for p, st in files:
                if total <= _COVER_CACHE_MAX_BYTES:
                    break
                size = st.st_size
                with contextlib.suppress(FileNotFoundError):
                    p.unlink()
                total -= size
        # Q-4: .nocover 没有大小，按时间过期回收（每首无封面歌一个，长期会积累）
        for p in cache_dir.glob("*.nocover"):
            with contextlib.suppress(OSError):
                if now - p.stat().st_mtime > _NOCOVER_TTL_SEC:
                    p.unlink()
                    with contextlib.suppress(OSError):
                        p.with_suffix(".meta").unlink(missing_ok=True)
        # R5-01: 兜底清理异常退出遗留的临时文件（60s 前的 .jpg.part）
        for p in cache_dir.glob("*.jpg.part"):
            with contextlib.suppress(OSError):
                if now - p.stat().st_mtime > 60:
                    p.unlink()
    except Exception:
        pass


# N-1: 静态资源目录统一由 core 提供，禁止各 router 自行拼 __file__（拆分后会指向 app/routers/static）
STATIC_DIR = Path(__file__).parent / "static"
_DEFAULT_COVER_PATH = STATIC_DIR / "vinyl.svg"


def _default_cover_response() -> Response:
    """N-1/R3-05: 默认封面（无封面时统一返回 vinyl.svg）

    Q-4: 不再允许浏览器长缓存一天——补齐/替换封面后默认图必须能及时失效。
    """
    if _DEFAULT_COVER_PATH.is_file():
        return FileResponse(
            str(_DEFAULT_COVER_PATH),
            media_type="image/svg+xml",
            headers={"Cache-Control": "no-cache"},
        )
    return Response(status_code=404, headers={"Cache-Control": "no-store"})


def _serve_cover_from_dir(directory: Path) -> Response:
    """从目录查找 cover 图片并返回"""
    if not directory.exists() or not directory.is_dir():
        return _default_cover_response()
    for ext in (".jpg", ".jpeg", ".png", ".webp"):
        cover_path = directory / f"cover{ext}"
        if cover_path.exists():
            media_type_map = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}
            return FileResponse(str(cover_path), media_type=media_type_map.get(ext, "image/jpeg"))
    # No cover found, return default
    return _default_cover_response()


async def _fix_play_state_after_delete(deleted_filepath: Optional[str] = None) -> None:
    """歌曲删除后修复 play_state（防止 current_index 指向已删除的歌曲）

    加 _play_lock 防止与语音指令/API 端点并发修改 play_state 竞态。
    """
    async with _play_lock:
        if play_state.current_index is None:
            return
        if deleted_filepath:
            # 如果当前播放的歌曲正好是被删的那首，停止播放
            current = play_state.current_song()
            if current and current.get("filepath") == deleted_filepath:
                play_state.stop_playing()
                logger.info("[PlayState] 当前播放歌曲已被删除，已停止播放")
                return
        else:
            # 批量删除（歌手/专辑），检查当前歌曲是否还在扫描器中
            # 用 get_index_by_filepath 替代构建完整 filepath 集合，避免 O(n) 深拷贝
            current = play_state.current_song()
            if current:
                filepath = current.get("filepath", "")
                if filepath and scanner.get_index_by_filepath(filepath) is None:
                    play_state.stop_playing()
                    logger.info("[PlayState] 当前播放歌曲已被批量删除，已停止播放")


_AUDIO_EXTS = {".mp3", ".flac", ".wav", ".ogg", ".m4a", ".wma", ".aac"}


def _is_safe_path(path: str) -> bool:
    """校验路径是否在音乐库目录下，防止误删系统文件

    使用 Path.is_relative_to() 替代字符串前缀匹配，
    避免 /music_evil 这类前缀攻击绕过校验。
    """
    if not path:
        return False
    try:
        music_root = Path(config.get("music_path", "/music")).resolve()
        target = Path(path).resolve()
        # is_relative_to 在 Python 3.9+ 可用，正确判断父子目录关系
        return target.is_relative_to(music_root)
    except Exception:
        return False


def _has_audio_files(dirpath: str) -> bool:
    """检查目录下是否还有音频文件（递归检查子目录）"""
    if not dirpath or not os.path.isdir(dirpath):
        return False
    for root, dirs, files in os.walk(dirpath):
        for fname in files:
            if os.path.splitext(fname)[1].lower() in _AUDIO_EXTS:
                return True
    return False


async def _delete_song_by_filepath(filepath: str) -> dict:
    """按 filepath 删除单首歌曲（删文件+歌词），如果歌手目录无音频则删歌手目录"""
    if not filepath:
        return JSONResponse({"code": 1, "msg": "缺少 filepath"}, status_code=400)
    # 安全校验：filepath 必须在音乐库目录下（防止路径遍历攻击）
    if not _is_safe_path(filepath):
        logger.error(f"[API] 拒绝删除不安全路径: {filepath}")
        return JSONResponse({"code": 1, "msg": "非法路径"}, status_code=400)
    # 按 filepath 直接取歌曲（get_songs(limit=5000)[idx] 在库超 5000 首时越界，
    # 且 idx 在下方多个 await 点之间可能失效指向别的歌）
    song = scanner.get_song_by_filepath(filepath)
    if song is None:
        return JSONResponse({"code": 1, "msg": "歌曲不存在"}, status_code=404)
    artist_path = song.get("artist_path", "")
    lyrics_path = song.get("lyrics_path", "")
    try:
        # 删音频（NAS 上的删除是网络往返，放入线程避免阻塞事件循环）
        deleted_audio = await asyncio.to_thread(_remove_file_sync, filepath)
        # 删歌词（仅删除该歌曲对应的 .lrc，保留专辑封面图片）
        if lyrics_path and _is_safe_path(lyrics_path):
            await asyncio.to_thread(_remove_file_sync, lyrics_path)
        # 专辑目录若完全为空才删除空目录
        song_dir = os.path.dirname(filepath) if filepath else ""
        if song_dir and song_dir != artist_path:
            await asyncio.to_thread(_rmdir_if_empty_sync, song_dir)
        # 检查歌手目录是否还有音频（先校验路径安全性；os.walk 递归遍历放入线程）
        if artist_path and not _is_safe_path(artist_path):
            logger.error(f"[API] 拒绝删除不安全歌手路径: {artist_path}")
        elif artist_path and not await asyncio.to_thread(_has_audio_files, artist_path):
            import shutil
            await asyncio.to_thread(shutil.rmtree, artist_path, ignore_errors=True)
        if deleted_audio:
            # 按 filepath 删缓存条目（remove_song(idx) 的 idx 在 await 点之间可能失效）
            await asyncio.to_thread(scanner.remove_by_filepath, filepath)
            # Q-4: 删除歌曲后同步清理封面缓存，避免残留在 /tmp 且路径被复用
            _invalidate_cover_cache(filepath)
            await _fix_play_state_after_delete(filepath)
        logger.info(f"[API] 删除歌曲成功: {filepath}")
        return {"code": 0, "msg": "删除成功"}
    except Exception as e:
        logger.error(f"[API] 删除歌曲失败: {e}", exc_info=True)
        return JSONResponse({"code": 1, "msg": f"删除失败: {e}"}, status_code=500)


def _remove_file_sync(path: str) -> bool:
    """同步删除文件（存在才删），异常向上抛"""
    if path and os.path.isfile(path):
        os.remove(path)
        return True
    return False


def _batch_remove_files(filepaths: list[str]) -> int:
    """同步批量删除文件（存在才删，单个失败跳过），返回实际删除数量"""
    deleted = 0
    for fp in filepaths:
        try:
            if fp and os.path.isfile(fp):
                os.remove(fp)
                deleted += 1
        except OSError:
            pass
    return deleted


def _rmdir_if_empty_sync(dirpath: str) -> None:
    """同步删除空目录（不存在或非空则跳过）"""
    try:
        if dirpath and os.path.isdir(dirpath) and not os.listdir(dirpath):
            os.rmdir(dirpath)
    except OSError:
        pass


_ANCILLARY_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".lrc", ".txt", ".id3done"}


def _cleanup_dir_after_index_delete(dirpath: str) -> None:
    """M-9: 删除索引内歌曲后清理目录，但不 rmtree 整个目录。

    只删除封面/歌词/ID3 标记等附属文件，并自底向上删除空目录；
    目录里未入索引的新文件（例如刚下载完成、尚未 scan_new 的歌）会被保留，
    避免"删旧歌连带删掉新下载"的数据丢失。
    """
    if not dirpath or not os.path.isdir(dirpath):
        return
    if _has_audio_files(dirpath):
        return
    for root, dirs, files in os.walk(dirpath, topdown=False):
        for fname in files:
            if os.path.splitext(fname)[1].lower() in _ANCILLARY_EXTS:
                with contextlib.suppress(OSError):
                    os.remove(os.path.join(root, fname))
        for dname in dirs:
            _rmdir_if_empty_sync(os.path.join(root, dname))
        _rmdir_if_empty_sync(root)


_ALLOWED_AUDIO_EXTS = {".mp3", ".flac", ".m4a", ".wav", ".ogg", ".ape", ".wma", ".aac"}


def _apply_metadata_sync(src: str, metadata: dict, cover_path: str = "") -> bool:
    """用 ffmpeg 重写标签（-c copy 不重编码），成功后原子替换原文件"""
    import subprocess
    src_path = Path(src)
    tmp_path = src_path.with_name(f"{src_path.stem}.__meta_tmp{src_path.suffix}")
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(src_path)]
    if cover_path:
        cmd += ["-i", cover_path]
    for key, value in metadata.items():
        if value:
            cmd += ["-metadata", f"{key}={value}"]
    cmd += ["-map", "0:a"]
    if cover_path:
        cmd += ["-map", "1:v", "-c:v", "mjpeg", "-disposition:v", "attached_pic"]
    cmd += ["-c:a", "copy", str(tmp_path)]
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=180)
        if result.returncode != 0 or not tmp_path.exists() or tmp_path.stat().st_size == 0:
            logger.warning("[Metadata] ffmpeg 写入标签失败: %s", result.stderr[-300:])
            with contextlib.suppress(OSError):
                tmp_path.unlink()
            return False
        os.replace(tmp_path, src_path)
        return True
    except Exception as e:
        logger.warning(f"[Metadata] 写入标签异常: {e}")
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        return False


async def _get_target_device() -> Optional[str]:
    """获取播放目标设备（P2-2: 优先使用用户选择的设备，否则第一个在线且已勾选的设备）"""
    try:
        devices = await _get_device_list()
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
    if device_id in _hardware_cache:
        return _hardware_cache[device_id]
    try:
        devices = await _get_device_list()
        for d in devices:
            if d.get("deviceID", "") == device_id:
                hw = d.get("hardware", "")
                _hardware_cache[device_id] = hw
                return hw
        return ""
    except Exception:
        return ""


def _song_key(filepath: str) -> str:
    """N-4: 稳定的播放键（基于文件路径哈希），避免用曲库下标做 URL 导致切歌错位"""
    return song_key(filepath)


async def _play_with_verify(device_id: str, song_index: int, delay: float = 0.6) -> bool:
    """C⑤: 下发播放后短暂校验设备状态，被外部抢占时补发一次

    小爱原生播放可能在我们 stop 之后才真正起播，导致"命令成功但没声音"。
    这里按报告建议做 0.6s 状态校验 + 一次重试，仍失败则返回结果交给上层提示。
    """
    ok = await _play_on_device(device_id, song_index)
    if not ok or not miot_client:
        return ok
    await asyncio.sleep(delay)
    try:
        raw = await asyncio.wait_for(miot_client.get_player_status(device_id), timeout=3.0)
        info = _parse_player_info(raw)
    except Exception as e:
        logger.debug(f"[Player] 起播校验查询失败（忽略）: {e}")
        return ok
    if info.get("status") == 1:
        return True
    logger.warning(
        "[Player] 起播后 0.6s 状态校验为 %s，补发一次播放: index=%s device=%s",
        info.get("status"), song_index, device_id[:12],
    )
    return await _play_on_device(device_id, song_index)


async def _play_on_device(device_id: str, song_index: int) -> bool:
    """在指定设备上播放指定索引的歌曲，自动根据设备型号选择 API 和转码"""
    try:
        client = await _check_miot()
        selections: dict = config.get("device_selections", {})
        if not selections.get(device_id, False):
            logger.warning(f"[Player] 设备未勾选: {device_id[:12]}...")
            return False
        # H-1: localhost 在容器内指向容器自身，音箱无法拉流，直接给出明确错误
        server_host = _ensure_server_host()
        if not server_host or "localhost" in server_host or "127.0.0.1" in server_host:
            logger.error(
                "[Player] server_host 仍为 localhost，音箱无法拉取音频；"
                "请在「系统设置 → 服务地址」填写 NAS 的局域网地址"
            )
            return False

        # 通过 filepath 找到正确的 scanner 索引（解决子集播放索引错位）
        # 优先用传入的 song_index 从 playlist 取歌（current_index 可能已被并发修改）
        if 0 <= song_index < len(play_state.playlist):
            song = play_state.playlist[song_index]
        else:
            song = play_state.current_song()
        if not song:
            logger.warning("[Player] 当前无歌曲")
            return False
        filepath = song.get("filepath", "")
        hardware = await _get_device_hardware(device_id)
        auto_api = config.get("auto_music_api", True)
        use_music_api = auto_api and needs_music_api(hardware)

        # M-1: 在线歌曲（http URL）走代理播放，不能回落到本地数字索引
        if filepath.startswith(("http://", "https://")):
            url_hash = hashlib.md5(filepath.encode()).hexdigest()[:16]
            _online_urls[url_hash] = (filepath, time.time())
            _online_urls.move_to_end(url_hash)
            if len(_online_urls) > 5000:
                _online_urls.popitem(last=False)
            url = f"{server_host}/api/music/proxy/{url_hash}"
            logger.info(f"[Player] 在线歌曲经代理播放: index={song_index} url={url}")
            client.mark_own_play(device_id, song.get("title"), song.get("duration"))
            if use_music_api:
                ok = await client.play_music_url(device_id, url)
            else:
                ok = await client.play_url(device_id, url)
            if ok:
                play_state._play_start_time = time.monotonic()
                play_state._pause_elapsed = 0.0
                # M-2: 切歌后无条件重置时长（取不到时置 0，进度/seek 走"未知时长"分支）
                play_state.duration = int(song.get("duration") or 0)
                # B2: 记录设备/来源/时长（播放历史上限 2000 条）
                _create_background_task(
                    record_play_history(
                        filepath, device_id=device_id,
                        source=str(song.get("source") or "online"),
                        duration=int(song.get("duration") or 0),
                    ),
                    "play_history",
                )
            return ok

        real_index = scanner.get_index_by_filepath(filepath)
        if real_index is None:
            logger.warning(f"[Player] 歌曲 filepath 不在扫描器中: {filepath[-60:]}")
            # 不再回落到 song_index（会播放错误歌曲），直接失败并提示
            return False

        # 根据型号决定是否转码
        needs_mp3_flag = needs_mp3(hardware)
        transcode_suffix = "?transcode=1" if needs_mp3_flag else ""
        url = f"{server_host}/api/music/play/key/{_song_key(filepath)}{transcode_suffix}"
        logger.info(f"[Player] 构造播放URL: server_host={server_host} song_index={song_index} "
                     f"real_index={real_index} filepath={filepath[-40:]} "
                     f"hardware={hardware!r} needs_mp3={needs_mp3_flag} url={url}")

        # 预转码：fire-and-forget 启动转码（不阻塞 play 命令）
        # 原因：若 await 转码完成（5-8秒），这期间空窗期小爱版会插进来。
        # 改为：立即 play 抢占通道（REPLACE_ALL），后台并行启动转码。
        # 音箱请求 URL 时，HTTP 端点会 await _ensure_transcode_cached 等待转码完成（per-file 锁复用），
        # 确保 FileResponse 返回完整文件（不会 416）。
        if needs_mp3_flag and not filepath.lower().endswith('.mp3'):
            _create_background_task(_ensure_transcode_cached(filepath), "pretranscode")

        # 自动选择播放 API：auto_music_api 开关 + 型号能力（needs_music_api 当前恒 True，保留作扩展点）
        logger.info(f"[Player] device={device_id[:12]}... hardware={hardware!r} "
                    f"transcode={'yes' if transcode_suffix else 'no'} "
                    f"api={'play_music_url' if use_music_api else 'play_url'}")

        if use_music_api:
            # mark_own_play：告诉 MediaWatcher 这是 musicnest 自己触发的播放，避免误拦截
            # 同时记录下发曲目指纹（B 档：内容不一致时轨道2 仍按原生处理）
            client.mark_own_play(device_id, song.get("title"), song.get("duration"))
            ok = await client.play_music_url(device_id, url)
        else:
            client.mark_own_play(device_id, song.get("title"), song.get("duration"))
            ok = await client.play_url(device_id, url)

        if ok:
            logger.info(f"[Player] UBus 播放命令发送成功: index={song_index} device={device_id[:12]}...")
            play_state._play_start_time = time.monotonic()
            play_state._pause_elapsed = 0.0  # 切歌后重置暂停偏移，避免恢复时回退到旧位置
            # M-2: 切歌时无条件重置时长；取不到时长置 0（前端显示 --:--，seek 拒绝）
            play_state.duration = int(song.get("duration") or 0)
            # R5-A8: 播放开始事件（供 Webhook/SSE/HA 使用，内部非阻塞）
            try:
                from app.events import emit
                emit("play", device_id=device_id, title=song.get("title", ""),
                     artist=song.get("artist", ""), index=song_index)
            except Exception:
                pass
            _create_background_task(
                record_play_history(
                    filepath, device_id=device_id,
                    source=str(song.get("source") or "local"),
                    duration=int(song.get("duration") or 0),
                ),
                "play_history",
            )
        else:
            logger.error(f"[Player] UBus 播放命令返回失败: index={song_index} device={device_id[:12]}...")
        return ok
    except Exception as e:
        logger.error(f"[Player] 播放异常: {e}", exc_info=True)
        return False


def _parse_player_info(raw: dict) -> dict:
    """解析 UBus player_get_play_status 响应。

    响应格式: {"code":0, "data":{"info":'{"status":1,"play_song_detail":{"position":12000,"duration":240000,"name":"歌名"}}'}}

    R-10: 与轨道2（MediaWatcher._parse_status_detail）对齐，兼容
        {"status": 1} / {"status": "1"} / {"status": true} / {"status": {"value": 1}}
        以及 data.info 直接是 dict 的形态。

    Returns:
        {"status": int, "position": int(秒), "duration": int(秒), "name": str}
        status: 1=播放中, 0=空闲/暂停; 解析失败返回 {"status": -1, ...}
    """
    result = {"status": -1, "position": 0, "duration": 0, "name": ""}
    if not isinstance(raw, dict):
        return result
    data = raw.get("data")
    info = data.get("info") if isinstance(data, dict) else None
    if info is None:
        info = raw.get("info")
    parsed = info
    if isinstance(info, str):
        try:
            parsed = json.loads(info)
        except (json.JSONDecodeError, TypeError, ValueError):
            return result
    if not isinstance(parsed, dict):
        return result

    status_raw = parsed.get("status")
    if isinstance(status_raw, dict):
        status_raw = status_raw.get("value")
    if isinstance(status_raw, bool):
        result["status"] = int(status_raw)
    elif isinstance(status_raw, (int, float)):
        result["status"] = int(status_raw)
    elif isinstance(status_raw, str) and status_raw.strip().lstrip("+-").isdigit():
        result["status"] = int(status_raw.strip())

    detail = parsed.get("play_song_detail")
    if isinstance(detail, dict):
        try:
            result["position"] = int(detail.get("position", 0)) // 1000  # ms → s
            result["duration"] = int(detail.get("duration", 0)) // 1000
        except (TypeError, ValueError):
            pass
        result["name"] = str(detail.get("name", "") or detail.get("title", ""))
    return result


# R6-A7: 脱敏 / 禁写 / 忽略 / 范围 / 枚举表统一由 app.config.CONFIG_SCHEMA 派生
# （见文件头 import），core 不再维护副本，避免新增配置键时多张表漏改。
# 唯一保留在本地的：Cookie 脱敏哨兵（POST 语义，不属于 schema 元数据）
_COOKIE_SENTINEL = "******"


def _redact_config(data: dict) -> dict:
    """脱敏配置：凭据类字段置空，防止未授权 GET 一次性拿到全部账号凭据

    S-2：附带 netease_cookie_set 标志，前端据此显示"已配置"而不是把空值当真实值回写。
    """
    out = dict(data)
    for k in _REDACTED_CONFIG_KEYS:
        if k in out:
            out[k] = ""
    netease = out.get("netease")
    cookie_set = False
    if isinstance(netease, dict):
        cookie_set = bool(netease.get("cookie"))
        out["netease"] = {**netease, "cookie": ""}
    out["netease_cookie_set"] = cookie_set
    # R6-02: webhook 密钥同样只回传"是否已配置"，前端据此显示占位符
    out["webhook_secret_set"] = bool(data.get("webhook_secret"))
    return out


def _config_type_ok(default_val, value) -> bool:
    """按默认配置的类型判断写入值是否合法（bool 与 int 严格区分）"""
    if isinstance(default_val, bool):
        return isinstance(value, bool)
    if isinstance(default_val, (int, float)):
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if isinstance(default_val, str):
        return isinstance(value, str)
    if isinstance(default_val, list):
        return isinstance(value, list)
    if isinstance(default_val, dict):
        return isinstance(value, dict)
    return True


def _validate_config_updates(body: dict) -> None:
    """S-3/R6-A7：按 CONFIG_SCHEMA 派生的默认值与元数据递归校验，不合法直接 400

    范围（range）、枚举（enum）、webhook_url 特殊校验都读 schema，不再在这里写死。
    """
    for key, value in body.items():
        if key in _CONFIG_IGNORED_KEYS:
            continue
        default_val = DEFAULT_CONFIG.get(key, None)
        if key not in DEFAULT_CONFIG:
            raise HTTPException(status_code=400, detail=f"未知配置键: {key}")
        if not _config_type_ok(default_val, value):
            raise HTTPException(status_code=400, detail=f"配置键 {key} 类型错误")
        if isinstance(default_val, dict) and isinstance(value, dict):
            for sub_key, sub_val in value.items():
                sub_default = default_val.get(sub_key, None)
                if sub_key not in default_val:
                    raise HTTPException(
                        status_code=400, detail=f"未知配置键: {key}.{sub_key}"
                    )
                if not _config_type_ok(sub_default, sub_val):
                    raise HTTPException(
                        status_code=400, detail=f"配置键 {key}.{sub_key} 类型错误"
                    )
                full_key = f"{key}.{sub_key}"
                rng = _CONFIG_NUM_RANGES.get(full_key)
                if rng and isinstance(sub_val, (int, float)):
                    if not (rng[0] <= sub_val <= rng[1]):
                        raise HTTPException(
                            status_code=400,
                            detail=f"{full_key} 取值需在 {rng[0]}-{rng[1]} 之间",
                        )
                allowed = _CONFIG_ENUM_VALUES.get(full_key)
                if allowed and sub_val not in allowed:
                    raise HTTPException(
                        status_code=400,
                        detail=f"{full_key} 取值需为 {'/'.join(allowed)}",
                    )
        rng = _CONFIG_NUM_RANGES.get(key)
        if rng and isinstance(value, (int, float)):
            if not (rng[0] <= value <= rng[1]):
                raise HTTPException(
                    status_code=400, detail=f"{key} 取值需在 {rng[0]}-{rng[1]} 之间"
                )
        allowed = _CONFIG_ENUM_VALUES.get(key)
        if allowed and value not in allowed:
            raise HTTPException(
                status_code=400, detail=f"{key} 取值需为 {'/'.join(allowed)}"
            )
        # A9/C2: Webhook URL 必须 http(s) 且不能指向 link-local/云元数据
        if _CONFIG_VALIDATORS.get(key) == "webhook_url" and value:
            from app.events import validate_webhook_url
            if not validate_webhook_url(str(value)):
                raise HTTPException(
                    status_code=400,
                    detail="webhook_url 必须是 http/https 地址，且不能指向 link-local/元数据地址",
                )


def _merge_config_updates(current: dict, updates: dict) -> dict:
    """递归合并配置（dict 子键合并而非整体覆盖），避免遗漏字段被清空"""
    merged = copy.deepcopy(current)
    for key, value in updates.items():
        if isinstance(merged.get(key), dict) and isinstance(value, dict):
            merged[key] = _merge_config_updates(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def _validate_music_path(raw) -> str:
    """S-4：music_path 只允许落在预置挂载点（/music 或 MUSIC_MOUNT）内"""
    mp = str(raw or "").strip()
    if not mp:
        raise HTTPException(status_code=400, detail="music_path 不能为空")
    real = Path(os.path.realpath(mp))
    allowed_roots = []
    for r in (os.environ.get("MUSIC_PATH", "/music"), "/music"):
        try:
            allowed_roots.append(Path(os.path.realpath(r)))
        except Exception:
            continue
    if not allowed_roots:
        raise HTTPException(status_code=400, detail="music_path 挂载点不可用")
    if not any(real == root or real.is_relative_to(root) for root in allowed_roots):
        raise HTTPException(
            status_code=400,
            detail="music_path 必须位于预置挂载点内（/music 或 MUSIC_PATH 指定的目录）",
        )
    if not real.is_dir():
        raise HTTPException(status_code=400, detail=f"music_path 不存在或不是目录: {mp}")
    return str(real)


# H-2: 允许的指令类型（来自 VoiceEngine 优先级表）与参数取值
# A4: 语音指令类型注册表（label/param 元数据）——校验白名单、/api/voice/types、
# 前端下拉都从这里派生，新增类型只改这一处 + 执行链一个分支
VOICE_TYPE_META: dict[str, dict] = {
    "play_song": {"label": "播放歌曲", "params": []},
    "play_playlist": {"label": "播放歌单", "params": []},
    "set_play_mode": {"label": "设置播放模式", "params": ["random", "single", "loop", "order"]},
    "set_volume": {"label": "设置音量", "params": ["absolute", "up", "down"]},
    "next": {"label": "下一首", "params": []},
    "previous": {"label": "上一首", "params": []},
    "stop": {"label": "停止播放", "params": []},
    "download_current": {"label": "下载当前歌曲", "params": []},
    "download": {"label": "下载指定歌曲", "params": []},
    "create_alarm": {"label": "设置闹钟", "params": []},
    "sleep_timer": {"label": "睡眠定时(正则)", "params": []},
    "sleep_timer_end_song": {"label": "播完这首歌停(正则)", "params": ["end_of_song"]},
    "sleep_timer_end_album": {"label": "播完专辑停(正则)", "params": ["end_of_album"]},
    "cancel_timer": {"label": "取消定时(正则)", "params": []},
    "query_current_song": {"label": "查询当前歌曲(正则)", "params": []},
    "seek_forward": {"label": "快进(正则)", "params": []},
    "seek_backward": {"label": "后退(正则)", "params": []},
    "seek_start": {"label": "回到开头(正则)", "params": []},
    "play_artist": {"label": "按歌手播放(正则)", "params": []},
    "play_album": {"label": "按专辑播放(正则)", "params": []},
    "play_style": {"label": "按年代/风格播放(正则)", "params": []},
    "play_favorite": {"label": "播放我喜欢的", "params": []},
    "play_recent": {"label": "播放最近播放", "params": []},
}

_KNOWN_VOICE_TYPES = set(VOICE_TYPE_META)


_VOICE_MODE_PARAMS = {"random", "single", "loop", "order"}


_VOICE_VOLUME_PARAMS = {"absolute", "up", "down"}


def _validate_voice_command_payload(body: dict, *, partial: bool = False) -> None:
    """H-2：校验语音指令配置，非法直接 400，避免 null/字符串 keywords 打挂整条链路"""
    cmd_type = body.get("type", None)
    if cmd_type is not None or not partial:
        if cmd_type not in _KNOWN_VOICE_TYPES:
            raise HTTPException(status_code=400, detail=f"未知的指令类型: {cmd_type}")

    if "keywords" in body or not partial:
        keywords = body.get("keywords", None)
        if not isinstance(keywords, list):
            raise HTTPException(status_code=400, detail="keywords 必须是字符串数组")
        if not keywords:
            raise HTTPException(status_code=400, detail="keywords 不能为空")
        if not all(isinstance(k, str) and k.strip() for k in keywords):
            raise HTTPException(status_code=400, detail="keywords 必须是非空字符串数组")

    if "enabled" in body or not partial:
        if not isinstance(body.get("enabled", True), bool):
            raise HTTPException(status_code=400, detail="enabled 必须是布尔值")

    param = body.get("param", None)
    effective_type = cmd_type
    if param is not None:
        if not isinstance(param, str):
            raise HTTPException(status_code=400, detail="param 必须是字符串")
        if effective_type == "set_play_mode" and param not in _VOICE_MODE_PARAMS:
            raise HTTPException(status_code=400, detail=f"set_play_mode 的 param 非法: {param}")
        if effective_type == "set_volume" and param not in _VOICE_VOLUME_PARAMS:
            raise HTTPException(status_code=400, detail=f"set_volume 的 param 非法: {param}")


def _find_playlist_sync_index(source: str, pl_id: str) -> int:
    """M-11: 用 source+id 定位监听歌单，避免数组下标在列表变动后偏移"""
    playlists = config.get("playlist_sync", [])
    for i, pl in enumerate(playlists):
        if str(pl.get("source", "")) == source and str(pl.get("id", "")) == str(pl_id):
            return i
    return -1
