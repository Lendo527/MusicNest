"""musicnest - FastAPI 应用入口"""

import asyncio
import contextlib
import copy
import hashlib
import json
import logging
import os
import random
import re
import subprocess
import time
import uuid
from datetime import datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

import jinja2
import yaml
from jinja2 import Environment, FileSystemLoader

import httpx

templates_dir = Path(__file__).parent / "templates"
_jinja_env = Environment(loader=FileSystemLoader(str(templates_dir)), autoescape=True)


def _render_template(name: str, request: Request) -> HTMLResponse:
    template = _jinja_env.get_template(name)
    html = template.render({"request": request})
    return HTMLResponse(html)


from app.config import DEFAULT_CONFIG, config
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
from app.music.scanner import MusicScanner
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
)
from app.download.worker import download_worker, playlist_sync_worker, RUNNING as _DOWNLOAD_WORKER_RUNNING, stop_worker, set_scanner_ref

logging.getLogger().setLevel(logging.INFO)
# 压制 httpx 的 HTTP Request 日志
logging.getLogger("httpx").setLevel(logging.WARNING)

logger = logging.getLogger("musicnest")

# ===== 调试日志 =====
_DEBUG_LOG_PATH = "/data/debug.log"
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
        fh = logging.FileHandler(_DEBUG_LOG_PATH, mode="a", encoding="utf-8")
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

app = FastAPI(title="MusicNest", version=__version__)

# 静态文件（默认封面等）
_static_dir = os.path.join(os.path.dirname(__file__), "static")
if os.path.isdir(_static_dir):
    app.mount("/static", StaticFiles(directory=_static_dir), name="static")


# ===== 全局异常处理（确保未捕获异常也输出到 debug.log） =====

@app.exception_handler(Exception)
async def _global_exception_handler(request: Request, exc: Exception):
    """捕获所有未处理的异常，记录到 debug.log 并返回 500"""
    logger.error(f"[Unhandled] {request.method} {request.url.path} 异常: {exc}", exc_info=True)
    return JSONResponse(
        status_code=500,
        content={"code": 1, "msg": "服务器内部错误"},  # 不返回 exc 详情
    )


@app.middleware("http")
async def _log_http_errors(request: Request, call_next):
    """记录所有 5xx 响应到 debug.log，便于排查 web 端报错"""
    try:
        response = await call_next(request)
    except Exception as exc:
        # call_next 抛出的异常（已被 exception_handler 捕获的不会到这里，这里兜底）
        logger.error(f"[HTTP] {request.method} {request.url.path} 中间件异常: {exc}", exc_info=True)
        raise
    if response.status_code >= 500:
        logger.error(f"[HTTP] {request.method} {request.url.path} → {response.status_code}")
    return response


# ===== 播放状态（全局） =====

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

    def current_song(self) -> Optional[dict]:
        if self.current_index is not None and 0 <= self.current_index < len(self.playlist):
            return self.playlist[self.current_index]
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

    def get_state_dict(self) -> dict:
        song = self.current_song()
        return {
            "current_index": self.current_index,
            "song": song,
            "playlist_length": len(self.playlist),
            "playlist": self.playlist,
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


def _is_allowed_device_play_url(url: str) -> bool:
    """L-8: /api/device/play 下发给音箱的 URL 白名单。

    仅允许两类：本服务自身的 /api/music/ 流地址（服务地址由 server_host 决定），
    或已知音源 CDN 的公网地址；防止把音箱当跳板去拉内网/任意地址。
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
                await client.stop_all_media(play_state.device_id)
                async with _play_lock:
                    play_state.stop_playing()
                logger.info(f"[Timer] 睡眠定时结束，已停止所有媒体播放")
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
        logger.warning(f"[Timer] 智能定时器启动时无播放歌曲，取消")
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
                logger.info(f"[Timer] 智能定时器: 播放已停止")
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
            await client.stop_all_media(play_state.device_id)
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


@contextlib.asynccontextmanager
async def _suppress_native(device_id: str):
    """持续压制小爱版异步启动的上下文管理器。

    问题：小爱收到"播放XX"后，stop_all_media 停掉 TTS，但网易云试听版会异步启动，
    单次 stop 停不掉这个异步启动。搜索期间（1-2秒）小爱版会播放。
    更严重的是：搜索完成后到 play_music_url 发送之间还有 3-5 秒空窗期
    （URL处理、等待stop_task、获取hardware），小爱版会在此期间异步启动。

    方案：压制循环覆盖"搜索 + URL处理 + 等待stop + 获取hardware"整个流程，
    每0.3秒 fire-and-forget 一次轻量 stop。调用方在 with 块内完成搜索和处理，
    退出 with 块后再发送 play_music_url（此时所有 stop 已完成，不会取消 play）。

    注意：无条件发 stop（不查状态），因为 status=0→1 的过渡期不发 stop 会导致
    小爱版短暂出声。用户明确要求"不接受任何出声风险"，因此放弃 O1 的智能压制优化。

    用法:
        async with _suppress_native(device_id):
            result = await search(...)
            # URL处理、等待stop_task、获取hardware...
        # 退出 with 块后压制停止、所有 stop 已完成，现在发送 play_music_url
        await miot_client.play_music_url(device_id, proxied_url)
    """
    client = await _check_miot()
    if not client:
        yield
        return

    # 轻量 stop：只发1个 stop UBus 请求（不是 stop_all_media 的6个），
    # 避免每0.3秒×6个请求=每秒20个UBus请求导致请求积压
    async def _light_stop():
        try:
            await asyncio.wait_for(
                client._ubus_request(
                    device_id, "player_play_operation", "mediaplayer",
                    {"action": "stop", "media": "1"}
                ),
                timeout=2.0,
            )
        except Exception:
            pass  # fire-and-forget，忽略超时和错误

    # 收集所有 stop 任务，确保 finally 中全部 await 完成，避免孤儿任务在 play 之后到达
    all_stop_tasks: list = [asyncio.create_task(_light_stop())]

    async def _suppress_loop():
        while True:
            all_stop_tasks.append(asyncio.create_task(_light_stop()))
            await asyncio.sleep(0.3)

    suppress_task = asyncio.create_task(_suppress_loop())
    try:
        yield
    finally:
        # 停止压制循环
        await _safe_cancel(suppress_task)
        # 快速清理 stop 任务：等待已完成的，取消未完成的
        # 不等2秒timeout，避免延迟 play_music_url
        if all_stop_tasks:
            done, pending = await asyncio.wait(all_stop_tasks, timeout=2.0)
            for t in pending:
                await _safe_cancel(t)


async def _alarm_loop(alarm_id: str, hour: int, minute: int, days: list[int], song_index: Optional[int] = None):
    """闹钟循环，每天指定时间触发"""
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

                if song_index is not None:
                    # 确保 playlist 有歌曲（防止启动后未播放过任何歌曲）
                    # playlist 加载+校验+播放全部在锁内，避免 check-then-act 竞态
                    async with _play_lock:
                        if not play_state.playlist:
                            play_state.playlist = scanner.get_songs(limit=500)
                        if not play_state.playlist:
                            logger.warning(f"[Alarm] 闹钟 id={alarm_id} 曲库为空，无法播放")
                            continue
                        # 校验 song_index 边界（曲库变化后可能失效）
                        if song_index < 0 or song_index >= len(play_state.playlist):
                            logger.warning(f"[Alarm] 闹钟 id={alarm_id} song_index={song_index} 越界(playlist={len(play_state.playlist)})，改用第一首")
                            song_index = 0
                        # 必须设置 current_index，否则 _play_on_device 内部 current_song() 用旧索引
                        play_state.current_index = song_index
                        ok = await _play_on_device(alarm_device_id, song_index)
                        play_state.is_playing = ok
                        if ok:
                            play_state.device_id = alarm_device_id  # 播放成功后才写回
                            logger.info(f"[Alarm] 闹钟触发: id={alarm_id} 播放歌曲 index={song_index}")
                        else:
                            logger.warning(f"[Alarm] 闹钟 id={alarm_id} 播放失败")
                else:
                    # 播放第一首可用歌曲
                    songs = scanner.get_songs(limit=1)
                    if songs:
                        async with _play_lock:
                            play_state.playlist = scanner.get_songs(limit=500)
                            play_state.current_index = 0
                            ok = await _play_on_device(alarm_device_id, 0)
                            play_state.is_playing = ok
                            if ok:
                                play_state.device_id = alarm_device_id  # 播放成功后才写回
                            logger.info(f"[Alarm] 闹钟触发: id={alarm_id} 播放默认歌单")
                    else:
                        logger.warning(f"[Alarm] 闹钟 id={alarm_id} 曲库为空，无法播放")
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
        task = asyncio.create_task(_alarm_loop(aid, hour, minute, days, song_index))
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
            # 确保 play_song 包含 "播放" 关键词
            for cmd in commands:
                if cmd.type == "play_song" and "播放" not in cmd.keywords:
                    cmd.keywords.append("播放")
                    logger.info("[VoiceCmd] 已补全 play_song 关键词: 添加\"播放\"")
            # 版本升级：自动补充旧配置中缺失的新增指令 type（不恢复用户主动删除的旧 type）
            existing_types = {cmd.type for cmd in commands}
            added = []
            for default_cmd in _default_commands():
                if default_cmd.type not in existing_types:
                    commands.append(default_cmd)
                    added.append(default_cmd.type)
                    logger.info(f"[VoiceCmd] 自动补充新增指令: type={default_cmd.type}")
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
    """把当前指令序列化到配置"""
    return [
        {
            "type": cmd.type,
            "keywords": cmd.keywords,
            "param": cmd.param,
            "enabled": cmd.enabled,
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


async def _play_online_song(
    device_id: str,
    keyword: str,
    stop_task: Optional["asyncio.Task"] = None,
    mark_query_handled: bool = False,
    original_query: str = "",
) -> tuple[bool, Optional[dict], Optional[dict]]:
    """在线搜索并播放歌曲（须在 _suppress_native 上下文内调用）

    统一 play_song / set_play_mode 两个分支的在线播放逻辑：
    并行获取 hardware + 搜索 → 校验 URL → 代理 URL → 等待 stop → mark_own_play → play_music_url

    Args:
        device_id: 目标设备 ID
        keyword: 搜索关键词
        stop_task: 可选的 stop_all_media 后台任务，在 play 前等待其完成
        mark_query_handled: 是否在 play 前调用 monitor.mark_query_handled
        original_query: 原始用户语音文本，用于 mark_query_handled 精确匹配；
                        留空时退回到 keyword（仅用于无原始 query 的场景）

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
    miot_client.mark_own_play(device_id)
    # 提前 mark_query_handled：避免 play 执行期间 MediaWatcher 反查到未处理 query 重复触发
    # 必须传原始用户语音文本（如"放一首周杰伦的晴天"），而非搜索词（如"晴天"），
    # 因为 monitor 用精确字符串匹配 message_buffer 中的原始 query
    if mark_query_handled and monitor:
        monitor.mark_query_handled(device_id, original_query or keyword)

    # play_music_url 在压制循环内执行：
    # 压制循环持续发 stop 防止小爱版启动，直到 play_music_url 响应后停止
    if needs_music_api(hardware):
        ok = await miot_client.play_music_url(device_id, proxied_url)
    else:
        ok = await miot_client.play_url(device_id, proxied_url)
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
    """把给定歌曲列表设为当前播放队列并在设备上起播"""
    if not songs:
        return False
    start_index = max(0, min(start_index, len(songs) - 1))
    async with _play_lock:
        play_state.playlist = list(songs)
        play_state.current_index = start_index
        play_state.device_id = device_id
        ok = await _play_on_device(device_id, start_index)
        if ok:
            play_state.is_playing = True
            play_state._play_start_time = time.monotonic()
    return ok


async def _on_voice_message(device_id: str, msg: dict, _claimed: bool = False) -> None:
    """语音消息回调：VoiceEngine 匹配 → 执行播放控制 + 睡眠定时/闹钟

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

    # 去重：原子认领。双轨道（对话监控/媒体拦截）并发到达同一 query 时
    # 只有先到者认领成功，消除"检查→数秒处理→标记"窗口内另一轨道重复执行
    # （重复执行曾导致重复创建闹钟/孤儿睡眠定时器/播放互相打断）
    # M-6: 认领窗口与 MESSAGE_TTL_SEC(30s) 对齐。窗口过小时，上一条指令处理耗时
    # 较长（在线搜索 10s+）会让紧随其后的新指令因时间戳超窗被静默丢弃。
    if not _claimed and monitor and not monitor.try_claim_query(device_id, query, within_sec=30.0):
        logger.debug(f"[VoiceCmd] query 已被处理，跳过: device={device_id[:12]}... query={query[:40]!r}")
        return

    # === 睡眠定时 / 闹钟 指令（正则匹配，优先级高于通用语音引擎） ===
    # 各指令可通过前端管理界面禁用（_is_voice_cmd_enabled 检查 voice_engine.commands 中对应 type）
    if _is_voice_cmd_enabled("sleep_timer"):
        timer_minutes = _parse_timer_minutes(query)
        if timer_minutes is not None:
            # "X分钟后停止播放" / "X分钟停止" / "定时X分钟"
            global _sleep_timer_task, _sleep_timer_mode, _sleep_timer_remaining
            if _sleep_timer_task:
                await _safe_cancel(_sleep_timer_task)
            _sleep_timer_mode = "duration"
            _sleep_timer_task = asyncio.create_task(_sleep_timer(timer_minutes))
            logger.info(f"[VoiceCmd] 睡眠定时: {timer_minutes} 分钟")
            return

    # F5: 智能睡眠定时 — "播完这首就停" / "播完当前专辑就停"
    if _is_voice_cmd_enabled("sleep_timer_end_song") and re.search(r'播完.{0,4}(这首|这首歌|当前.{0,2}歌).{0,4}(停|停止|关闭|结束)', query):
        if _sleep_timer_task:
            await _safe_cancel(_sleep_timer_task)
        _sleep_timer_mode = "end_of_song"
        _sleep_timer_remaining = 0
        _sleep_timer_task = asyncio.create_task(_sleep_timer_smart("end_of_song"))
        logger.info(f"[VoiceCmd] 智能定时: 播完当前歌曲后停止")
        return

    if _is_voice_cmd_enabled("sleep_timer_end_album") and re.search(r'播完.{0,4}(这张专辑|这个专辑|当前.{0,2}专辑|整张专辑).{0,4}(停|停止|关闭|结束)', query):
        if _sleep_timer_task:
            await _safe_cancel(_sleep_timer_task)
        _sleep_timer_mode = "end_of_album"
        _sleep_timer_remaining = 0
        _sleep_timer_task = asyncio.create_task(_sleep_timer_smart("end_of_album"))
        logger.info(f"[VoiceCmd] 智能定时: 播完当前专辑后停止")
        return

    if _is_voice_cmd_enabled("cancel_timer") and re.search(r'取消(?:睡眠)?定时|关掉定时|停掉定时', query):
        if _sleep_timer_task:
            await _safe_cancel(_sleep_timer_task)
            _sleep_timer_task = None
        _sleep_timer_mode = ""
        _sleep_timer_remaining = 0
        logger.info(f"[VoiceCmd] 取消睡眠定时")
        return

    # 闹钟: "每天早上X点播放" / "每天早上X点X分播放" / "X点播放XXX"
    # create_alarm 已在 voice_commands 中，通过 VoiceEngine 检查 enabled；此处正则路径也检查
    if _is_voice_cmd_enabled("create_alarm"):
        alarm_match = _parse_alarm_from_query(query)
    else:
        alarm_match = None
    if alarm_match:
        hour_val, minute_val, song_hint = alarm_match
        alarm_id = str(uuid.uuid4())[:8]
        days = []  # 默认每天
        # 尝试匹配歌曲
        song_index = None
        if song_hint:
            results = await asyncio.to_thread(scanner.search, song_hint)
            if results:
                # 在完整歌单中查找匹配的索引
                all_songs = scanner.get_songs(limit=500)
                for i, s in enumerate(all_songs):
                    if s.get("filepath") == results[0].get("filepath"):
                        song_index = i
                        break

        task = asyncio.create_task(_alarm_loop(alarm_id, hour_val, minute_val, days, song_index))
        _alarm_tasks[alarm_id] = task

        alarms = config.get("alarms", [])
        alarms.append({
            "id": alarm_id, "hour": hour_val, "minute": minute_val,
            "days": days, "song_index": song_index, "enabled": True,
            "song_hint": song_hint or "",
        })
        config.set("alarms", alarms)
        logger.info(f"[VoiceCmd] 创建闹钟: {hour_val:02d}:{minute_val:02d}{' 歌曲:' + song_hint if song_hint else ''}")
        return

    # === F14: 自然语言增强指令（各指令可通过前端管理界面禁用）===
    # "这是什么歌" / "现在放的什么歌" — 播报当前歌曲信息
    if _is_voice_cmd_enabled("query_current_song") and re.search(r'(什么|啥|哪).{0,4}(歌|曲子|音乐)|现在.{0,4}放.{0,4}啥|当前.{0,4}歌曲', query):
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
        else:
            logger.info(f"[VoiceCmd] 歌曲信息查询: 当前无播放")
            await _voice_speak(device_id, "当前没有播放中的歌曲")
            if monitor:
                monitor.mark_query_handled(device_id, query)
            return

    # "快进30秒" / "后退10秒" / "回到开头" — seek 控制
    # 注意：向前=快进（时间增大），向后=后退（时间减小）
    if _is_voice_cmd_enabled("seek_forward"):
        seek_match = re.search(r'(快进|前进|向前)(\d+)(秒|s)', query)
        if seek_match:
            seconds = int(seek_match.group(2))
            if miot_client and play_state.device_id:
                try:
                    # 获取当前进度（用 _parse_player_info 解析 UBus 响应中的 info JSON）
                    progress_resp = await miot_client.get_player_status(play_state.device_id)
                    if progress_resp:
                        info = _parse_player_info(progress_resp)
                        pos = info["position"] + seconds
                        # 上界 clamp：快进不能越过歌曲时长（duration 未知时不做上界限制）
                        duration = info.get("duration", 0)
                        if duration and duration > 0:
                            pos = min(pos, duration)
                        pos = max(0, pos)
                        await miot_client.seek(play_state.device_id, int(pos))
                        logger.info(f"[VoiceCmd] 快进 {seconds}s -> pos={int(pos)}s")
                except Exception as e:
                    logger.warning(f"[VoiceCmd] 快进失败: {e}")
            if monitor:
                monitor.mark_query_handled(device_id, query)
            return

    if _is_voice_cmd_enabled("seek_backward"):
        back_match = re.search(r'(后退|倒退|回退|向后)(\d+)(秒|s)', query)
        if back_match:
            seconds = int(back_match.group(2))
            if miot_client and play_state.device_id:
                try:
                    progress_resp = await miot_client.get_player_status(play_state.device_id)
                    if progress_resp:
                        info = _parse_player_info(progress_resp)
                        pos = max(0, info["position"] - seconds)
                        await miot_client.seek(play_state.device_id, int(pos))
                        logger.info(f"[VoiceCmd] 后退 {seconds}s -> pos={int(pos)}s")
                except Exception as e:
                    logger.warning(f"[VoiceCmd] 后退失败: {e}")
            if monitor:
                monitor.mark_query_handled(device_id, query)
            return

    if _is_voice_cmd_enabled("seek_start") and re.search(r'回到开头|从头.{0,2}(开始|播放)|重新开始', query):
        if miot_client and play_state.device_id:
            try:
                await miot_client.seek(play_state.device_id, 0)
                logger.info(f"[VoiceCmd] 回到开头")
            except Exception as e:
                logger.warning(f"[VoiceCmd] 回到开头失败: {e}")
        if monitor:
            monitor.mark_query_handled(device_id, query)
        return

    # "播放XX的歌" — 按歌手搜索本地库
    # 排除代词/形容词等误匹配（"我的歌"/"你的歌"/"一些歌"/"这首歌"等）
    if _is_voice_cmd_enabled("play_artist"):
        artist_match = re.search(r'播放(.+?)的(?:歌|歌曲|音乐|曲子)', query)
    else:
        artist_match = None
    if artist_match:
        artist_name = artist_match.group(1).strip()
        # 过滤掉单字、代词、常见形容词，避免"播放我的歌"等误匹配
        _ARTIST_BLACKLIST = {
            "我", "你", "他", "她", "它", "这", "那", "一些", "点", "首", "首儿",
            "这首", "那首", "这些", "那些", "哪些", "大家", "全部", "所有", "各种",
        }
        if len(artist_name) >= 2 and artist_name not in _ARTIST_BLACKLIST:
            # 搜索本地库中该歌手的所有歌曲
            local_results = await asyncio.to_thread(scanner.search, artist_name)
            # 过滤匹配歌手的结果
            artist_results = [
                s for s in local_results
                if artist_name.lower() in s.get("artist", "").lower()
            ]
            if artist_results:
                # 播放该歌手的所有歌曲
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
                    async with _suppress_native(device_id):
                        ok = await _play_on_device(device_id, 0)
                        if ok:
                            async with _play_lock:
                                play_state.is_playing = True
                                play_state._play_start_time = time.monotonic()
                            logger.info(f"[VoiceCmd] 按歌手播放: {artist_name} ({len(playlist)} 首)")
                if monitor:
                    monitor.mark_query_handled(device_id, query)
                return
            else:
                logger.info(f"[VoiceCmd] 本地无歌手 {artist_name} 的歌曲")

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
            async with _suppress_native(device_id):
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
                    ok = await _play_song_list_on_device(device_id, local_results, 0)
                    logger.info(f"[VoiceCmd] 兜底本地播放: {fuzzy_kw} ok={ok}")
                    return
                ok, song, song_data = await _play_online_song(
                    device_id, fuzzy_kw, stop_task=stop_task,
                    mark_query_handled=True, original_query=query,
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
            _create_background_task(_smart_resume_playback(device_id), "smart_resume")
            logger.info(f"[SmartResume] 检测到播放被打断，启动智能恢复任务: query={query[:40]!r}")
        return
    logger.info(f"[VoiceCmd] 命中: type={result.command.type} keyword={result.keyword} arg={result.argument}")

    result_text = ""

    try:
        if result.command.type == "play_song":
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
                # 本地命中：压制循环覆盖"等待stop_all_media + play_music_url往返"整个流程
                # play_music_url 的 UBus 往返需1-2秒，期间 REPLACE_ALL 还没生效，
                # 小爱版试听版会异步启动。压制循环持续到 play_music_url 响应后才停止。
                async with _suppress_native(device_id):
                    # 等 stop_all_media 完成，确保 stop 命令在 play 之前到达音箱
                    if stop_task:
                        try:
                            await asyncio.wait_for(stop_task, timeout=3.5)
                        except Exception as e:
                            logger.warning(f"[VoiceCmd] stop_all_media 等待失败: {e}")

                    # 本地命中：直接 play_url
                    all_songs = scanner.get_songs(limit=5000)
                    target = local_results[0]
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

                        # 提前 mark_own_play：告诉 MediaWatcher "我正在处理"，避免在 _play_on_device
                        # 执行期间（UBus请求需1-2秒）MediaWatcher 检测到原生播放并触发重复拦截。
                        if miot_client:
                            miot_client.mark_own_play(device_id)

                        # 提前 mark_query_handled：避免 _play_on_device 执行期间 MediaWatcher 反查到未处理 query 重复触发
                        if monitor:
                            monitor.mark_query_handled(device_id, query)
                        # play_music_url 在压制循环内执行，持续压制小爱版直到响应
                        ok = await _play_on_device(device_id, real_index)
                        if ok:
                            play_state.is_playing = True
                            logger.info(f"[VoiceCmd] 本地播放: {target.get('title', song_name)}")
                return
            else:
                # 本地未命中：在线搜索
                # 压制循环覆盖"搜索 + URL处理 + 等待stop + play_music_url往返"整个流程，
                # play_music_url 的 UBus 请求需1-2秒往返，期间 REPLACE_ALL 还没生效，
                # 小爱版可能启动。压制循环持续到 play_music_url 响应后才停止。
                # stop 的 UBus 响应(0.3-0.5s)比 play_music_url(1-2s)快，
                # 所以 stop 会在 REPLACE_ALL 之前到达音箱，不会停掉我们的播放。
                async with _suppress_native(device_id):
                    ok, song, song_data = await _play_online_song(
                        device_id, song_name, stop_task=stop_task, mark_query_handled=True,
                        original_query=query,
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
                return

        elif result.command.type == "next":
            if miot_client and device_id:
                await miot_client.stop_all_media(device_id)
            next_idx = play_state._get_next_index()
            # SINGLE 模式下 _get_next_index 返回 None，但用户明确要求"下一首"时应强制切到下一首
            if next_idx is None and play_state.mode == PlayMode.SINGLE and play_state.playlist:
                nxt = (play_state.current_index or 0) + 1
                if nxt < len(play_state.playlist):
                    next_idx = nxt
            async with _play_lock:
                if next_idx is not None and play_state.device_id:
                    play_state.current_index = next_idx
                    ok = await _play_on_device(play_state.device_id, next_idx)
                    if ok:
                        play_state.is_playing = True
                        song = play_state.current_song()
                        song_title = song.get("title", "") if song else ""
                        result_text = f"已切换到《{song_title}》"
                    else:
                        result_text = "切换失败"
                elif play_state.playlist:
                    # 已 stop_all_media 但无下一曲，同步停止状态
                    play_state.stop_playing()
                    result_text = "没有下一首了"
                else:
                    result_text = "播放列表为空"

        elif result.command.type == "previous":
            if miot_client and device_id:
                await miot_client.stop_all_media(device_id)
            prev_idx = play_state._get_prev_index()
            async with _play_lock:
                if prev_idx is not None and play_state.device_id:
                    play_state.current_index = prev_idx
                    ok = await _play_on_device(play_state.device_id, prev_idx)
                    if ok:
                        play_state.is_playing = True
                        song = play_state.current_song()
                        song_title = song.get("title", "") if song else ""
                        result_text = f"已切换到《{song_title}》"
                    else:
                        result_text = "切换失败"
                elif play_state.current_index is not None and play_state.device_id:
                    # 已是第一首，重播当前
                    ok = await _play_on_device(play_state.device_id, play_state.current_index)
                    if ok:
                        play_state.is_playing = True
                        result_text = "已是第一首，重新播放"
                    else:
                        result_text = "重播失败"
                else:
                    # 已 stop_all_media 但无当前歌曲，同步停止状态
                    play_state.stop_playing()
                    result_text = "没有正在播放的歌曲"

        elif result.command.type == "stop":
            if miot_client:
                await miot_client.stop_all_media(device_id)
            async with _play_lock:
                play_state.stop_playing()
            result_text = "已停止播放"

        elif result.command.type == "play_playlist":
            # P0-3: 支持"播放歌单 睡前"点名 Web 歌单（含模糊匹配与序位）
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
                    result_text = f"没有找到歌单「{arg}」，现有歌单：{'、'.join(names[:5])}"
                else:
                    result_text = "还没有创建歌单，请先在网页的歌单管理中创建"
            else:
                if target_playlist is not None:
                    songs = await asyncio.to_thread(_playlist_songs_from_config, target_playlist)
                    playlist_label = target_playlist.get("name", arg)
                    if not songs:
                        result_text = f"歌单「{playlist_label}」为空或歌曲已移除"
                        songs = []
                else:
                    songs = scanner.get_songs(limit=500)
                    playlist_label = ""
                if songs:
                    if miot_client and device_id:
                        await miot_client.stop_all_media(device_id)
                    ok = await _play_song_list_on_device(device_id, songs, start_index)
                    if ok:
                        result_text = (
                            f"正在播放歌单「{playlist_label}」" if playlist_label else "正在播放歌单"
                        )
                    else:
                        result_text = "播放失败"

        elif result.command.type == "play_favorite":
            # P1-7: "播放我喜欢的" → 收藏列表
            paths = await get_favorite_filepaths()
            songs = await asyncio.to_thread(_songs_with_index, paths) if paths else []
            if not songs:
                result_text = "还没有收藏歌曲，可以在网页音乐库里点小心心收藏"
            else:
                if miot_client and device_id:
                    await miot_client.stop_all_media(device_id)
                ok = await _play_song_list_on_device(device_id, songs, 0)
                result_text = "正在播放我的收藏" if ok else "播放失败"

        elif result.command.type == "play_recent":
            # P1-7: "播放最近播放" → 播放历史
            paths = await get_history_filepaths(50)
            songs = await asyncio.to_thread(_songs_with_index, paths) if paths else []
            if not songs:
                result_text = "还没有播放记录"
            else:
                if miot_client and device_id:
                    await miot_client.stop_all_media(device_id)
                ok = await _play_song_list_on_device(device_id, songs, 0)
                result_text = "正在播放最近播放" if ok else "播放失败"

        elif result.command.type == "set_play_mode":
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
                stop_task2 = None
                if miot_client and device_id:
                    stop_task2 = _create_background_task(miot_client.stop_all_media(device_id), "stop_all_media")
                # 复用 play_song 的处理逻辑
                if config.get("online_only_voice", False):
                    local_results = []
                else:
                    local_results = await asyncio.to_thread(scanner.search, arg)
                if local_results:
                    if stop_task2:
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
                        ok = await _play_on_device(device_id, real_index)
                        if ok:
                            play_state.is_playing = True
                            logger.info(f"[VoiceCmd] 模式+本地播放: {target.get('title', arg)}")
                            result_text = f"已切换到{mode_names.get(param, param)}模式，播放 {target.get('title', arg)}"
                else:
                    # 在线搜索（压制循环覆盖搜索+处理+play_music_url往返）
                    async with _suppress_native(device_id):
                        ok, song_dict, song_data = await _play_online_song(
                            device_id, arg, stop_task=stop_task2,
                            mark_query_handled=True, original_query=query,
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

        elif result.command.type == "set_volume":
            param = result.command.param
            arg = result.argument
            if param == "absolute":
                # 支持中文数字（如"百分之三十" → 30）和阿拉伯数字
                parsed = _parse_cn_number(arg)
                if parsed is not None:
                    vol = parsed
                else:
                    nums = re.findall(r"\d+", arg)
                    vol = int(nums[0]) if nums else play_state.volume
                vol = max(0, min(100, vol))
            elif param == "up":
                vol = min(100, play_state.volume + 10)
            elif param == "down":
                vol = max(0, play_state.volume - 10)
            else:
                vol = play_state.volume

            if miot_client:
                await miot_client.set_volume(device_id, vol)
            async with _play_lock:
                play_state.volume = vol
            logger.info(f"[VoiceCmd] 音量设置为: {vol} (arg={arg!r})")
            result_text = f"音量已调到{vol}"

        elif result.command.type == "create_alarm":
            alarm_text = result.argument
            alarm_match = _parse_alarm_from_query(alarm_text) if alarm_text else None
            if alarm_match:
                hour_val, minute_val, song_hint = alarm_match
                alarm_id = str(uuid.uuid4())[:8]
                days = []
                song_index = None
                if song_hint:
                    results = await asyncio.to_thread(scanner.search, song_hint)
                    if results:
                        all_songs = scanner.get_songs(limit=500)
                        for i, s in enumerate(all_songs):
                            if s.get("filepath") == results[0].get("filepath"):
                                song_index = i
                                break
                task = asyncio.create_task(_alarm_loop(alarm_id, hour_val, minute_val, days, song_index))
                _alarm_tasks[alarm_id] = task
                alarms_cfg = config.get("alarms", [])
                alarms_cfg.append({
                    "id": alarm_id, "hour": hour_val, "minute": minute_val,
                    "days": days, "song_index": song_index, "enabled": True,
                    "song_hint": song_hint or "",
                })
                config.set("alarms", alarms_cfg)
                log_msg = f"创建闹钟: 每天 {hour_val:02d}:{minute_val:02d}"
                if song_hint:
                    log_msg += f" 歌曲: {song_hint}"
                logger.info(f"[VoiceCmd] {log_msg}")
                song_info = f" 播放《{song_hint}》" if song_hint else ""
                result_text = f"已创建闹钟，每天 {hour_val:02d}:{minute_val:02d}{song_info}"
            else:
                result_text = "没听清闹钟时间，试试说「设置闹钟 每天早上8点播放」"

        elif result.command.type == "download_current":
            # 下载当前播放的歌曲：判断是否本地，非本地走下载流程
            song = play_state.current_song()
            if not song:
                result_text = "没有正在播放的歌曲"
            else:
                filepath = song.get("filepath", "")
                # 判断是否本地歌曲：filepath 在 scanner 中存在
                is_local = bool(filepath) and scanner.get_index_by_filepath(filepath) is not None
                if is_local:
                    result_text = "当前歌曲已在本地，无需下载"
                else:
                    # 在线播放的歌曲，从标题+歌手构建搜索词
                    title = song.get("title") or song.get("display_title") or ""
                    artist = song.get("artist") or song.get("display_artist") or ""
                    keyword = f"{artist} {title}".strip() if artist else title
                    if not keyword:
                        result_text = "无法获取当前歌曲信息"
                    else:
                        # 后台执行避免阻塞语音回调链
                        _create_background_task(_download_via_kuwo(keyword), "voice_download_current")
                        result_text = f"正在后台下载: {keyword}"

        elif result.command.type == "download":
            # 直接下载指定歌曲：argument 为搜索词
            keyword = result.argument
            if not keyword:
                result_text = "请告诉我要下载哪首歌，比如「下载 周杰伦 青花瓷」"
            else:
                _create_background_task(_download_via_kuwo(keyword), "voice_download")
                result_text = f"正在后台下载: {keyword}"

    except Exception as e:
        logger.error(f"[VoiceCmd] 指令执行异常: {e}", exc_info=True)
        if not result_text:
            result_text = "指令执行失败"

    # 全局标记 query 为已处理（play_song 分支已在内部标记并 return，这里覆盖其余所有指令）
    # 防止 MediaWatcher 检测到播放状态变化后反查到未处理的 query 并重复触发拦截
    if monitor and query:
        monitor.mark_query_handled(device_id, query)

    # 仅记录日志，不再 TTS 播报（TTS 已移除）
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
            raw = await client.get_player_status(device_id)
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
    async with _play_lock:
        ok = await _play_on_device(device_id, play_state.current_index)
        if ok:
            play_state._play_start_time = time.monotonic()
            play_state.is_playing = True
            logger.info("[SmartResume] 播放已恢复")


def _parse_timer_minutes(query: str) -> Optional[int]:
    """从语音文本中解析睡眠定时分钟数，如 '30分钟后停止播放' -> 30"""
    m = re.search(r'(\d+)\s*分钟?后?(?:停止|关闭|停|关)', query)
    if m:
        return int(m.group(1))
    m = re.search(r'定时\s*(\d+)\s*分钟?', query)
    if m:
        return int(m.group(1))
    m = re.search(r'(\d+)\s*分钟?后?自动停止', query)
    if m:
        return int(m.group(1))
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

        # 恢复闹钟任务
        _restore_alarms()

        # token 刷新采用纯被动 401 模式（v0.0.47 起），无需启动主动刷新循环

    yield

    # 关闭
    # 关闭共享代理客户端
    await _close_proxy_client()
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
    global _sleep_timer_task
    if _sleep_timer_task:
        await _safe_cancel(_sleep_timer_task)
    for aid, task in list(_alarm_tasks.items()):
        await _safe_cancel(task)
    _alarm_tasks.clear()
    if monitor:
        await monitor.stop()
    if media_watcher:
        await media_watcher.stop()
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


app.router.lifespan_context = lifespan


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


async def _start_monitor() -> None:
    global monitor, media_watcher
    if not miot_client:
        return

    # H-3: 重复登录/重开监控时先停掉旧实例，避免旧循环继续以 0.2s 轮询已关闭的 client
    if media_watcher is not None:
        try:
            await media_watcher.stop()
        except Exception as e:
            logger.warning(f"[MediaWatcher] 停止旧实例失败: {e}")
        media_watcher = None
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
        if config.get("media_watcher_enabled", True):
            watcher_interval = config.get("media_watcher_interval", 0.2)
            media_watcher = MediaWatcher(miot_client, monitor, watcher_interval)
            media_watcher.register_intercept_callback("voice", _on_native_playback_intercept)
            await media_watcher.start(devices)
            logger.info(f"[MediaWatcher] 轨道2 已启动 (interval={watcher_interval}s)")
    else:
        logger.warning("未发现设备，跳过对话监控")


_miot_init_lock = asyncio.Lock()

async def _check_miot() -> MinaHTTPClient:
    """检查并返回 miot_client"""
    global miot_client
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


# ===== 页面路由 =====

@app.get("/", response_class=HTMLResponse)
async def index(request: Request) -> HTMLResponse:
    """后台管理页面"""
    return _render_template("index.html", request)


@app.get("/logo-preview", response_class=HTMLResponse)
async def logo_preview(request: Request) -> HTMLResponse:
    """Logo 预览页"""
    return _render_template("logo-preview.html", request)


@app.get("/favicon.ico")
async def favicon():
    """浏览器标签页图标，使用设计的 logo"""
    logo_path = os.path.join(_static_dir, "musicnest-logo.png")
    if os.path.isfile(logo_path):
        return FileResponse(logo_path, media_type="image/png")
    return Response(status_code=404)


# ===== API 路由 =====

@app.get("/api/status")
async def api_status() -> dict:
    """服务状态"""
    return {
        "status": "running",
        "miot_configured": config.is_miot_configured(),
        "monitor_running": monitor.is_running if monitor else False,
        "voice_engine_enabled": voice_engine.enabled,
        "voice_commands_count": len(voice_engine.commands),
        "version": __version__,
    }


@app.get("/api/sources/health")
async def api_sources_health() -> dict:
    """P2-6: 外部依赖健康度（网易云网关 / Cookie / 小米账号）"""
    from app.search.netease import get_gateway_status, get_last_verify_ok_at
    netease_cfg = config.get("netease", {}) or {}
    return {
        "code": 0,
        "data": {
            "netease": {
                "enabled": bool(netease_cfg.get("enabled", True)),
                "cookie_set": bool(netease_cfg.get("cookie")),
                "last_verify_ok_at": get_last_verify_ok_at() or None,
                "gateways": get_gateway_status(),
            },
            "miot": {
                "configured": config.is_miot_configured(),
                "token_invalid": _is_token_invalid_cached(),
            },
            "kuwo": {"enabled": True, "note": "酷我 CDN 直连，无 Cookie 依赖"},
        },
    }


# ===== P2-8: 配置导出/导入、日志查看、更新检查 =====

def _redact_log_text(text: str) -> str:
    """日志脱敏：屏蔽 Cookie / token / ssecurity 等凭据值"""
    text = re.sub(r'(?i)(cookie["\']?\s*[:=]\s*)([^\s,;]{6,})', r'\1******', text)
    text = re.sub(r'(?i)((?:serviceToken|passToken|ssecurity|access_token)["\']?\s*[:=]\s*)([^\s,;&]{6,})', r'\1******', text)
    return text


@app.get("/api/config/export")
async def api_config_export() -> Response:
    """导出配置（凭据脱敏）"""
    redacted = _redact_config(config.get_all())
    redacted.pop("netease_cookie_set", None)
    body = yaml.safe_dump(redacted, allow_unicode=True, default_flow_style=False)
    return Response(
        content=body, media_type="application/x-yaml",
        headers={"Content-Disposition": "attachment; filename=musicnest-config.yaml"},
    )


@app.post("/api/config/import")
async def api_config_import(body: dict) -> dict:
    """导入配置（仅接受 YAML 文本，走与 /api/config 相同的校验）"""
    raw = body.get("yaml", "") if isinstance(body, dict) else ""
    if not isinstance(raw, str) or not raw.strip():
        raise HTTPException(status_code=400, detail="缺少 yaml 内容")
    try:
        loaded = yaml.safe_load(raw) or {}
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"YAML 解析失败: {e}")
    if not isinstance(loaded, dict):
        raise HTTPException(status_code=400, detail="配置必须是 YAML 对象")
    updates = {}
    for key, value in loaded.items():
        if key in _CONFIG_WRITE_BLOCKED_KEYS or key in _CONFIG_IGNORED_KEYS or key == "netease_cookie_set":
            continue
        if key not in DEFAULT_CONFIG:
            continue
        updates[key] = value
    if isinstance(updates.get("netease"), dict):
        # 导入的脱敏文件 cookie 为空 → 不覆盖现有 Cookie
        if not str(updates["netease"].get("cookie", "") or "").strip():
            updates["netease"].pop("cookie", None)
    _validate_config_updates(updates)
    if "music_path" in updates:
        updates["music_path"] = _validate_music_path(updates["music_path"])
    config.update(_merge_config_updates(config.get_all(), updates))
    if "music_path" in updates:
        scanner.set_music_path(updates["music_path"])
    return {"code": 0, "msg": "配置已导入", "data": _redact_config(config.get_all())}


@app.get("/api/logs")
async def api_logs(lines: int = 200) -> dict:
    """查看最近日志（脱敏后展示，用于网页排障）"""
    lines = min(max(lines, 10), 1000)
    path = Path(_DEBUG_LOG_PATH)
    if not path.exists():
        return {"code": 0, "data": {"lines": [], "path": _DEBUG_LOG_PATH}}
    def _tail() -> list[str]:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return [ln.rstrip("\n") for ln in f.readlines()[-lines:]]
    try:
        content = await asyncio.to_thread(_tail)
    except Exception as e:
        return {"code": 1, "msg": f"读取日志失败: {e}", "data": {"lines": []}}
    return {"code": 0, "data": {"lines": [_redact_log_text(x) for x in content], "path": _DEBUG_LOG_PATH}}


@app.get("/api/update/check")
async def api_update_check() -> dict:
    """检查更新（GitHub Releases，可选；失败静默返回当前版本）"""
    repo = os.environ.get("UPDATE_CHECK_REPO", "lendo/MusicNest")
    result = {"current": __version__, "latest": "", "update_available": False, "url": ""}
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(connect=5.0, read=8.0)) as client:
            resp = await client.get(
                f"https://api.github.com/repos/{repo}/releases/latest",
                headers={"Accept": "application/vnd.github+json"},
            )
            if resp.status_code == 200:
                data = resp.json()
                latest = str(data.get("tag_name", "")).lstrip("v")
                result["latest"] = latest
                result["url"] = data.get("html_url", "")
                result["update_available"] = bool(latest and latest != __version__)
    except Exception as e:
        logger.debug(f"[Update] 检查更新失败: {e}")
    return {"code": 0, "data": result}


@app.get("/manifest.webmanifest")
async def manifest_webmanifest() -> Response:
    """P2-9: PWA manifest（可添加到主屏）"""
    manifest = {
        "name": "MusicNest",
        "short_name": "MusicNest",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#121212",
        "theme_color": "#121212",
        "icons": [
            {"src": "/static/musicnest-logo.png", "sizes": "192x192", "type": "image/png"},
            {"src": "/static/musicnest-logo.png", "sizes": "512x512", "type": "image/png"},
        ],
    }
    return JSONResponse(manifest, media_type="application/manifest+json")


@app.get("/api/devices")
async def api_devices() -> dict:
    """设备列表（含勾选状态）"""
    try:
        client = await _check_miot()
        devices = await client.get_device_list()
        # 合并本地勾选状态
        selections: dict = config.get("device_selections", {})
        for d in devices:
            did = d.get("deviceID", "")
            d["selected"] = bool(selections.get(did, False))
        return {"code": 0, "data": devices}
    except ValueError:
        return {"code": 1, "msg": "未配置小米账号", "data": []}
    except Exception as e:
        logger.error(f"[API] /api/devices 获取设备列表失败: {e}", exc_info=True)
        return {"code": 1, "msg": str(e), "data": []}


@app.post("/api/devices/select")
async def api_devices_select(body: dict) -> dict:
    """更新设备勾选状态"""
    device_id = body.get("device_id", "")
    selected = body.get("selected", False)
    if not device_id:
        return {"code": 1, "msg": "缺少 device_id"}
    selections: dict = config.get("device_selections", {})
    selections[device_id] = bool(selected)
    config.set("device_selections", selections)
    logger.info(f"[DeviceSelect] device={device_id[:12]}... selected={selected}")
    return {"code": 0, "msg": "ok"} 


@app.post("/api/devices/auth")
async def api_devices_auth(body: dict) -> dict:
    """小米登录"""
    action = body.get("action", "")

    if action == "get_qr":
        result = await miauth.get_qr_code()
        if not result:
            return {"code": 1, "msg": "获取二维码失败"}
        config.update({"_auth_lp_url": result["lp_url"], "_auth_device_id": result["device_id"]})
        return {"code": 0, "data": result}

    elif action == "password_login":
        username = body.get("username", "").strip()
        password = body.get("password", "")
        if not username or not password:
            return {"code": 1, "msg": "请输入账号和密码"}
        result = await miauth.login_with_password(username, password)
        if result.get("ok"):
            service_token = result.get("serviceToken", "")
            user_id = result.get("userId", "")
            ssecurity = result.get("ssecurity", "")
            pass_token = result.get("passToken", "")  # 密码登录也可能返回 passToken
            device_id = _generate_device_id()
            if service_token and user_id:
                config.update({
                    "miot_token": service_token,
                    "miot_user_id": user_id,
                    "miot_ssecurity": ssecurity,
                    "miot_device_id": device_id,
                    "miot_pass_token": pass_token,  # 持久化 passToken 用于后续自动刷新
                })
                await _init_miot_client(user_id, service_token)
                # 重置 token 失效标志，恢复 monitor/media_watcher 轮询
                from app.miot.token_refresh import reset_token_invalid
                reset_token_invalid()
                # H-1: 首次登录后立即探测 LAN IP，避免容器内 localhost 导致音箱拉流失败
                _ensure_server_host()
                # 启动对话监控和媒体状态轮询
                if config.get("conversation_monitor_enabled", True):
                    await _start_monitor()
                return {"code": 0, "msg": "登录成功", "data": {"userId": user_id}}
        return {"code": 1, "msg": result.get("msg", "登录失败")}

    elif action == "poll_qr":
        lp_url = body.get("lp_url") or config.get("_auth_lp_url", "")
        device_id = body.get("device_id") or config.get("_auth_device_id", "")
        if not lp_url or not device_id:
            return {"code": 1, "msg": "请先生成二维码"}

        result = await miauth.poll_qr_result(lp_url, device_id)
        if not result:
            return {"code": 0, "msg": "等待扫码...", "data": None}

        if result.get("state") == "expired":
            return {
                "code": 0,
                "msg": result.get("message", "二维码已过期"),
                "data": {"expired": True},
            }

        if result.get("state") == "confirmed":
            pass_token = result.get("passToken", "")
            user_id = result.get("userId", "")
            c_user_id = result.get("cUserId", "")

            # 用 passToken 交换 micoapi 的 serviceToken
            token_result = await miauth.exchange_token(pass_token, user_id, c_user_id)
            if token_result:
                service_token = token_result["serviceToken"]
                user_id = token_result["userId"]
                ssecurity = token_result.get("ssecurity", "")

                config.update({
                    "miot_token": service_token,
                    "miot_user_id": user_id,
                    "miot_ssecurity": ssecurity,
                    "miot_device_id": device_id,
                    "miot_pass_token": pass_token,  # 持久化 passToken 用于后续自动刷新
                })
                config.update({"_auth_lp_url": "", "_auth_device_id": ""})

                await _init_miot_client(user_id, service_token)
                # 重置 token 失效标志，恢复 monitor/media_watcher 轮询
                from app.miot.token_refresh import reset_token_invalid
                reset_token_invalid()
                # H-1: 首次登录后立即探测 LAN IP，避免容器内 localhost 导致音箱拉流失败
                _ensure_server_host()
                # 启动对话监控和媒体状态轮询
                if config.get("conversation_monitor_enabled", True):
                    await _start_monitor()
                return {
                    "code": 0,
                    "msg": "登录成功",
                    "data": {"userId": user_id},
                }

            return {"code": 1, "msg": "Token 交换失败"}

        # state == "waiting" / "failed"
        return {"code": 0, "msg": result.get("message", "等待扫码..."), "data": None}

    elif action == "check":
        if config.is_miot_configured():
            return {"code": 0, "data": {"configured": True, "userId": config.get("miot_user_id")}}
        return {"code": 0, "data": {"configured": False}}

    elif action == "logout":
        config.update({
            "miot_token": "",
            "miot_user_id": "",
            "miot_ssecurity": "",
            "miot_pass_token": "",
        })
        # B10: stop_refresh_loop 已是 no-op（纯被动 401 模式），移除死代码
        global miot_client, monitor, media_watcher
        # 持有 _miot_init_lock 销毁单例：防止与 _check_miot/_init_miot_client 并发交错，
        # 出现"旧 client 被 close 后仍被其他请求使用"或"刚重建的 client 被 logout 置 None"
        async with _miot_init_lock:
            if miot_client:
                await miot_client.close()
                miot_client = None
            if monitor:
                await monitor.stop()
                monitor = None
            if media_watcher:
                await media_watcher.stop()
                media_watcher = None
        return {"code": 0, "msg": "已登出"}

    return {"code": 1, "msg": f"未知操作: {action}"}


@app.post("/api/search")
async def api_search(body: dict) -> dict:
    """搜索歌曲"""
    keyword = body.get("keyword", "")
    if not keyword:
        return {"code": 400, "msg": "缺少keyword", "data": None}

    local_results = await asyncio.to_thread(scanner.search, keyword)
    if local_results:
        return {
            "code": 0,
            "msg": "success",
            "data": {
                "source": "local",
                "results": local_results[:10],
            },
        }

    # F1: 启用聚合搜索时用多音源，否则单源
    if config.get("aggregate_search_enabled", True):
        from app.search.aggregate import aggregate_search_by_keyword
        return await aggregate_search_by_keyword(keyword)
    return await search_by_keyword(keyword)


@app.get("/api/music/scan")
async def api_music_scan() -> dict:
    """手动扫描 NAS 音乐库（P1-10: 改为后台任务，立即返回，前端轮询进度）"""
    if scanner.get_scan_progress().get("running"):
        return {"code": 0, "data": {"started": False, "running": True,
                                    "progress": scanner.get_scan_progress()}}

    async def _do_scan():
        try:
            songs = await scanner.scan()
            stats = scanner.get_stats()
            logger.info(f"音乐库扫描完成: {stats['total_songs']} 首歌曲 (本次索引 {len(songs)})")
        except Exception as e:
            logger.error(f"音乐库扫描失败: {e}", exc_info=True)

    _create_background_task(_do_scan(), "manual_scan")
    return {"code": 0, "data": {"started": True, "running": True,
                                "progress": scanner.get_scan_progress()}}


@app.get("/api/music/scan/progress")
async def api_music_scan_progress() -> dict:
    """P1-10: 扫描进度与差异摘要（已处理/总数/当前文件/新增/移除/失败）"""
    return {"code": 0, "data": scanner.get_scan_progress()}


@app.get("/api/music/stats")
async def api_music_stats() -> dict:
    """音乐库统计"""
    stats = scanner.get_stats()
    return {"code": 0, "data": stats}


# F11: 统计仪表板 — 整合库统计+下载统计+系统状态
_app_start_time: float = 0.0  # 在 lifespan 中设置


@app.get("/api/stats/dashboard")
async def api_stats_dashboard() -> dict:
    """综合统计仪表板

    返回音乐库、下载队列、播放状态、系统运行状态等综合信息。
    """
    import os
    import shutil
    import time as _time

    # 音乐库统计
    library_stats = scanner.get_stats()

    # 下载队列统计
    download_stats = {"waiting": 0, "loading": 0, "done": 0, "error": 0}
    try:
        from app.download.tracker import get_tasks
        all_tasks = await get_tasks(limit=10000)
        for t in all_tasks:
            status = t.status if hasattr(t, "status") else "unknown"
            if status in download_stats:
                download_stats[status] += 1
    except Exception as e:
        logger.debug(f"[Stats] 下载统计失败: {e}")

    # 播放状态
    play_info = {
        "is_playing": play_state.is_playing,
        "current_song": play_state.current_song(),
        "device_id": play_state.device_id,
        "playlist_size": len(play_state.playlist),
        "mode": play_state.mode.value if hasattr(play_state.mode, "value") else str(play_state.mode),
    }

    # 定时器状态
    timer_info = {
        "active": _sleep_timer_task is not None and not _sleep_timer_task.done(),
        "remaining_seconds": _sleep_timer_remaining,
        "mode": _sleep_timer_mode,
    }

    # 系统状态
    system_info = {
        "uptime_seconds": int(_time.time() - _app_start_time) if _app_start_time else 0,
        "disk_free_gb": 0,
        "miot_configured": config.is_miot_configured(),
        "miot_token_valid": not _is_token_invalid_cached(),
    }
    try:
        # NAS 挂载上的 disk_usage 是同步系统调用，放入线程避免阻塞事件循环
        disk = await asyncio.to_thread(shutil.disk_usage, "/music")
        system_info["disk_free_gb"] = round(disk.free / (1024 ** 3), 2)
        system_info["disk_total_gb"] = round(disk.total / (1024 ** 3), 2)
    except Exception:
        pass

    # 闹钟数量
    alarm_count = len(_alarm_tasks)

    return {
        "code": 0,
        "data": {
            "library": library_stats,
            "downloads": download_stats,
            "player": play_info,
            "timer": timer_info,
            "system": system_info,
            "alarms_active": alarm_count,
        }
    }


def _is_token_invalid_cached() -> bool:
    """缓存检查 token 是否失效"""
    try:
        from app.miot.token_refresh import is_token_invalid
        return is_token_invalid()
    except Exception:
        return False


@app.get("/api/music/songs")
async def api_music_songs(limit: int = 500, offset: int = 0) -> dict:
    """获取歌曲列表（服务端分页）

    H-5: 上限从 1000 放宽到 20000，并在响应中回传 limit/offset/returned/truncated，
    前端可据此判断是否还有未加载的歌曲；L-5: offset 为负时归零而不是返回空列表。
    """
    limit = min(max(limit, 1), 20000)
    offset = max(offset, 0)
    songs = scanner.get_songs(limit=limit, offset=offset)
    stats = scanner.get_stats()
    total = stats["total_songs"]
    return {
        "code": 0,
        "data": {
            "songs": songs,
            "total": total,
            "limit": limit,
            "offset": offset,
            "returned": len(songs),
            "truncated": offset + len(songs) < total,
        },
    }


# ===== 收藏 / 播放历史 / 最近添加（P1-7）=====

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


@app.get("/api/music/favorites/ids")
async def api_music_favorites_ids() -> dict:
    """P1-7: 仅返回收藏文件路径，供列表页标记爱心（比返回完整歌曲轻量）"""
    paths = await get_favorite_filepaths()
    return {"code": 0, "data": {"paths": paths}}


@app.get("/api/music/favorites")
async def api_music_favorites() -> dict:
    """获取收藏列表"""
    paths = await get_favorite_filepaths()
    songs = await asyncio.to_thread(_songs_with_index, paths)
    return {"code": 0, "data": {"songs": songs, "total": len(songs)}}


@app.post("/api/music/favorite")
async def api_music_favorite(body: dict) -> dict:
    """切换歌曲收藏状态 {filepath, favorite?}"""
    filepath = body.get("filepath", "")
    if not filepath or not isinstance(filepath, str):
        return {"code": 1, "msg": "缺少 filepath"}
    if not _is_safe_path(filepath):
        return {"code": 1, "msg": "非法路径"}
    new_state = await toggle_favorite(filepath)
    return {"code": 0, "data": {"favorite": new_state}}


@app.get("/api/music/history")
async def api_music_history(limit: int = 100) -> dict:
    """获取最近播放（按最近一次播放时间倒序、去重）"""
    limit = min(max(limit, 1), 500)
    paths = await get_history_filepaths(limit)
    songs = await asyncio.to_thread(_songs_with_index, paths)
    for s in songs:
        s["favorite"] = False
    return {"code": 0, "data": {"songs": songs, "total": len(songs)}}


@app.get("/api/music/suspects")
async def api_music_suspects(limit: int = 200) -> dict:
    """P2-3: 列出疑似脏 tag（缺歌手/缺专辑/乱码），供用户逐条修正

    判定规则保守：仅标记明显异常的条目，避免把正常中文当乱码。
    """
    limit = min(max(limit, 1), 2000)
    snapshot = await asyncio.to_thread(scanner.iter_songs)
    suspects = []
    for idx, s in enumerate(snapshot):
        artist = str(s.get("artist") or "")
        album = str(s.get("album") or "")
        title = str(s.get("title") or "")
        reasons = []
        if not artist or artist in ("未知歌手", "Unknown Artist"):
            reasons.append("缺歌手")
        if not album or album in ("未知专辑", "Unknown Album"):
            reasons.append("缺专辑")
        if "\ufffd" in (artist + album + title):
            reasons.append("乱码")
        if reasons:
            item = dict(s)
            item["_idx"] = idx
            item["suspect_reason"] = "、".join(reasons)
            suspects.append(item)
            if len(suspects) >= limit:
                break
    return {"code": 0, "data": {"songs": suspects, "total": len(suspects)}}


@app.get("/api/music/recent")
async def api_music_recent(limit: int = 100) -> dict:
    """获取最近添加（按文件 mtime 倒序）"""
    limit = min(max(limit, 1), 1000)
    snapshot = await asyncio.to_thread(scanner.iter_songs)
    indexed = list(enumerate(snapshot))
    indexed.sort(key=lambda x: x[1].get("mtime", 0) or 0, reverse=True)
    songs = []
    for idx, s in indexed[:limit]:
        s = dict(s)
        s["_idx"] = idx
        songs.append(s)
    return {"code": 0, "data": {"songs": songs, "total": len(songs)}}


TRANSCODE_CACHE_DIR = Path("/data/musicnest_transcode")  # 持久化路径，避免容器重启丢失缓存TRANSCODE_CACHE_MAX_BYTES = 1024 * 1024 * 1024  # 1GB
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


@app.get("/api/music/transcode/status/{song_index}")
async def api_music_transcode_status(song_index: int) -> JSONResponse:
    """查询指定歌曲的转码状态（供前端展示转码进度）"""
    songs = scanner.get_songs(limit=1, offset=song_index)
    if not songs:
        return JSONResponse({"code": 1, "msg": "歌曲不存在"}, status_code=404)
    filepath = songs[0].get("filepath", "")

    # 不需要转码的文件直接返回 not_required
    if filepath.lower().endswith('.mp3'):
        return JSONResponse({"code": 0, "data": {"status": "not_required"}})

    file_hash = hashlib.md5(filepath.encode()).hexdigest()[:16]
    tmp_path = TRANSCODE_CACHE_DIR / f"{file_hash}_v2.mp3"

    # 缓存文件存在 = 已完成（即使状态字典被清理过）
    if os.path.isfile(tmp_path):
        return JSONResponse({"code": 0, "data": {
            "status": "done",
            "size": os.path.getsize(tmp_path),
        }})

    # 查状态字典
    st = _transcode_status.get(file_hash)
    if st:
        return JSONResponse({"code": 0, "data": {
            "status": st["status"],
            "elapsed": (time.time() - st.get("started_at", 0)) if st["status"] == "transcoding" else 0,
        }})

    # 未开始
    return JSONResponse({"code": 0, "data": {"status": "not_started"}})


@app.get("/api/music/play/{song_index}")
async def api_music_play(song_index: int, request: Request) -> Response:
    """播放指定索引的歌曲（返回音频流）"""
    songs = scanner.get_songs(limit=1, offset=song_index)
    if not songs:
        return JSONResponse({"code": 1, "msg": "歌曲不存在"}, status_code=404)
    song = songs[0]
    filepath = song.get("filepath", "")
    if not filepath or not os.path.isfile(filepath):
        return JSONResponse({"code": 1, "msg": "文件不存在"}, status_code=404)

    # MIME 类型自动检测
    _MIME_MAP = {'.mp3': 'audio/mpeg', '.flac': 'audio/flac', '.wav': 'audio/wav',
                 '.ogg': 'audio/ogg', '.m4a': 'audio/mp4', '.aac': 'audio/aac',
                 '.wma': 'audio/x-ms-wma'}
    ext = os.path.splitext(filepath)[1].lower()
    mime = _MIME_MAP.get(ext, 'audio/mpeg')

    # 根据请求参数决定是否转码 MP3（针对仅支持 MP3 的 音箱）
    transcode = request.query_params.get("transcode", "0") == "1"
    if transcode and not filepath.lower().endswith('.mp3'):
        # 预转码到缓存文件 + FileResponse 返回
        # 原因：L05C 音箱不支持无 Content-Length 的流式响应（5-7秒断开重连），
        # 边转边播会导致音箱反复重连，每次重连又启动新转码，恶性循环。
        # 必须用 FileResponse（带 Content-Length + Range 支持）。
        # 首次转码需5-8秒，但播放不会中断；后续缓存命中秒开。
        await _ensure_transcode_cached(filepath)
        file_hash = hashlib.md5(filepath.encode()).hexdigest()[:16]
        tmp_path = TRANSCODE_CACHE_DIR / f"{file_hash}_v2.mp3"

        if not os.path.isfile(tmp_path):
            # 转码失败（_ensure_transcode_cached 已记录日志）
            return JSONResponse({"code": 1, "msg": "转码失败"}, status_code=500)

        return FileResponse(str(tmp_path), media_type="audio/mpeg",
                            filename=os.path.basename(tmp_path))

    return FileResponse(filepath, media_type=mime, filename=os.path.basename(filepath))


@app.get("/api/music/proxy/{url_hash}")
async def api_music_proxy(url_hash: str) -> Response:
    """代理在线音频流（带上正确 header 拉取 KUWO），流式传输避免 OOM

    O9: _online_urls 现在存储 (url, timestamp) tuple，TTL 6 小时。
    """
    cached = _online_urls.get(url_hash)
    if not cached:
        return JSONResponse({"code": 1, "msg": "URL not found"}, status_code=404)
    # O9: TTL 校验 — 超过 6 小时的 URL 视为过期
    kuwo_url, created_ts = cached
    if time.time() - created_ts > 6 * 3600:
        _online_urls.pop(url_hash, None)
        return JSONResponse({"code": 1, "msg": "URL expired"}, status_code=410)
    # 更新访问时间，避免 LRU 驱逐正在播放的 URL
    _online_urls.move_to_end(url_hash)

    # SSRF 纵深防御：代理目标 URL 域名必须在已知音源 CDN 白名单内
    # （重定向由 _validate_proxy_request_hook 逐跳校验）
    if not _is_allowed_proxy_host(kuwo_url):
        logger.warning(f"[API] /api/music/proxy 拒绝非白名单域名: {kuwo_url[:100]}")
        return JSONResponse({"code": 1, "msg": "代理目标域名不在白名单"}, status_code=403)

    # 使用共享客户端复用连接池（不在请求结束时关闭）
    client = await _get_proxy_client()
    try:
        req = client.build_request("GET", kuwo_url, headers=KUWO_HEADERS)
        resp = await client.send(req, follow_redirects=True)
        if resp.status_code != 200:
            await resp.aclose()
            return JSONResponse({"code": 1, "msg": f"KUWO返回{resp.status_code}"}, status_code=502)

        media_type = resp.headers.get("content-type", "audio/mpeg")

        async def _stream_and_close():
            try:
                async for chunk in resp.aiter_bytes():
                    yield chunk
            finally:
                await resp.aclose()

        return StreamingResponse(_stream_and_close(), media_type=media_type)
    except Exception as e:
        logger.error(f"[API] /api/music/proxy 代理音频流失败: {e}", exc_info=True)
        if "resp" in locals() and resp is not None:
            try:
                await resp.aclose()
            except Exception:
                pass
        return JSONResponse({"code": 1, "msg": str(e)}, status_code=502)


@app.get("/api/music/preview")
async def api_music_preview(request: Request, url: str = "") -> Response:
    """P1-1: 在线歌曲试听（浏览器直接播放，不占用音箱）

    与 /api/music/proxy 相同的域名白名单 + 逐跳校验，支持 Range 以便拖动进度。
    """
    if not url or not _is_allowed_proxy_host(url):
        return JSONResponse({"code": 1, "msg": "试听 URL 不在白名单"}, status_code=403)
    headers = dict(KUWO_HEADERS)
    range_header = request.headers.get("range")
    if range_header:
        headers["Range"] = range_header
    client = await _get_proxy_client()
    resp = None
    try:
        req = client.build_request("GET", url, headers=headers)
        resp = await client.send(req, stream=True)
        if resp.status_code not in (200, 206):
            await resp.aclose()
            return JSONResponse({"code": 1, "msg": f"音源返回{resp.status_code}"}, status_code=502)

        media_type = resp.headers.get("content-type", "audio/mpeg")
        passthrough = {}
        for h in ("content-range", "accept-ranges", "content-length"):
            if h in resp.headers:
                passthrough[h] = resp.headers[h]

        async def _stream_and_close():
            try:
                async for chunk in resp.aiter_bytes():
                    yield chunk
            finally:
                await resp.aclose()

        return StreamingResponse(
            _stream_and_close(), status_code=resp.status_code,
            media_type=media_type, headers=passthrough,
        )
    except Exception as e:
        if resp is not None:
            try:
                await resp.aclose()
            except Exception:
                pass
        logger.error(f"[API] /api/music/preview 试听失败: {e}", exc_info=True)
        return JSONResponse({"code": 1, "msg": str(e)}, status_code=502)


@app.get("/api/music/preview/resolve")
async def api_music_preview_resolve(source: str = "", music_id: str = "") -> dict:
    """P1-1: 解析在线歌曲的试听地址（返回后由 /api/music/preview 代理播放）"""
    if not source or not music_id:
        return {"code": 1, "msg": "缺少 source 或 music_id"}
    try:
        if source == "kuwo":
            from app.search.kuwo import _get_music_formats
            formats = await _get_music_formats(music_id)
            for fmt in formats:
                if fmt.url:
                    return {"code": 0, "data": {"url": fmt.url, "format": fmt.type}}
            return {"code": 1, "msg": "未获取到试听地址"}
        elif source == "netease":
            from app.search.netease import get_download_url
            cookie = (config.get("netease", {}) or {}).get("cookie", "")
            url = await get_download_url(music_id, br=320000, cookie=cookie)
            if url:
                return {"code": 0, "data": {"url": url, "format": "mp3"}}
            return {"code": 1, "msg": "未获取到试听地址（可能需要配置 Cookie）"}
        return {"code": 1, "msg": f"不支持的音源: {source}"}
    except Exception as e:
        logger.warning(f"[Preview] 解析试听地址失败: {e}")
        return {"code": 1, "msg": f"解析失败: {e}"}


# 封面缓存大小上限（200MB），超过时按 mtime 升序清理最老的文件_COVER_CACHE_MAX_BYTES = 200 * 1024 * 1024


# 封面缓存清理节流时间戳（清理需 glob+stat 全部缓存文件，放线程执行并限频）
_last_cover_cleanup_at: float = 0.0


def _cleanup_cover_cache(cache_dir: Path) -> None:
    """清理封面缓存目录：总大小超过上限时，按 mtime 升序删除最老的文件"""
    try:
        files = [(p, p.stat()) for p in cache_dir.glob("*.jpg") if p.is_file()]
        total = sum(st.st_size for _, st in files)
        if total <= _COVER_CACHE_MAX_BYTES:
            return
        files.sort(key=lambda x: x[1].st_mtime)
        for p, st in files:
            if total <= _COVER_CACHE_MAX_BYTES:
                break
            size = st.st_size
            with contextlib.suppress(FileNotFoundError):
                p.unlink()
            total -= size
    except Exception:
        pass


@app.get("/api/music/cover/{song_index}")
async def api_music_cover(song_index: int) -> Response:
    """获取歌曲封面图片（无封面时返回默认黑胶唱片图）"""
    songs = scanner.get_songs(limit=1, offset=song_index)
    if not songs:
        return Response(status_code=404)
    filepath = songs[0].get("filepath", "")
    if not filepath or not os.path.isfile(filepath):
        return Response(status_code=404)

    cache_dir = Path("/tmp/musicnest_cover")
    cache_dir.mkdir(parents=True, exist_ok=True)
    # 缓存大小控制：超过上限时清理最老的封面（避免大曲库场景下无限增长）
    # 节流 + 放入线程：glob+stat 遍历数千缓存文件是同步 IO，
    # 封面是高频接口，每次请求都同步执行会阻塞事件循环
    global _last_cover_cleanup_at
    now = time.time()
    if now - _last_cover_cleanup_at > 60.0:
        _last_cover_cleanup_at = now
        await asyncio.to_thread(_cleanup_cover_cache, cache_dir)
    cache_key = hashlib.md5(filepath.encode()).hexdigest()
    cache_path = cache_dir / f"{cache_key}.jpg"

    if not cache_path.exists():
        # 提取到唯一临时文件后原子替换：多个请求并发提取同一封面时，
        # 直接 -y 写最终路径会出现一个请求读到另一 ffmpeg 写了一半的图片
        tmp_cover = cache_dir / f"{cache_key}.{os.getpid()}.{int(time.time() * 1000)}.part"
        try:
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-i", filepath, "-an", "-vcodec", "mjpeg",
                 "-vframes", "1", "-y", str(tmp_cover),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                await asyncio.wait_for(proc.wait(), timeout=10)
            except asyncio.TimeoutError:
                # 超时必须 kill 子进程，否则 ffmpeg 成为孤儿进程占用资源
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()
                logger.warning(f"[Cover] ffmpeg 提取封面超时: {filepath}")
                with contextlib.suppress(OSError):
                    tmp_cover.unlink(missing_ok=True)
                default_svg = os.path.join(os.path.dirname(__file__), "static", "vinyl.svg")
                if os.path.isfile(default_svg):
                    return FileResponse(default_svg, media_type="image/svg+xml")
                return Response(status_code=404)
            if proc.returncode != 0 or not tmp_cover.exists():
                # 无封面 → 返回默认黑胶唱片图
                with contextlib.suppress(OSError):
                    tmp_cover.unlink(missing_ok=True)
                default_svg = os.path.join(os.path.dirname(__file__), "static", "vinyl.svg")
                if os.path.isfile(default_svg):
                    return FileResponse(default_svg, media_type="image/svg+xml")
                return Response(status_code=404)
            os.replace(tmp_cover, cache_path)
        except Exception:
            with contextlib.suppress(OSError):
                tmp_cover.unlink(missing_ok=True)
            default_svg = os.path.join(os.path.dirname(__file__), "static", "vinyl.svg")
            if os.path.isfile(default_svg):
                return FileResponse(default_svg, media_type="image/svg+xml")
            return Response(status_code=404)

    return FileResponse(str(cache_path), media_type="image/jpeg")


@app.get("/api/music/artist_cover")
async def api_music_artist_cover(artist: str = "") -> Response:
    """获取歌手封面图片（优先 artist.jpg/png，其次 cover.jpg/png）"""
    if not artist:
        return Response(status_code=404)
    music_path = config.get("music_path", "/music")
    artist_dir = Path(music_path) / artist
    # 安全校验：防止 artist 参数包含 ../ 造成路径遍历
    if not _is_safe_path(str(artist_dir)):
        default_svg = os.path.join(os.path.dirname(__file__), "static", "vinyl.svg")
        if os.path.isfile(default_svg):
            return FileResponse(default_svg, media_type="image/svg+xml")
        return Response(status_code=404)
    if not artist_dir.exists() or not artist_dir.is_dir():
        default_svg = os.path.join(os.path.dirname(__file__), "static", "vinyl.svg")
        if os.path.isfile(default_svg):
            return FileResponse(default_svg, media_type="image/svg+xml")
        return Response(status_code=404)
    # 优先查找 artist.jpg（与扫描器逻辑一致），其次 cover.jpg
    for prefix in ("artist", "cover"):
        for ext in (".jpg", ".jpeg", ".png", ".webp"):
            cover_path = artist_dir / f"{prefix}{ext}"
            if cover_path.exists():
                media_type_map = {".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                                  ".png": "image/png", ".webp": "image/webp"}
                return FileResponse(str(cover_path), media_type=media_type_map.get(ext, "image/jpeg"))
    default_svg = os.path.join(os.path.dirname(__file__), "static", "vinyl.svg")
    if os.path.isfile(default_svg):
        return FileResponse(default_svg, media_type="image/svg+xml")
    return Response(status_code=404)


@app.get("/api/music/album_cover")
async def api_music_album_cover(artist: str = "", album: str = "") -> Response:
    """获取专辑封面图片（专辑目录下的 cover.jpg/png）"""
    if not artist or not album:
        return Response(status_code=404)
    music_path = config.get("music_path", "/music")
    album_dir = Path(music_path) / artist / album
    # 安全校验：防止 artist/album 参数包含 ../ 造成路径遍历
    if not _is_safe_path(str(album_dir)):
        default_svg = os.path.join(os.path.dirname(__file__), "static", "vinyl.svg")
        if os.path.isfile(default_svg):
            return FileResponse(default_svg, media_type="image/svg+xml")
        return Response(status_code=404)
    return _serve_cover_from_dir(album_dir)


def _serve_cover_from_dir(directory: Path) -> Response:
    """从目录查找 cover 图片并返回"""
    if not directory.exists() or not directory.is_dir():
        default_svg = os.path.join(os.path.dirname(__file__), "static", "vinyl.svg")
        if os.path.isfile(default_svg):
            return FileResponse(default_svg, media_type="image/svg+xml")
        return Response(status_code=404)
    for ext in (".jpg", ".jpeg", ".png", ".webp"):
        cover_path = directory / f"cover{ext}"
        if cover_path.exists():
            media_type_map = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}
            return FileResponse(str(cover_path), media_type=media_type_map.get(ext, "image/jpeg"))
    # No cover found, return default
    default_svg = os.path.join(os.path.dirname(__file__), "static", "vinyl.svg")
    if os.path.isfile(default_svg):
        return FileResponse(default_svg, media_type="image/svg+xml")
    return Response(status_code=404)


# ===== 音乐库删除与歌手/专辑列表 API =====


@app.get("/api/music/artists")
async def api_music_artists() -> dict:
    """获取歌手列表（名、歌曲数、封面路径）"""
    artists: dict[str, dict] = {}
    for s in scanner.iter_songs():
        name = s.get("artist", "未知歌手") or "未知歌手"
        if name not in artists:
            artists[name] = {"name": name, "song_count": 0, "cover": None}
        artists[name]["song_count"] += 1
        if not artists[name]["cover"]:
            # 尝试从本地取歌手图
            ap = s.get("artist_path", "")
            if ap:
                for ext in [".jpg", ".jpeg", ".png", ".webp"]:
                    p = os.path.join(ap, f"artist{ext}")
                    if os.path.isfile(p):
                        artists[name]["cover"] = p
                        break
    return {"code": 0, "data": sorted(artists.values(), key=lambda x: x["name"].lower())}


@app.get("/api/music/albums")
async def api_music_albums() -> dict:
    """获取专辑列表（名、歌手、歌曲数、封面路径）"""
    albums: dict[str, dict] = {}
    for s in scanner.iter_songs():
        album_name = s.get("album", "未知专辑") or "未知专辑"
        artist = s.get("artist", "") or ""
        key = (album_name, artist)
        if key not in albums:
            albums[key] = {"name": album_name, "artist": artist, "song_count": 0, "cover": None}
        albums[key]["song_count"] += 1
        if not albums[key]["cover"]:
            ap = s.get("album_path", "")
            if ap:
                for ext in [".jpg", ".jpeg", ".png", ".webp"]:
                    p = os.path.join(ap, f"cover{ext}")
                    if os.path.isfile(p):
                        albums[key]["cover"] = p
                        break
    return {"code": 0, "data": sorted(albums.values(), key=lambda x: (x["artist"].lower(), x["name"].lower()))}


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


# ===== P2-3: 元数据 / 封面维护 =====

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


@app.post("/api/music/metadata")
async def api_music_metadata(body: dict) -> dict:
    """P2-3: 手动修正歌曲元数据，可选从在线源补齐封面"""
    filepath = str(body.get("filepath", "") or "")
    if not filepath or not _is_safe_path(filepath):
        return {"code": 1, "msg": "非法文件路径"}
    src = Path(filepath)
    if not src.is_file() or src.suffix.lower() not in _ALLOWED_AUDIO_EXTS:
        return {"code": 1, "msg": "文件不存在或不是支持的音频格式"}

    title = str(body.get("title", "") or "").strip()
    artist = str(body.get("artist", "") or "").strip()
    album = str(body.get("album", "") or "").strip()
    if not (title or artist or album):
        return {"code": 1, "msg": "标题/歌手/专辑至少填写一项"}
    if any(len(x) > 200 for x in (title, artist, album)):
        return {"code": 1, "msg": "标签长度不能超过 200 字符"}

    metadata = {"title": title, "artist": artist, "album": album}

    # 封面补齐：从酷我搜索取封面并嵌入（可选）
    cover_tmp = ""
    if body.get("fetch_cover"):
        try:
            from app.search.kuwo import search as kuwo_search
            kw = f"{artist} {title}".strip()
            results = await kuwo_search(kw, limit=1, search_type="song", skip_formats=True)
            cover_url = results[0].cover if results else ""
            if cover_url and _is_allowed_proxy_host(cover_url):
                client = await _get_proxy_client()
                resp = await client.get(cover_url, timeout=httpx.Timeout(10.0))
                if resp.status_code == 200 and resp.content:
                    tmp_dir = Path("/data/tmp_covers")
                    tmp_dir.mkdir(parents=True, exist_ok=True)
                    cover_tmp = str(tmp_dir / f"{src.stem[:40]}.jpg")
                    with open(cover_tmp, "wb") as f:
                        f.write(resp.content)
        except Exception as e:
            logger.warning(f"[Metadata] 在线封面获取失败（继续只改标签）: {e}")
            cover_tmp = ""

    ok = await asyncio.to_thread(_apply_metadata_sync, str(src), metadata, cover_tmp)
    if cover_tmp:
        with contextlib.suppress(OSError):
            os.remove(cover_tmp)
    if not ok:
        return {"code": 1, "msg": "写入标签失败（文件可能损坏或被占用）"}

    # 重新扫描以刷新索引与展示
    await scanner.scan()
    song = scanner.get_song_by_filepath(str(src))
    return {"code": 0, "msg": "已保存", "data": {"song": song} if song else {}}


@app.delete("/api/music/song")
async def api_music_song_delete(request: Request) -> dict:
    """删除单首歌曲（按 filepath 定位，删文件+歌词），如果歌手目录无音频则删歌手目录"""
    # M-5: body 非 JSON 时给出明确错误而不是 500
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"code": 1, "msg": "请求体必须是 JSON"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"code": 1, "msg": "请求体必须是 JSON 对象"}, status_code=400)
    filepath = body.get("filepath", "")
    # 兼容旧接口：如果没传 filepath 但传了 index，按 index 查找 filepath
    if not filepath and "index" in body:
        songs = scanner.get_songs(limit=5000)
        idx_legacy = body["index"]
        if 0 <= idx_legacy < len(songs):
            filepath = songs[idx_legacy].get("filepath", "")
    return await _delete_song_by_filepath(filepath)


@app.post("/api/music/song/{index}/delete")
async def api_music_song_delete_by_index(index: int) -> dict:
    """[旧接口] 按 index 删除，内部转调 filepath 删除逻辑"""
    songs = scanner.get_songs(limit=5000)
    if index < 0 or index >= len(songs):
        return {"code": 1, "msg": "歌曲索引越界"}
    filepath = songs[index].get("filepath", "")
    if not filepath:
        return {"code": 1, "msg": "歌曲不存在"}
    return await _delete_song_by_filepath(filepath)

@app.post("/api/music/artist/{artist_name}/delete")
async def api_music_artist_delete(artist_name: str) -> dict:
    """删除整个歌手文件夹下的已入索引歌曲（M-9: 不 rmtree 未索引文件）"""
    from urllib.parse import unquote
    name = unquote(artist_name)
    # 校验路径安全性
    artist_dir_path = os.path.join(config.get("music_path", "/music"), name)
    if not _is_safe_path(artist_dir_path):
        return {"code": 1, "msg": "路径不在音乐库范围内，已拒绝删除"}
    songs = scanner.iter_songs()
    # 大歌手目录数百文件的逐个 os.remove 是同步 IO，放入线程避免阻塞事件循环秒级
    files_to_delete = [
        s.get("filepath", "") for s in songs
        if s.get("artist") == name and s.get("filepath")
    ]
    deleted = await asyncio.to_thread(_batch_remove_files, files_to_delete)
    # 清理空目录与附属文件（保留未入索引的新文件，避免误删）
    for s in songs:
        ap = s.get("artist_path", "")
        if ap and s.get("artist") == name and os.path.isdir(ap):
            if _is_safe_path(ap):
                await asyncio.to_thread(_cleanup_dir_after_index_delete, ap)
            else:
                logger.error(f"[API] unsafe artist path: {ap}")
            break
    if deleted > 0:
        await asyncio.to_thread(scanner.remove_artist, name)
        await _fix_play_state_after_delete()  # 检查当前播放是否被删
    return {"code": 0, "msg": f"已删除 {deleted} 首歌曲"}


@app.post("/api/music/album/{album_name}/{artist_name}/delete")
async def api_music_album_delete(album_name: str, artist_name: str) -> dict:
    """删除整个专辑文件夹下的已入索引歌曲（M-9: 不 rmtree 未索引文件）"""
    from urllib.parse import unquote
    aname = unquote(album_name)
    artname = unquote(artist_name)
    # 校验路径安全性
    album_dir_path = os.path.join(config.get("music_path", "/music"), artname, aname)
    if not _is_safe_path(album_dir_path):
        return {"code": 1, "msg": "路径不在音乐库范围内，已拒绝删除"}
    album_dir = ""
    songs = scanner.iter_songs()
    files_to_delete = []
    for s in songs:
        if s.get("album") == aname and s.get("artist") == artname:
            fp = s.get("filepath", "")
            ap = s.get("album_path", "")
            if ap and not album_dir:
                album_dir = ap
            if fp:
                files_to_delete.append(fp)
    # 逐个 os.remove 是同步 IO，放入线程避免阻塞事件循环
    deleted = await asyncio.to_thread(_batch_remove_files, files_to_delete)
    if album_dir and os.path.isdir(album_dir):
        if _is_safe_path(album_dir):
            await asyncio.to_thread(_cleanup_dir_after_index_delete, album_dir)
        else:
            logger.error(f"[API] unsafe album path: {album_dir}")
    # 检查歌手目录是否还有音频（仅清理附属文件与空目录，不整目录删除）
    artist_path = ""
    for s in songs:
        if s.get("artist") == artname:
            artist_path = s.get("artist_path", "")
            break
    if artist_path and os.path.isdir(artist_path):
        if _is_safe_path(artist_path):
            await asyncio.to_thread(_cleanup_dir_after_index_delete, artist_path)
        else:
            logger.error(f"[API] unsafe artist path: {artist_path}")
    if deleted > 0:
        await asyncio.to_thread(scanner.remove_album, aname, artname)
        await _fix_play_state_after_delete()  # 检查当前播放是否被删
    return {"code": 0, "msg": f"已删除 {deleted} 首歌曲"}


@app.get("/api/monitor/status")
async def api_monitor_status() -> dict:
    """获取对话监控状态"""
    if monitor:
        return {"code": 0, "data": monitor.get_status()}
    return {"code": 0, "data": {"is_running": False, "device_count": 0, "message_count": 0}}


@app.get("/api/monitor/messages")
async def api_monitor_messages(limit: int = 50) -> dict:
    """获取对话消息"""
    if monitor:
        msgs = monitor.get_messages(limit=limit)
        return {"code": 0, "data": msgs}
    return {"code": 0, "data": []}


@app.post("/api/device/play")
async def api_device_play(body: dict) -> dict:
    """播放 URL（仅限已勾选设备，自动根据设备型号选择 API 和转码）"""
    try:
        device_id = body.get("device_id", "")
        url = body.get("url", "")
        if not device_id or not url:
            return {"code": 1, "msg": "缺少 device_id 或 url"}
        # L-8: 先做 URL 白名单校验（未登录也拒绝任意地址），只允许本服务流地址或已知音源 CDN
        if not _is_allowed_device_play_url(url):
            return {"code": 1, "msg": "URL 不在允许播放的范围（仅本服务 /api/music/ 或已知音源）"}
        client = await _check_miot()
        # 检查设备是否已勾选
        selections: dict = config.get("device_selections", {})
        if not selections.get(device_id, False):
            return {"code": 1, "msg": "设备未勾选，请在设置中启用"}

        # 自动根据型号决定是否转码
        hardware = await _get_device_hardware(device_id)
        if needs_mp3(hardware) and "/api/music/play/" in url and "?transcode=" not in url:
            url += "?transcode=1"

        # 自动选择播放 API：auto_music_api 开关 + 型号能力（needs_music_api 当前恒 True，保留作扩展点）
        auto_api = config.get("auto_music_api", True)
        if auto_api and needs_music_api(hardware):
            ok = await client.play_music_url(device_id, url)
            return {"code": 0, "data": {"success": ok, "api": "play_music_url", "hardware": hardware}}
        ok = await client.play_url(device_id, url)
        return {"code": 0, "data": {"success": ok, "api": "play_url"}}
    except Exception as e:
        logger.error(f"[API] /api/device/play 播放失败: {e}", exc_info=True)
        return {"code": 1, "msg": str(e)}


@app.post("/api/device/control")
async def api_device_control(body: dict) -> dict:
    """设备控制: play/pause/stop/volume/status（仅限已勾选设备）"""
    try:
        client = await _check_miot()
        device_id = body.get("device_id", "")
        action = body.get("action", "")
        if not device_id or not action:
            return {"code": 1, "msg": "缺少 device_id 或 action"}
        # 检查设备是否已勾选
        selections: dict = config.get("device_selections", {})
        if not selections.get(device_id, False):
            return {"code": 1, "msg": "设备未勾选，请在设置中启用"}

        ok = False
        if action == "play":
            ok = await client.player_play(device_id)
        elif action == "pause":
            ok = await client.player_pause(device_id)
        elif action == "stop":
            ok = await client.player_stop(device_id)
        elif action == "volume":
            vol = body.get("value", 50)
            ok = await client.set_volume(device_id, int(vol))
        elif action == "status":
            status = await client.get_player_status(device_id)
            return {"code": 0, "data": status}

        return {"code": 0, "data": {"success": ok}}
    except Exception as e:
        logger.error(f"[API] /api/device/control 控制失败(action={body.get('action', '?')}): {e}", exc_info=True)
        return {"code": 1, "msg": str(e)}


# ===== 播放器 API =====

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
            client.mark_own_play(device_id)
            if use_music_api:
                ok = await client.play_music_url(device_id, url)
            else:
                ok = await client.play_url(device_id, url)
            if ok:
                play_state._play_start_time = time.monotonic()
                play_state._pause_elapsed = 0.0
                # M-2: 切歌后无条件重置时长（取不到时置 0，进度/seek 走"未知时长"分支）
                play_state.duration = int(song.get("duration") or 0)
                _create_background_task(record_play_history(filepath), "play_history")
            return ok

        real_index = scanner.get_index_by_filepath(filepath)
        if real_index is None:
            logger.warning(f"[Player] 歌曲 filepath 不在扫描器中: {filepath[-60:]}")
            # 不再回落到 song_index（会播放错误歌曲），直接失败并提示
            return False

        # 根据型号决定是否转码
        needs_mp3_flag = needs_mp3(hardware)
        transcode_suffix = "?transcode=1" if needs_mp3_flag else ""
        url = f"{server_host}/api/music/play/{real_index}{transcode_suffix}"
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
            client.mark_own_play(device_id)
            ok = await client.play_music_url(device_id, url)
        else:
            client.mark_own_play(device_id)
            ok = await client.play_url(device_id, url)

        if ok:
            logger.info(f"[Player] UBus 播放命令发送成功: index={song_index} device={device_id[:12]}...")
            play_state._play_start_time = time.monotonic()
            play_state._pause_elapsed = 0.0  # 切歌后重置暂停偏移，避免恢复时回退到旧位置
            # M-2: 切歌时无条件重置时长；取不到时长置 0（前端显示 --:--，seek 拒绝）
            play_state.duration = int(song.get("duration") or 0)
            _create_background_task(record_play_history(filepath), "play_history")
        else:
            logger.error(f"[Player] UBus 播放命令返回失败: index={song_index} device={device_id[:12]}...")
        return ok
    except Exception as e:
        logger.error(f"[Player] 播放异常: {e}", exc_info=True)
        return False


def _parse_player_info(raw: dict) -> dict:
    """解析 UBus player_get_play_status 响应。

    响应格式: {"code":0, "data":{"info":'{"status":1,"play_song_detail":{"position":12000,"duration":240000,"name":"歌名"}}'}}

    Returns:
        {"status": int, "position": int(秒), "duration": int(秒), "name": str}
        status: 1=播放中, 0=空闲/暂停; 解析失败返回 {"status": -1, ...}
    """
    result = {"status": -1, "position": 0, "duration": 0, "name": ""}
    if not isinstance(raw, dict):
        return result
    data = raw.get("data")
    info_str = data.get("info") if isinstance(data, dict) else None
    if not isinstance(info_str, str):
        return result
    try:
        parsed = json.loads(info_str)
    except (json.JSONDecodeError, TypeError, ValueError):
        return result
    if not isinstance(parsed, dict):
        return result
    if "status" in parsed and isinstance(parsed["status"], (int, float)):
        result["status"] = int(parsed["status"])
    detail = parsed.get("play_song_detail")
    if isinstance(detail, dict):
        result["position"] = int(detail.get("position", 0)) // 1000  # ms → s
        result["duration"] = int(detail.get("duration", 0)) // 1000
        result["name"] = str(detail.get("name", "") or detail.get("title", ""))
    return result


@app.get("/api/player/state")
async def api_player_state() -> dict:
    """获取播放器状态，自动感知音箱是否正在独立播放"""
    state = play_state.get_state_dict()
    if state["current_index"] is not None:
        return {"code": 0, "data": state}
    
    # MusicNest 无活动歌单，检测音箱是否正在独立播放（如语音指令发起的播放）
    try:
        device_id = play_state.device_id or await _get_target_device()
        if not device_id:
            return {"code": 0, "data": state}
        
        client = await _check_miot()
        if not client:
            return {"code": 0, "data": state}
        
        raw = await client.get_player_status(device_id)
        if not raw:
            return {"code": 0, "data": state}
        
        info = _parse_player_info(raw)
        if info["status"] != 1:  # 1 = 播放中
            return {"code": 0, "data": state}
        
        duration = info["duration"]
        song_name = info["name"]
        
        # 尝试匹配正在播放的歌曲
        matched_song = None
        matched_index = None
        if song_name:
            # 单次获取快照，避免 iter_songs() 双遍深拷贝
            songs_snapshot = scanner.iter_songs()
            if songs_snapshot:
                results = await asyncio.to_thread(scanner.search, song_name)
                if results:
                    matched_song = results[0]
                    # 找到匹配歌曲在 _songs 中的索引
                    for i, s in enumerate(songs_snapshot):
                        if s.get("title") == matched_song.get("title") and s.get("artist") == matched_song.get("artist"):
                            matched_index = i
                            break
        
        state["is_playing"] = True
        state["duration"] = duration
        state["current_index"] = matched_index  # 未匹配时为 None
        state["song"] = matched_song
        state["playlist_length"] = 0  # 表示非 MusicNest 歌单
        state["source"] = "external"  # 标识音箱独立播放，非 MusicNest 歌单
        
        logger.debug(f"[Player] 检测到音箱独立播放: name={song_name} duration={duration}s matched={matched_song is not None}")
        return {"code": 0, "data": state}
    except Exception as e:
        logger.debug(f"[Player] 检测音箱播放状态失败: {e}")
        return {"code": 0, "data": state}


@app.post("/api/player/play")
async def api_player_play(body: dict) -> dict:
    """播放指定歌曲"""
    song_index = body.get("song_index", 0)
    songs = body.get("songs", None)
    device_id = body.get("device_id", None)

    # 更新歌单（playlist 赋值在锁内，防与语音指令并发修改竞态）
    async with _play_lock:
        if songs and isinstance(songs, list) and len(songs) > 0:
            play_state.playlist = songs
        elif not play_state.playlist:
            # 自动加载全部歌曲
            play_state.playlist = scanner.get_songs(limit=500)

        if not play_state.playlist:
            return {"code": 1, "msg": "播放列表为空"}

        if not isinstance(song_index, int) or song_index < 0 or song_index >= len(play_state.playlist):
            return {"code": 1, "msg": f"歌曲索引越界: {song_index}"}

        play_state.current_index = song_index

        # 确定播放设备
        if device_id:
            play_state.device_id = device_id
        if not play_state.device_id:
            play_state.device_id = await _get_target_device()

        if not play_state.device_id:
            return {"code": 1, "msg": "没有可用的播放设备（请确保设备在线且已勾选）"}

        # 实际播放
        ok = await _play_on_device(play_state.device_id, song_index)
        if ok:
            play_state.is_playing = True
            state = play_state.get_state_dict()
            # 附加转码信息供前端展示进度
            try:
                cur_song = play_state.current_song() or {}
                fp = cur_song.get("filepath", "")
                real_idx = scanner.get_index_by_filepath(fp)
                if real_idx is not None and fp and not fp.lower().endswith('.mp3'):
                    state["transcode_real_index"] = real_idx
                    state["needs_transcode"] = True
                else:
                    state["needs_transcode"] = False
            except Exception:
                state["needs_transcode"] = False
            return {"code": 0, "data": state}
        else:
            play_state.stop_playing()
            return {"code": 1, "msg": "播放指令发送失败"}


@app.post("/api/player/toggle_play")
async def api_player_toggle_play(body: dict) -> dict:
    """切换播放/暂停"""
    device_id = body.get("device_id") or play_state.device_id
    try:
        client = await _check_miot()
        if not device_id:
            return {"code": 1, "msg": "未指定播放设备"}

        async with _play_lock:
            if play_state.is_playing:
                # 暂停：发送 pause 命令，保存已播放时间
                ok = await client.player_pause(device_id)
                if ok:
                    play_state._pause_elapsed = time.monotonic() - play_state._play_start_time
                    play_state.is_playing = False
                    logger.info(f"[Player] 已暂停 (已播放 {play_state._pause_elapsed:.0f}s)")
                else:
                    return {"code": 1, "msg": "暂停指令发送失败"}
            else:
                # 恢复播放：发送 play 命令（从暂停位置继续），回退 _play_start_time
                if play_state.current_index is not None:
                    ok = await client.player_play(device_id)
                    if ok:
                        play_state.is_playing = True
                        # 回退开始时间，使估算从暂停位置继续
                        play_state._play_start_time = time.monotonic() - play_state._pause_elapsed
                        logger.info(f"[Player] 已恢复播放 (从 {play_state._pause_elapsed:.0f}s 继续)")
                    else:
                        return {"code": 1, "msg": "恢复播放失败"}
                else:
                    return {"code": 1, "msg": "没有正在播放的歌曲"}

            return {"code": 0, "data": play_state.get_state_dict()}
    except Exception as e:
        logger.error(f"[API] /api/player/toggle_play 切换播放失败: {e}", exc_info=True)
        return {"code": 1, "msg": str(e)}


@app.post("/api/player/pause")
async def api_player_pause(body: dict = None) -> dict:
    """暂停播放（P1-8: 本机播放接管时用于静音音箱）"""
    device_id = ((body or {}).get("device_id") or play_state.device_id)
    try:
        client = await _check_miot()
        if not device_id:
            return {"code": 1, "msg": "未指定播放设备"}
        async with _play_lock:
            ok = await client.player_pause(device_id)
            if ok and play_state.is_playing:
                play_state._pause_elapsed = time.monotonic() - play_state._play_start_time
                play_state.is_playing = False
        return {"code": 0, "data": {"success": ok}}
    except Exception as e:
        logger.error(f"[API] /api/player/pause 暂停失败: {e}", exc_info=True)
        return {"code": 1, "msg": str(e)}


@app.post("/api/player/next")
async def api_player_next() -> dict:
    """下一曲"""
    # B9: _get_next_index 读取 current_index/playlist 必须在锁内，避免竞态
    async with _play_lock:
        next_idx = play_state._get_next_index()
        # SINGLE 模式下 _get_next_index 返回 None，但用户主动按下一曲时应强制切到下一首
        if next_idx is None and play_state.mode == PlayMode.SINGLE and play_state.playlist:
            nxt = (play_state.current_index or 0) + 1
            if nxt < len(play_state.playlist):
                next_idx = nxt
        if next_idx is None:
            play_state.stop_playing()
            logger.info("[Player] 没有下一曲，播放结束")
            # O7: 空列表引导提示
            return {"code": 0, "data": play_state.get_state_dict(), "msg": "播放列表已结束，可以说「播放XXX」来搜索新歌曲"}

        play_state.current_index = next_idx
        if play_state.device_id:
            ok = await _play_on_device(play_state.device_id, next_idx)
            play_state.is_playing = ok
            if not ok:
                return {"code": 1, "msg": "播放指令发送失败"}
        else:
            play_state.stop_playing()

    return {"code": 0, "data": play_state.get_state_dict()}


@app.post("/api/player/prev")
async def api_player_prev() -> dict:
    """上一曲"""
    # B9: _get_prev_index 读取 current_index 必须在锁内，避免竞态
    async with _play_lock:
        prev_idx = play_state._get_prev_index()
        if prev_idx is None:
            # 重播当前歌曲
            if play_state.current_index is not None and play_state.device_id:
                ok = await _play_on_device(play_state.device_id, play_state.current_index)
                play_state.is_playing = ok
                return {"code": 0, "data": play_state.get_state_dict(), "msg": "已是第一首，重播当前歌曲"}
            return {"code": 0, "data": play_state.get_state_dict(), "msg": "没有上一曲"}

        play_state.current_index = prev_idx
        if play_state.device_id:
            ok = await _play_on_device(play_state.device_id, prev_idx)
            play_state.is_playing = ok
            if not ok:
                return {"code": 1, "msg": "播放指令发送失败"}
        else:
            play_state.stop_playing()

    return {"code": 0, "data": play_state.get_state_dict()}


@app.post("/api/player/mode")
async def api_player_mode(body: dict) -> dict:
    """设置播放模式"""
    mode_str = body.get("mode", "")
    # 支持直接设置或循环切换
    if mode_str == "cycle":
        # 循环切换到下一个模式
        try:
            current_idx = _PLAY_MODE_ORDER.index(play_state.mode)
        except ValueError:
            current_idx = 0
        next_idx = (current_idx + 1) % len(_PLAY_MODE_ORDER)
        async with _play_lock:
            play_state.mode = _PLAY_MODE_ORDER[next_idx]
    else:
        try:
            new_mode = PlayMode(mode_str)
        except ValueError:
            return {"code": 1, "msg": f"无效的播放模式: {mode_str}"}
        async with _play_lock:
            play_state.mode = new_mode

    logger.info(f"[Player] 播放模式: {play_state.mode.value}")
    return {"code": 0, "data": play_state.get_state_dict()}


@app.post("/api/player/playlist")
async def api_player_playlist(body: dict) -> dict:
    """编辑播放列表（P1-4: set / insert / remove / clear）"""
    action = body.get("action", "set")
    async with _play_lock:
        if action == "set":
            songs = body.get("songs", [])
            if not isinstance(songs, list):
                return {"code": 1, "msg": "songs 必须是数组"}
            play_state.playlist = songs
            if play_state.current_index is not None and play_state.current_index >= len(songs):
                play_state.current_index = None
                play_state.stop_playing()
        elif action == "insert":
            # 插入到指定位置（默认插到当前歌曲之后，即"下一首播放"）
            songs = body.get("songs", [])
            if not isinstance(songs, list) or not songs:
                return {"code": 1, "msg": "songs 必须是非空数组"}
            try:
                index = int(body.get("index", (play_state.current_index or 0) + 1))
            except (TypeError, ValueError):
                return {"code": 1, "msg": "index 必须是整数"}
            index = max(0, min(index, len(play_state.playlist)))
            play_state.playlist[index:index] = songs
            if play_state.current_index is not None and index <= play_state.current_index:
                play_state.current_index += len(songs)
        elif action == "remove":
            try:
                index = int(body.get("index", -1))
            except (TypeError, ValueError):
                return {"code": 1, "msg": "index 必须是整数"}
            if index < 0 or index >= len(play_state.playlist):
                return {"code": 1, "msg": "index 越界"}
            play_state.playlist.pop(index)
            if play_state.current_index is not None:
                if index < play_state.current_index:
                    play_state.current_index -= 1
                elif index == play_state.current_index:
                    play_state.current_index = min(
                        play_state.current_index, len(play_state.playlist) - 1
                    ) if play_state.playlist else None
                    if play_state.current_index is None:
                        play_state.stop_playing()
        elif action == "clear":
            play_state.playlist = []
            play_state.current_index = None
            play_state.stop_playing()
        else:
            return {"code": 1, "msg": f"未知操作: {action}"}
    logger.info(f"[Player] 播放列表操作: {action}，当前 {len(play_state.playlist)} 首")
    return {"code": 0, "data": play_state.get_state_dict()}


@app.get("/api/player/progress")
async def api_player_progress() -> dict:
    """获取当前播放进度"""
    if not play_state.is_playing or not play_state.device_id:
        return {"code": 0, "data": {"position": 0, "duration": play_state.duration}}

    try:
        client = await _check_miot()
        if not client:
            return {"code": 0, "data": {"position": 0, "duration": play_state.duration}}

        raw = await client.get_player_status(play_state.device_id)
        if not raw:
            return {"code": 0, "data": {"position": 0, "duration": play_state.duration}}

        info = _parse_player_info(raw)
        position = info["position"]
        duration = info["duration"]

        if duration > 0:
            play_state.duration = duration

        # 本地回退：设备不报告位置时（如播 URL），用本地计时估算
        if position == 0 and play_state._play_start_time > 0:
            elapsed = int(time.monotonic() - play_state._play_start_time)
            # 检测单曲循环：本地 elapsed 接近或超过 duration，但设备 position=0，
            # 说明音箱已循环重新开始，重置 _play_start_time 让本地计时归零
            # 要求 duration > 10（短歌曲不检测循环）且连续多次满足条件才判定，
            # 避免不报告 position 的设备在歌曲末尾误判为循环
            if duration > 10 and elapsed >= duration - 2:
                play_state._loop_zero_count += 1
                if play_state._loop_zero_count >= 2:
                    play_state._play_start_time = time.monotonic()
                    elapsed = 0
                    play_state._loop_zero_count = 0
                    logger.debug("[Player] 检测到单曲循环，重置 _play_start_time")
            else:
                play_state._loop_zero_count = 0
            if duration > 0:
                position = min(elapsed, duration)
            else:
                position = elapsed

        # duration 回退：设备不报告时长时，从歌曲元数据中获取
        final_duration = duration or play_state.duration
        if final_duration <= 0:
            song = play_state.current_song()
            if song:
                sd = song.get("duration", 0)
                if isinstance(sd, (int, float)) and sd > 0:
                    final_duration = int(sd)

        return {"code": 0, "data": {"position": position, "duration": final_duration}}
    except Exception as e:
        logger.error(f"[API] /api/player/progress 获取进度失败: {e}", exc_info=True)
        return {"code": 0, "data": {"position": 0, "duration": play_state.duration}}


# F3: 歌词同步 API
@app.get("/api/lyrics/current")
async def api_lyrics_current(full: bool = False) -> dict:
    """获取当前播放歌曲的歌词同步信息

    根据 play_state 估算当前播放进度，解析 LRC 歌词文件，
    返回当前行+前后3行上下文；full=true 时附带完整歌词行（P0-2 歌词面板）。
    """
    from app.music.lyrics import load_lyrics_file, get_current_lyric, estimate_play_position

    song = play_state.current_song()
    if not song:
        return {"code": 0, "data": {"has_lyrics": False, "current_line": "", "context": []}}

    # 获取歌词文件路径
    lyrics_path = song.get("lyrics_path", "")
    if not lyrics_path:
        # 尝试根据音频文件路径查找歌词
        filepath = song.get("filepath", "")
        if filepath:
            from pathlib import Path
            audio_path = Path(filepath)
            from app.music.scanner import _find_lyrics
            lyrics_path = _find_lyrics(audio_path) or ""

    if not lyrics_path:
        return {"code": 0, "data": {"has_lyrics": False, "current_line": "", "context": []}}

    lyrics = load_lyrics_file(lyrics_path)
    if not lyrics:
        return {"code": 0, "data": {"has_lyrics": False, "current_line": "", "context": []}}

    # 估算当前播放位置
    current_pos = estimate_play_position(
        play_state._play_start_time,
        play_state.duration,
        play_state.is_playing,
        play_state._pause_elapsed,
    )

    result = get_current_lyric(lyrics, current_pos, context_lines=3)
    return {
        "code": 0,
        "data": {
            "has_lyrics": True,
            **result,
            "current_position": round(current_pos, 1),
            "duration": play_state.duration,
        }
    }


@app.get("/api/lyrics/file")
async def api_lyrics_file(filepath: str) -> dict:
    """F3: 获取指定文件的完整歌词（用于歌词页展示）

    Args:
        filepath: 音频文件路径（会自动查找同名 .lrc）
    """
    from app.music.lyrics import load_lyrics_file
    from app.music.scanner import _find_lyrics
    from pathlib import Path

    if not filepath:
        return {"code": 1, "msg": "缺少 filepath 参数"}

    # 路径校验：filepath 是用户可控输入，_find_lyrics 会在其所在目录执行
    # iterdir 并读取匹配的 .lrc/.txt 内容，不校验会泄露音乐库外任意文本文件
    if not _is_safe_path(filepath):
        return {"code": 1, "msg": "路径不在音乐库目录内"}

    audio_path = Path(filepath)
    lrc_path = _find_lyrics(audio_path) or ""
    if not lrc_path:
        return {"code": 0, "data": {"has_lyrics": False, "lines": []}}

    # 双保险：找到的歌词路径也必须在音乐库内（防止符号链接逃逸）
    if not _is_safe_path(lrc_path):
        return {"code": 0, "data": {"has_lyrics": False, "lines": []}}

    lyrics = load_lyrics_file(lrc_path)
    if not lyrics:
        return {"code": 0, "data": {"has_lyrics": False, "lines": []}}

    return {
        "code": 0,
        "data": {
            "has_lyrics": True,
            "lines": [{"time": t, "text": text} for t, text in lyrics],
            "lyrics_path": lrc_path,
        }
    }


@app.post("/api/player/seek")
async def api_player_seek(body: dict) -> dict:
    """跳转到指定位置"""
    if not play_state.device_id:
        return {"code": 1, "msg": "没有活动的播放设备"}
    try:
        position = int(body.get("position", 0))
    except (TypeError, ValueError):
        return {"code": 1, "msg": "position 必须是整数"}
    # seek 边界 clamp：duration 未知(<=0)时拒绝跳转，已知时 clamp 到 [0, duration]，
    # 避免负数/超大值下发给音箱被拒或行为异常
    if play_state.duration <= 0:
        return {"code": 1, "msg": "歌曲时长未知，无法跳转"}
    position = max(0, min(position, play_state.duration))
    try:
        client = await _check_miot()
        ok = await client.seek(play_state.device_id, position)
        return {"code": 0, "data": {"success": ok}}
    except Exception as e:
        logger.error(f"[API] /api/player/seek 跳转失败: {e}", exc_info=True)
        return {"code": 1, "msg": str(e)}


@app.post("/api/player/volume")
async def api_player_volume(body: dict) -> dict:
    """设置音量（M-3: 统一 clamp 到 0-100，非法值返回错误）"""
    raw_volume = body.get("volume", 50)
    try:
        volume = int(raw_volume)
    except (TypeError, ValueError):
        return {"code": 1, "msg": "volume 必须是 0-100 的整数"}
    volume = max(0, min(100, volume))
    try:
        client = await _check_miot()
        if not client:
            return {"code": 1, "msg": "未登录"}
        device_id = play_state.device_id or body.get("device_id", "")
        if not device_id:
            return {"code": 1, "msg": "没有活动的播放设备"}
        ok = await client.set_volume(device_id, volume)
        if ok:
            async with _play_lock:
                play_state.volume = volume
        return {"code": 0, "data": {"success": ok, "volume": volume}}
    except Exception as e:
        logger.error(f"[API] /api/player/volume 设置音量失败: {e}", exc_info=True)
        return {"code": 1, "msg": str(e)}


# ===== 定时器 API =====

@app.post("/api/timer/sleep")
async def api_timer_sleep(body: dict) -> dict:
    """设置睡眠定时

    F5: 支持三种模式
    - body 含 "minutes": 倒计时模式（兼容原有）
    - body 含 "mode": "end_of_song" — 播完当前歌曲后停止
    - body 含 "mode": "end_of_album" — 播完当前专辑后停止
    """
    global _sleep_timer_task, _sleep_timer_mode, _sleep_timer_remaining

    mode = body.get("mode", "")
    if mode in ("end_of_song", "end_of_album"):
        # 智能模式
        if _sleep_timer_task:
            await _safe_cancel(_sleep_timer_task)
        _sleep_timer_mode = mode
        _sleep_timer_remaining = 0
        _sleep_timer_task = asyncio.create_task(_sleep_timer_smart(mode))
        logger.info(f"[Timer] 智能定时设置: mode={mode}")
        return {"code": 0, "data": {"mode": mode}}

    # 默认倒计时模式（M-5: 非法 minutes 不再 500）
    raw_minutes = body.get("minutes", 30)
    try:
        minutes = int(raw_minutes)
    except (TypeError, ValueError):
        return {"code": 1, "msg": "minutes 必须是 1-1440 的整数"}
    if minutes < 1 or minutes > 1440:
        return {"code": 1, "msg": "分钟数需在 1-1440 之间"}
    if _sleep_timer_task:
        await _safe_cancel(_sleep_timer_task)
    _sleep_timer_mode = "duration"
    _sleep_timer_task = asyncio.create_task(_sleep_timer(minutes))
    logger.info(f"[Timer] 睡眠定时设置: {minutes} 分钟")
    return {"code": 0, "data": {"minutes": minutes, "mode": "duration"}}


@app.get("/api/timer/sleep")
async def api_timer_sleep_status() -> dict:
    """获取睡眠定时状态"""
    active = _sleep_timer_task is not None and not _sleep_timer_task.done()
    return {
        "code": 0,
        "data": {
            "active": active,
            "remaining_seconds": _sleep_timer_remaining,
            "mode": _sleep_timer_mode,
        }
    }


@app.post("/api/timer/sleep/cancel")
async def api_timer_sleep_cancel() -> dict:
    """取消睡眠定时"""
    global _sleep_timer_task, _sleep_timer_remaining, _sleep_timer_mode
    if _sleep_timer_task:
        await _safe_cancel(_sleep_timer_task)
        _sleep_timer_task = None
    _sleep_timer_remaining = 0
    _sleep_timer_mode = ""
    return {"code": 0, "msg": "已取消"}


# ===== 闹钟 API =====

@app.post("/api/alarm")
async def api_alarm_create(body: dict) -> dict:
    """创建闹钟"""
    alarm_id = str(uuid.uuid4())[:8]
    # M-5: 非法 hour/minute 不再 500
    try:
        hour = int(body.get("hour", 8))
        minute = int(body.get("minute", 0))
    except (TypeError, ValueError):
        return {"code": 1, "msg": "hour/minute 必须是整数"}
    days = body.get("days", [])  # 0=Mon ... 6=Sun
    song_index = body.get("song_index")
    song_hint = body.get("song_hint", "")

    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return {"code": 1, "msg": "时间格式错误"}
    if not isinstance(days, list) or any((not isinstance(d, int)) or d < 0 or d > 6 for d in days):
        return {"code": 1, "msg": "days 必须是 0-6 的整数数组"}
    if song_index is not None and not isinstance(song_index, int):
        return {"code": 1, "msg": "song_index 必须是整数"}

    task = asyncio.create_task(_alarm_loop(alarm_id, hour, minute, days, song_index))
    _alarm_tasks[alarm_id] = task

    alarm_config = {
        "id": alarm_id, "hour": hour, "minute": minute,
        "days": days, "song_index": song_index, "enabled": True,
        "song_hint": song_hint,
    }
    alarms = config.get("alarms", [])
    alarms.append(alarm_config)
    config.set("alarms", alarms)

    return {"code": 0, "data": alarm_config}


@app.get("/api/alarm")
async def api_alarm_list() -> dict:
    """列出所有闹钟"""
    return {"code": 0, "data": config.get("alarms", [])}


@app.post("/api/alarm/delete")
async def api_alarm_delete(body: dict) -> dict:
    """删除闹钟"""
    alarm_id = body.get("id", "")
    if alarm_id in _alarm_tasks:
        await _safe_cancel(_alarm_tasks[alarm_id])
        _alarm_tasks.pop(alarm_id, None)
    alarms = [a for a in config.get("alarms", []) if a.get("id") != alarm_id]
    config.set("alarms", alarms)
    return {"code": 0}


# ===== 歌单管理 API =====

@app.get("/api/playlist")
async def api_playlist_list() -> dict:
    """获取所有歌单"""
    playlists = config.get("playlists", [])
    return {"code": 0, "data": playlists}


@app.post("/api/playlist")
async def api_playlist_create(body: dict) -> dict:
    """创建歌单 {name}"""
    raw_name = body.get("name", "")
    if not isinstance(raw_name, str):
        return {"code": 1, "msg": "歌单名称必须是字符串"}
    name = raw_name.strip()
    if not name:
        return {"code": 1, "msg": "歌单名称不能为空"}
    playlists = config.get("playlists", [])
    # 检查重名
    for pl in playlists:
        if pl.get("name") == name:
            return {"code": 1, "msg": "同名歌单已存在"}
    playlist_id = str(uuid.uuid4())[:8]
    playlist = {
        "id": playlist_id,
        "name": name,
        "songs": [],
        "created_at": datetime.now().isoformat(),
    }
    playlists.append(playlist)
    config.set("playlists", playlists)
    logger.info(f"[Playlist] 创建歌单: id={playlist_id} name={name}")
    return {"code": 0, "data": playlist}


@app.post("/api/playlist/{playlist_id}")
async def api_playlist_update(playlist_id: str, body: dict) -> dict:
    """更新歌单 {name?, songs?}"""
    playlists = config.get("playlists", [])
    for pl in playlists:
        if pl.get("id") == playlist_id:
            if "name" in body:
                new_name = body["name"].strip()
                # 检查重名（排除自己）
                for pl2 in playlists:
                    if pl2.get("id") != playlist_id and pl2.get("name") == new_name:
                        return {"code": 1, "msg": "同名歌单已存在"}
                pl["name"] = new_name
            if "songs" in body:
                pl["songs"] = body["songs"]
            config.set("playlists", playlists)
            logger.info(f"[Playlist] 更新歌单: id={playlist_id}")
            return {"code": 0, "data": pl}
    return {"code": 1, "msg": "歌单不存在"}


@app.post("/api/playlist/{playlist_id}/delete")
async def api_playlist_delete(playlist_id: str) -> dict:
    """删除歌单"""
    playlists = config.get("playlists", [])
    new_list = [pl for pl in playlists if pl.get("id") != playlist_id]
    if len(new_list) == len(playlists):
        return {"code": 1, "msg": "歌单不存在"}
    config.set("playlists", new_list)
    logger.info(f"[Playlist] 删除歌单: id={playlist_id}")
    return {"code": 0, "msg": "已删除"}


@app.post("/api/playlist/{playlist_id}/add")
async def api_playlist_add_song(playlist_id: str, body: dict) -> dict:
    """向歌单添加歌曲 {filepath}"""
    filepath = body.get("filepath")
    if not filepath:
        return {"code": 1, "msg": "缺少 filepath"}
    filepath = str(filepath)
    playlists = config.get("playlists", [])
    for pl in playlists:
        if pl.get("id") == playlist_id:
            songs = pl.get("songs", [])
            if filepath not in songs:
                songs.append(filepath)
                pl["songs"] = songs
                config.set("playlists", playlists)
                logger.info(f"[Playlist] 添加歌曲: playlist={playlist_id} filepath={filepath[-40:]}")
                return {"code": 0, "data": pl}
            return {"code": 0, "data": pl, "msg": "歌曲已在歌单中"}
    return {"code": 1, "msg": "歌单不存在"}


@app.post("/api/playlist/{playlist_id}/remove")
async def api_playlist_remove_song(playlist_id: str, body: dict) -> dict:
    """从歌单移除歌曲 {filepath}"""
    filepath = body.get("filepath")
    if not filepath:
        return {"code": 1, "msg": "缺少 filepath"}
    filepath = str(filepath)
    playlists = config.get("playlists", [])
    for pl in playlists:
        if pl.get("id") == playlist_id:
            songs = pl.get("songs", [])
            if filepath in songs:
                songs.remove(filepath)
                pl["songs"] = songs
                config.set("playlists", playlists)
                logger.info(f"[Playlist] 移除歌曲: playlist={playlist_id}")
                return {"code": 0, "data": pl}
            return {"code": 0, "data": pl, "msg": "歌曲不在歌单中"}
    return {"code": 1, "msg": "歌单不存在"}


# ===== 配置 API =====

# 不通过 /api/config 返回的敏感字段（serviceToken/ssecurity/passToken 可完全
# 接管小米账号会话，网易云 Cookie 同理；前端不依赖这些值，保存时空值不会覆盖）
_REDACTED_CONFIG_KEYS = (
    "miot_token", "miot_ssecurity", "miot_pass_token",
    "_auth_lp_url", "_auth_device_id", "netease_cookie",
)

# M-8: 凭据与"业务结构化数据"不允许走通用 /api/config 写入——
# 凭据只走 /api/devices/auth 受控流程，歌单/闹钟/设备勾选各有专用端点。
_CONFIG_WRITE_BLOCKED_KEYS = (
    "miot_token", "miot_user_id", "miot_device_id", "miot_ssecurity",
    "miot_pass_token", "device_selections", "voice_commands",
    "playlists", "playlist_sync", "alarms",
)

# 允许 POST 但实际忽略的键（GET 返回体原样回传时用于对齐契约，M-10）
_CONFIG_IGNORED_KEYS = ("version", "netease_cookie")

# Cookie 脱敏哨兵：GET 不回显明文，POST 收到哨兵/空值视为"不修改"
_COOKIE_SENTINEL = "******"

# 数值型配置的取值范围（S-3：拒绝类型正确但语义离谱的值）
_CONFIG_NUM_RANGES = {
    "poll_interval": (0.1, 10.0),
    "media_watcher_interval": (0.1, 10.0),
    "log_lines": (10, 5000),
    "auto_scan_interval": (0, 10080),
    "playlist_sync_interval": (60, 86400),
    "download.max_concurrent": (1, 6),
}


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
    """S-3：按 DEFAULT_CONFIG 递归校验类型，不合法直接 400（副作用前完成）"""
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
                rng = _CONFIG_NUM_RANGES.get(f"{key}.{sub_key}")
                if rng and isinstance(sub_val, (int, float)):
                    if not (rng[0] <= sub_val <= rng[1]):
                        raise HTTPException(
                            status_code=400,
                            detail=f"{key}.{sub_key} 取值需在 {rng[0]}-{rng[1]} 之间",
                        )
        rng = _CONFIG_NUM_RANGES.get(key)
        if rng and isinstance(value, (int, float)):
            if not (rng[0] <= value <= rng[1]):
                raise HTTPException(
                    status_code=400, detail=f"{key} 取值需在 {rng[0]}-{rng[1]} 之间"
                )
        # P2-4: 命名预设只允许内置选项，避免用户手写模板出错
        if key == "download" and isinstance(value, dict) and "naming_preset" in value:
            if value["naming_preset"] not in ("artist_album_title", "artist_title", "title"):
                raise HTTPException(status_code=400, detail="download.naming_preset 取值非法")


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


@app.post("/api/config")
async def api_config(body: dict) -> dict:
    """更新配置"""
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")

    # M-8：凭据/结构化业务数据不允许走通用配置写入
    blocked = [k for k in body if k in _CONFIG_WRITE_BLOCKED_KEYS]
    if blocked:
        raise HTTPException(
            status_code=400,
            detail=f"配置键不允许通过该接口写入: {', '.join(sorted(blocked)[:5])}",
        )

    # S-2：嵌套 netease.cookie 的空值/哨兵值视为"不修改"，避免静默清空已存凭据
    updates = copy.deepcopy(body)
    netease_patch = updates.get("netease")
    if isinstance(netease_patch, dict):
        cookie = netease_patch.get("cookie", None)
        if cookie is None or not str(cookie).strip() or str(cookie).strip() == _COOKIE_SENTINEL:
            netease_patch.pop("cookie", None)
        if not netease_patch:
            updates.pop("netease", None)

    # 兼容旧写法 netease_cookie（顶层字符串），空值同样忽略
    cookie_val = updates.pop("netease_cookie", "")
    if cookie_val and str(cookie_val).strip() not in ("", _COOKIE_SENTINEL):
        updates.setdefault("netease", {})
        if isinstance(updates["netease"], dict):
            updates["netease"]["cookie"] = str(cookie_val).strip()
            logger.info("[Config] 网易云 Cookie 已更新: %d 字符", len(str(cookie_val).strip()))

    # M-10: 兼容旧前端顶层 flac_priority 写法，映射到 download.flac_priority
    legacy_flac = updates.pop("flac_priority", None)
    if legacy_flac is not None:
        updates.setdefault("download", {})
        if isinstance(updates["download"], dict):
            updates["download"]["flac_priority"] = bool(legacy_flac)

    updates.pop("version", None)

    # S-3：先完成全部校验，再落盘（避免"500 但配置已改"的半生效状态）
    _validate_config_updates(updates)

    if "music_path" in updates:
        updates["music_path"] = _validate_music_path(updates["music_path"])

    old_music_path = config.get("music_path", "/music")
    merged = _merge_config_updates(config.get_all(), updates)
    config.update(merged)

    # S-4：music_path 变更后同步扫描器根目录并重建索引
    if "music_path" in updates and updates["music_path"] != old_music_path:
        scanner.set_music_path(updates["music_path"])
        _create_background_task(scanner.scan(), "rescan_after_music_path")

    # 如果更新了定时扫描间隔，实时生效
    if "auto_scan_interval" in updates:
        scanner.set_auto_scan(int(updates["auto_scan_interval"]))

    # 如果更新了语音引擎开关，实时生效
    if "voice_engine_enabled" in updates:
        voice_engine.enabled = bool(updates["voice_engine_enabled"])

    # 如果更新了对话监控开关，实时生效
    if "conversation_monitor_enabled" in updates:
        enabled = bool(updates["conversation_monitor_enabled"])
        if enabled and miot_client:
            if monitor is None or not monitor.is_running:
                await _start_monitor()
                logger.info("[Config] 对话监控已实时启动")
        else:
            if monitor and monitor.is_running:
                await monitor.stop()
                logger.info("[Config] 对话监控已实时停止")

    # 如果更新了 debug_logging，重新设置调试日志
    if "debug_logging" in updates:
        _setup_debug_logging()

    # 轮询间隔 / 轨道2 开关变更后重启监控使其立即生效
    if any(k in updates for k in ("poll_interval", "media_watcher_interval", "media_watcher_enabled")):
        _restart_monitor_if_running()

    return {"code": 0, "data": _redact_config(config.get_all())}


@app.get("/api/config")
async def api_get_config() -> dict:
    """获取配置（凭据字段脱敏，不返回 token/cookie 明文）"""
    return {"code": 0, "data": {**_redact_config(config.get_all()), "version": app.version}}


# ===== 语音指令 CRUD API =====

# H-2: 允许的指令类型（来自 VoiceEngine 优先级表）与参数取值
_KNOWN_VOICE_TYPES = {
    "play_song", "play_playlist", "set_play_mode", "set_volume", "next", "previous",
    "stop", "download_current", "download", "create_alarm", "sleep_timer",
    "sleep_timer_end_song", "sleep_timer_end_album", "cancel_timer",
    "query_current_song", "seek_forward", "seek_backward", "seek_start",
    "play_artist", "play_favorite", "play_recent",
}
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


@app.get("/api/voice/commands")
async def api_voice_commands() -> dict:
    """获取所有语音指令"""
    return {"code": 0, "data": _serialize_commands()}


@app.post("/api/voice/commands")
async def api_voice_add_command(body: dict) -> dict:
    """添加语音指令"""
    _validate_voice_command_payload(body)
    cmd_type = body.get("type")
    keywords = body.get("keywords", [])
    param = body.get("param")
    enabled = body.get("enabled", True)

    cmd = VoiceCommand(type=cmd_type, keywords=keywords, param=param, enabled=enabled)
    voice_engine.add_command(cmd)
    config.set("voice_commands", _serialize_commands())
    logger.info(f"[VoiceCmd] 新增指令: type={cmd_type} keywords={keywords}")
    return {"code": 0, "msg": "添加成功", "data": _serialize_commands()}


@app.put("/api/voice/commands/{index}")
async def api_voice_update_command(index: int, body: dict) -> dict:
    """更新指定索引的语音指令"""
    commands = voice_engine.commands
    if index < 0 or index >= len(commands):
        return {"code": 1, "msg": "索引越界"}

    old = commands[index]
    merged = {
        "type": body.get("type", old.type),
        "keywords": body.get("keywords", old.keywords),
        "param": body.get("param", old.param),
        "enabled": body.get("enabled", old.enabled),
    }
    _validate_voice_command_payload(merged)

    updated = VoiceCommand(**merged)

    all_cmds = voice_engine.commands
    all_cmds[index] = updated
    voice_engine.set_commands(all_cmds)
    config.set("voice_commands", _serialize_commands())
    logger.info(f"[VoiceCmd] 更新指令 [{index}]: type={updated.type}")
    return {"code": 0, "msg": "更新成功", "data": _serialize_commands()}


@app.delete("/api/voice/commands/{index}")
async def api_voice_delete_command(index: int) -> dict:
    """删除指定索引的语音指令"""
    removed = voice_engine.remove_command(index)
    if removed is None:
        return {"code": 1, "msg": "索引越界"}
    config.set("voice_commands", _serialize_commands())
    logger.info(f"[VoiceCmd] 删除指令 [{index}]: type={removed.type}")
    return {"code": 0, "msg": "删除成功", "data": _serialize_commands()}


@app.post("/api/voice/commands/reset")
async def api_voice_reset_commands() -> dict:
    """重置为默认语音指令"""
    voice_engine.set_commands(_default_commands())
    config.set("voice_commands", _serialize_commands())
    logger.info("[VoiceCmd] 已重置为默认指令")
    return {"code": 0, "msg": "重置成功", "data": _serialize_commands()}


@app.get("/api/voice/status")
async def api_voice_status() -> dict:
    """语音引擎状态"""
    return {
        "code": 0,
        "data": {
            "enabled": voice_engine.enabled,
            "total_commands": len(voice_engine.commands),
        },
    }


# ===== 在线搜索 API =====

@app.get("/api/search/online")
async def api_search_online(keyword: str = "", search_type: str = "song", source: str = "all", limit: int = 20) -> dict:
    limit = min(max(limit, 1), 50)
    """在线音乐搜索（酷我 + 网易云）
    search_type: song(歌曲), artist(歌手), album(专辑)
    """
    if not keyword:
        return {"code": 1, "msg": "缺少 keyword", "data": []}

    tasks = []
    if source in ("all", "kuwo"):
        tasks.append(kuwo_search(keyword, limit=limit, search_type=search_type, skip_formats=True))
    if source in ("all", "netease"):
        cookie = config.get("netease", {}).get("cookie", "")
        tasks.append(netease_search(keyword, limit=limit, search_type=search_type, cookie=cookie, skip_formats=True))

    if not tasks:
        return {"code": 1, "msg": "无效的音源", "data": []}

    results_lists = await asyncio.gather(*tasks, return_exceptions=True)

    all_results = []
    for r in results_lists:
        if isinstance(r, list):
            all_results.extend(r)

    # 所有结果全量发送到前端（前端自己按 title|artist 分组合并显示多音源）
    return {"code": 0, "data": [r.to_dict() for r in all_results]}


@app.get("/api/artist/{source}/{artist_id}")
async def api_artist_detail(source: str, artist_id: str) -> dict:
    """获取歌手详情（基本信息 + 热门歌曲 + 专辑列表）"""
    try:
        if source == "kuwo":
            from app.search.kuwo import get_artist_detail as kuwo_artist
            data = await kuwo_artist(artist_id)
        elif source == "netease":
            from app.search.netease import get_artist_detail as netease_artist
            data = await netease_artist(artist_id)
        else:
            return {"code": 1, "msg": f"不支持的音源: {source}"}
        return {"code": 0, "data": data}
    except Exception as e:
        logger.error(f"[Artist] 获取歌手详情失败: {e}", exc_info=True)
        return {"code": 1, "msg": str(e)}


@app.get("/api/album/{source}/{album_id}")
async def api_album_detail(source: str, album_id: str) -> dict:
    """获取专辑详情（基本信息 + 曲目列表）"""
    try:
        if source == "kuwo":
            from app.search.kuwo import get_album_detail as kuwo_album
            data = await kuwo_album(album_id)
        elif source == "netease":
            from app.search.netease import get_album_detail as netease_album
            data = await netease_album(album_id)
        else:
            return {"code": 1, "msg": f"不支持的音源: {source}"}
        return {"code": 0, "data": data}
    except Exception as e:
        logger.error(f"[Album] 获取专辑详情失败: {e}", exc_info=True)
        return {"code": 1, "msg": str(e)}


# ===== 下载队列 API =====

@app.post("/api/download/song")
async def api_download_song(body: dict) -> dict:
    """添加歌曲到下载队列"""
    source = body.get("source", "")
    music_id = body.get("music_id", "")
    title = body.get("title", "")
    artist = body.get("artist", "")
    album = body.get("album", "")
    cover_url = body.get("cover_url", "")
    format_type = body.get("format_type", "flac")

    if not source or not music_id:
        return {"code": 1, "msg": "缺少 source 或 music_id"}

    # FLAC 优先
    if config.get("download", {}).get("flac_priority", True) and format_type != "flac":
        format_type = "flac"

    task_id = f"dl_{uuid.uuid4().hex[:12]}"
    task = await add_task(
        task_id=task_id,
        source=source,
        music_id=music_id,
        title=title or "未知歌曲",
        artist=artist or "未知歌手",
        album=album or "未知专辑",
        cover_url=cover_url or "",
        format_type=format_type,
    )

    stats = await get_download_stats()
    position = stats.get("waiting", 0) + stats.get("loading", 0)

    logger.info(f"[Download] 添加到队列: {task_id} {title} - {artist} [{source}]")
    return {
        "code": 0,
        "data": {
            "task_id": task_id,
            "position_in_queue": position,
        },
    }


@app.post("/api/download/album")
async def api_download_album(body: dict) -> dict:
    """下载整张专辑"""
    source = body.get("source", "")
    album_id = body.get("album_id", "")
    title = body.get("title", "")
    artist = body.get("artist", "")
    album_name = body.get("album", "")
    cover_url = body.get("cover_url", "")
    format_type = body.get("format_type", "flac")

    if not source or not album_id:
        return {"code": 1, "msg": "缺少 source 或 album_id"}

    tracks = []
    if source == "netease":
        from app.search.netease import get_album_tracks
        cookie = config.get("netease", {}).get("cookie", "")
        tracks = await get_album_tracks(album_id, cookie=cookie)
    elif source == "kuwo":
        # P2-5: 酷我整张专辑下载（复用 get_album_detail 的曲目列表）
        from app.search.kuwo import get_album_detail as kuwo_album_detail
        detail = await kuwo_album_detail(album_id)
        tracks = detail.get("tracks", []) if isinstance(detail, dict) else []
        if not album_name:
            album_name = detail.get("name", "") if isinstance(detail, dict) else ""
    else:
        return {"code": 1, "msg": f"暂不支持该音源的专辑下载: {source}"}

    if not tracks:
        return {"code": 1, "msg": "未获取到专辑歌曲"}

    count = 0
    for track in tracks:
        task_id = f"dl_{uuid.uuid4().hex[:12]}"
        await add_task(
            task_id=task_id,
            source=source,
            music_id=track.id.replace(f"{source}_", ""),
            title=track.title,
            artist=track.artist,
            album=track.album,
            cover_url=track.cover or cover_url or "",
            format_type=format_type,
        )
        count += 1

    logger.info(f"[Download] 专辑下载: {album_name} 共 {count} 首已加入队列")
    return {
        "code": 0,
        "data": {"count": count, "album": album_name},
    }


@app.get("/api/download/tasks")
async def api_download_tasks(status: str = "", limit: int = 50, offset: int = 0) -> dict:
    """获取下载任务列表"""
    tasks = await get_tasks(status=status, limit=limit, offset=offset)
    stats = await get_download_stats()
    return {
        "code": 0,
        "data": {
            "tasks": [t.to_dict() for t in tasks],
            "stats": stats,
        },
    }


@app.get("/api/download/stats")
async def api_download_stats() -> dict:
    """获取下载统计"""
    return {"code": 0, "data": await get_download_stats()}


@app.post("/api/download/tasks/{task_id}/retry")
async def api_download_retry(task_id: str) -> dict:
    """重试失败的下载任务"""
    task = await get_task_by_id(task_id)
    if not task:
        return {"code": 1, "msg": "任务不存在"}
    if task.status != "error":
        return {"code": 1, "msg": "只能重试失败的任务"}
    await update_task_status(task_id, "waiting", error_msg="", file_path="")
    logger.info(f"[Download] 重试任务: {task_id}")
    return {"code": 0, "msg": "已重新加入队列"}


@app.post("/api/download/tasks/retry_failed")
async def api_download_retry_failed() -> dict:
    """P2-4: 批量重试所有失败任务"""
    count = await retry_all_failed()
    logger.info(f"[Download] 批量重试失败任务: {count} 个")
    return {"code": 0, "data": {"count": count}}


@app.post("/api/download/tasks/{task_id}/cancel")
async def api_download_cancel(task_id: str) -> dict:
    """P2-4: 取消等待中的下载任务（下载中的任务不可中断）"""
    ok = await cancel_task(task_id)
    if not ok:
        return {"code": 1, "msg": "任务不存在或已在下载中，无法取消"}
    return {"code": 0, "msg": "已取消"}


@app.delete("/api/download/tasks/{task_id}")
async def api_download_delete_task(task_id: str) -> dict:
    """删除下载任务"""
    await delete_task(task_id)
    return {"code": 0, "msg": "已删除"}


@app.post("/api/download/tasks/clear")
async def api_download_clear_tasks(status: str = "success") -> dict:
    """清空下载任务（L-6: 默认只清成功，失败记录需显式 status=error/all）"""
    if status not in ("success", "error", "all"):
        return {"code": 1, "msg": "status 仅支持 success/error/all"}
    await clear_finished_tasks(status)
    return {"code": 0, "msg": "已清空"}


# ===== 歌单监听 API =====

@app.get("/api/playlist-sync")
async def api_playlist_sync_list() -> dict:
    """获取所有监听歌单"""
    playlists = config.get("playlist_sync", [])
    # 补充同步状态
    result = []
    for pl in playlists:
        source = pl.get("source", "")
        pl_id = pl.get("id", "")
        synced = len(await get_synced_ids(source, pl_id))
        pl_copy = dict(pl)
        pl_copy["synced_count"] = synced
        result.append(pl_copy)
    return {"code": 0, "data": result}


@app.post("/api/playlist-sync")
async def api_playlist_sync_add(body: dict) -> dict:
    """添加歌单监听"""
    try:
        source = body.get("source", "netease")
        playlist_url_or_id = body.get("url", "").strip()

        if not playlist_url_or_id:
            return {"code": 1, "msg": "请输入歌单链接或ID"}

        # 从 URL 中提取 ID
        pl_id = playlist_url_or_id
        if "playlist?id=" in playlist_url_or_id:
            import re as _re
            m = _re.search(r"id=(\d+)", playlist_url_or_id)
            if m:
                pl_id = m.group(1)
        elif playlist_url_or_id.isdigit():
            pl_id = playlist_url_or_id

        # 验证歌单
        if source == "netease":
            cookie = config.get("netease", {}).get("cookie", "")
            tracks = await netease_get_playlist_tracks(pl_id, cookie=cookie)
            if not tracks:
                return {"code": 1, "msg": "验证失败，请检查歌单ID是否正确，或Cookie是否有效"}

            # 获取歌单名称（从第一个 track 的 album 信息推断，或直接用 ID）
            pl_name = body.get("name", f"网易云歌单-{pl_id}")
            # 尝试获取歌单名称
            from app.search.netease import _netease_request
            detail = await _netease_request("/playlist/detail", params={"id": pl_id}, cookie=cookie)
            if detail.get("code") == 200:
                pl_name = detail.get("playlist", {}).get("name", pl_name)

            playlist_info = {
                "source": source,
                "id": pl_id,
                "name": pl_name,
                "enabled": True,
                "track_count": len(tracks),
            }
        else:
            return {"code": 1, "msg": "暂不支持该音源的歌单"}

        # 保存到配置
        playlists = config.get("playlist_sync", [])
        # 检查重复
        for pl in playlists:
            if pl.get("source") == source and pl.get("id") == pl_id:
                return {"code": 1, "msg": "该歌单已在监听列表中"}

        playlists.append(playlist_info)
        config.set("playlist_sync", playlists)

        logger.info(f"[PlaylistSync] 添加歌单: {pl_name} ({source}/{pl_id})")
        return {"code": 0, "data": playlist_info}
    except Exception as e:
        logger.exception(f"[PlaylistSync] 添加歌单异常: {e}")
        return {"code": 1, "msg": f"添加歌单失败: {e}"}


def _find_playlist_sync_index(source: str, pl_id: str) -> int:
    """M-11: 用 source+id 定位监听歌单，避免数组下标在列表变动后偏移"""
    playlists = config.get("playlist_sync", [])
    for i, pl in enumerate(playlists):
        if str(pl.get("source", "")) == source and str(pl.get("id", "")) == str(pl_id):
            return i
    return -1


@app.delete("/api/playlist-sync/{source}/{pl_id}")
async def api_playlist_sync_remove(source: str, pl_id: str) -> dict:
    """移除歌单监听（按 source + 歌单 ID 定位）"""
    playlists = config.get("playlist_sync", [])
    idx = _find_playlist_sync_index(source, pl_id)
    if idx < 0:
        return {"code": 1, "msg": "歌单不存在"}
    removed = playlists.pop(idx)
    config.set("playlist_sync", playlists)
    logger.info(f"[PlaylistSync] 移除歌单: {removed.get('name', '')}")
    return {"code": 0, "msg": "已移除"}


@app.post("/api/playlist-sync/{source}/{pl_id}/refresh")
async def api_playlist_sync_refresh(source: str, pl_id: str) -> dict:
    """立即刷新指定歌单（按 source + 歌单 ID 定位，触发同步）"""
    idx = _find_playlist_sync_index(source, pl_id)
    if idx < 0:
        return {"code": 1, "msg": "歌单不存在"}
    playlists = config.get("playlist_sync", [])
    pl = playlists[idx]
    pl_name = pl.get("name", "")

    if source == "netease":
        cookie = config.get("netease", {}).get("cookie", "")
        tracks = await netease_get_playlist_tracks(pl_id, cookie=cookie)
    else:
        return {"code": 1, "msg": "暂不支持该音源"}

    synced = await get_synced_ids(source, pl_id)
    new_tracks = [t for t in tracks if t.id not in synced]

    count = 0
    failed = 0
    flac_priority = config.get("download", {}).get("flac_priority", True)
    fmt = "flac" if flac_priority else "mp3"

    for track in new_tracks:
        task_id = f"{source}_sync_{pl_id}_{track.id}"
        try:
            await add_task(
                task_id=task_id,
                source=source,
                music_id=track.id.replace(f"{source}_", ""),
                title=track.title,
                artist=track.artist,
                album=track.album,
                cover_url=track.cover or "",
                format_type=fmt,
            )
            await record_sync(source, pl_id, track.id)
            count += 1
        except Exception as e:
            failed += 1
            logger.warning(f"[PlaylistSync] 单曲入队失败: {track.id} err={e}")

    # P2-7: 记录最近一次同步时间，供前端展示同步时间线
    pl["last_sync_at"] = time.time()
    pl["last_sync_new"] = count
    config.set("playlist_sync", playlists)

    logger.info(f"[PlaylistSync] 手动同步歌单 [{pl_name}]: 新增 {count} 首待下载")
    return {
        "code": 0,
        "data": {
            "total_tracks": len(tracks),
            "new_tracks": count,
            "synced_tracks": len(synced),
            "failed_tracks": failed,
            "last_sync_at": pl["last_sync_at"],
        },
    }


# ===== 网易云 Cookie 验证 =====

@app.post("/api/netease/verify-cookie")
async def api_netease_verify_cookie(body: dict) -> dict:
    """验证网易云 Cookie（S-2: 未传 cookie 时验证已保存的 Cookie）"""
    cookie = str(body.get("cookie", "") or "").strip()
    if not cookie:
        cookie = (config.get("netease", {}) or {}).get("cookie", "") or ""
    if not cookie:
        return {"code": 1, "msg": "请输入 Cookie"}
    valid = await netease_verify_cookie(cookie)
    if valid:
        return {"code": 0, "msg": "Cookie 有效", "data": {"valid": True}}
    return {"code": 1, "msg": "Cookie 无效，请重新获取", "data": {"valid": False}}
