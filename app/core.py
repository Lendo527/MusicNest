"""musicnest - 共享运行时（配置 / 全局状态 / 兼容导出层）

R6-A10：本模块原先同时承载状态、播放、语音、定时、生命周期与文件/媒体缓存（4400+ 行），
现按职责拆分到 app/core_*.py，本文件只保留：

* 模块头与共享状态（配置、logger、miauth / miot_client / monitor / media_watcher /
  scanner / voice_engine 单例、PlayMode / PlayState 与播放状态持久化）；
* 各拆分模块的显式 re-export（兼容层，`app/routers/*` 与 `main.py` 仍从本模块导入）；
* 语音指令的两张 handler 注册表（装配在拆分模块之后完成）。

拆分模块统一通过 `_core.<name>` 晚绑定访问本模块提供的符号，因此
`core.monitor = None` / `core.miot_client = fake` / `core._sleep_timer_task = task`
这类重绑定与 monkeypatch 语义与拆分前完全一致（行为不变，无业务规则改动）。
路由按域拆分在 app/routers/*，本模块不注册任何路由。
"""

import asyncio
import json
import logging
import os
import time
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Optional

from fastapi import Request
from fastapi.responses import HTMLResponse
from jinja2 import Environment, FileSystemLoader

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
scanner = MusicScanner(
    config.get("music_path", "/music"),
    music_paths=config.get("music_paths", []) or None,
)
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


# ===== R6-A10: 按职责拆分的子模块（core 作为兼容导出层） =====
# 各子模块通过 `_core.<name>` 回引用本模块，因此 re-export 必须在文件末尾。
from app.core_proxy import (
    _online_urls,
    KUWO_HEADERS,
    _PROXY_ALLOWED_HOSTS,
    _PROXY_PRIVATE_PREFIXES,
    _is_allowed_proxy_host,
    _validate_proxy_request_hook,
    _local_addr_cache,
    _local_ip_addresses,
    _is_private_or_linklocal,
    _is_allowed_device_play_url,
    _proxy_client,
    _get_proxy_client,
    _close_proxy_client,
)

from app.core_tasks import (
    _background_tasks,
    _create_background_task,
    _safe_cancel,
    _NativeSuppressor,
    _suppress_native,
)

from app.core_timers import (
    _sleep_timer_task,
    _sleep_timer_remaining,
    _sleep_timer_mode,
    _sleep_timer_target_album,
    _sleep_timer_start_song,
    _sleep_fade_active,
    is_sleep_fading,
    _sleep_fade_out_and_stop,
    _sleep_timer,
    _sleep_timer_smart,
    _alarm_tasks,
    _alarm_fade_in,
    _alarm_loop,
    _restore_alarms,
    _register_alarm,
    _parse_timer_minutes,
    _parse_alarm_from_query,
)

from app.core_voice import (
    _init_voice_engine,
    _serialize_commands,
    _is_voice_cmd_enabled,
    _CN_DIGITS,
    _parse_cn_number,
    _MUTE_WORDS,
    _volume_from_command,
    _parse_volume_argument,
    _match_playlist_by_name,
    _playlist_songs_from_config,
    _ARTIST_BLACKLIST,
    _probe_sleep_timer,
    _probe_sleep_timer_end_song,
    _probe_sleep_timer_end_album,
    _probe_cancel_timer,
    _probe_create_alarm,
    _probe_query_current_song,
    _probe_seek_forward,
    _probe_seek_backward,
    _probe_seek_start,
    _probe_play_artist,
    _STYLE_KEYWORDS,
    _DECADE_CN,
    _QUERY_PREFIX_RE,
    _album_tracks,
    _decade_range,
    _style_tracks,
    _probe_play_album,
    _probe_play_style,
    _run_voice_regex_handlers,
    _on_voice_message,
    _on_native_playback_intercept,
    _smart_resume_playback,
    _voice_dedup,
    _smart_resume_task,
    _schedule_smart_resume,
    _is_cross_device_duplicate,
    VOICE_TYPE_META,
    _KNOWN_VOICE_TYPES,
    _VOICE_MODE_PARAMS,
    _VOICE_VOLUME_PARAMS,
)

from app.core_voice_exec import (
    _play_online_song,
    _voice_speak,
    _play_song_list_on_device,
    _find_song_index_by_hint,
    _exec_sleep_timer,
    _exec_sleep_timer_end,
    _exec_cancel_timer,
    _exec_alarm_from_query,
    _exec_query_current_song,
    _exec_seek,
    _exec_play_artist,
    _play_voice_song_list,
    _exec_play_album,
    _exec_play_style,
    _exec_play_song,
    _exec_next,
    _exec_previous,
    _exec_stop,
    _exec_play_playlist,
    _exec_play_favorite,
    _exec_play_recent,
    _exec_set_play_mode,
    _exec_set_volume,
    _exec_create_alarm,
    _exec_download_current,
    _exec_download,
    _enrich_playlist_metadata,
    _download_via_kuwo,
    _exec_multiroom_play,
    _exec_multiroom_stop,
)

from app.core_playback import (
    _song_key,
    _play_with_verify,
    _play_on_device,
    _parse_player_info,
)

from app.core_lifecycle import (
    _detect_lan_server_host,
    _ensure_server_host,
    lifespan,
    _init_miot_client,
    _monitor_lifecycle_lock,
    _start_media_watcher,
    _start_media_watcher_locked,
    _stop_media_watcher,
    _stop_media_watcher_locked,
    _stop_monitor,
    _stop_monitor_locked,
    _device_refresh_loop,
    _play_state_autosave_loop,
    _start_monitor,
    _start_monitor_locked,
    _miot_init_lock,
    _check_miot,
    _device_list_cache,
    _device_list_cache_at,
    _DEVICE_LIST_CACHE_TTL,
    _hardware_cache,
    _get_device_list,
    _restart_monitor_if_running,
    _do_restart_monitor,
    _get_target_device,
    _get_device_hardware,
)

from app.core_media import (
    TRANSCODE_CACHE_DIR,
    TRANSCODE_CACHE_MAX_BYTES,
    _transcode_locks,
    _transcode_status,
    _TRANSCODE_STATUS_MAX,
    _cleanup_transcode_cache,
    _cleanup_transcode_status_index,
    _ensure_transcode_cached,
    _last_cover_cleanup_at,
    _COVER_CACHE_MAX_BYTES,
    _COVER_CACHE_DIR,
    _NOCOVER_TTL_SEC,
    _COVER_CACHE_VERSION,
    _purge_legacy_cover_markers,
    _cover_cache_key,
    _invalidate_cover_cache,
    _cleanup_cover_cache,
    STATIC_DIR,
    _DEFAULT_COVER_PATH,
    _default_cover_response,
    _serve_cover_from_dir,
)

from app.core_files import (
    _fix_play_state_after_delete,
    _AUDIO_EXTS,
    _is_safe_path,
    _has_audio_files,
    _delete_song_by_filepath,
    _remove_file_sync,
    _batch_remove_files,
    _rmdir_if_empty_sync,
    _ANCILLARY_EXTS,
    _cleanup_dir_after_index_delete,
    _ALLOWED_AUDIO_EXTS,
    _apply_metadata_sync,
)

from app.core_config import (
    _COOKIE_SENTINEL,
    _redact_config,
    _config_type_ok,
    _validate_config_updates,
    _merge_config_updates,
    _validate_music_path,
    _validate_music_paths,
    _validate_voice_command_payload,
)

from app.core_utils import (
    _redact_log_text,
    _app_start_time,
    _is_token_invalid_cached,
    _songs_with_index,
    _find_playlist_sync_index,
)


# 兼容出口：routers / main / 测试从 app.core 导入的全部符号
# A12: 入口模块继续对外暴露这些名字（routers 从 app.core 导入），
# 显式声明为公共 API，避免被静态检查误判为 unused import。
__all__ = [
    # 由本模块转出给 app/routers/* 的符号
    "DEFAULT_CONFIG", "config", "logger", "miauth",
    "miot_client", "monitor", "media_watcher", "scanner",
    "voice_engine", "play_state", "PlayMode", "lifespan",
    "__version__", "_generate_device_id", "netease_search", "netease_verify_cookie",
    "netease_get_playlist_tracks", "kuwo_search", "search_by_keyword", "init_db",
    "add_task", "get_tasks", "get_task_by_id", "get_download_stats",
    "update_task_status", "delete_task", "clear_finished_tasks", "cancel_task",
    "retry_all_failed", "is_synced", "get_synced_ids", "record_sync",
    "toggle_favorite", "get_favorite_filepaths", "is_favorite", "record_play_history",
    "get_history_filepaths", "get_history_entries", "get_history_counts", "download_worker",
    "playlist_sync_worker", "stop_worker", "set_scanner_ref", "song_key",
    "MusicScanner", "MinaHTTPClient", "VoiceCommand", "_online_urls",
    "KUWO_HEADERS", "_PROXY_ALLOWED_HOSTS", "_PROXY_PRIVATE_PREFIXES", "_is_allowed_proxy_host",
    "_validate_proxy_request_hook", "_local_addr_cache", "_local_ip_addresses", "_is_private_or_linklocal",
    "_is_allowed_device_play_url", "_proxy_client", "_get_proxy_client", "_close_proxy_client",
    "_background_tasks", "_create_background_task", "_safe_cancel", "_NativeSuppressor",
    "_suppress_native", "_sleep_timer_task", "_sleep_timer_remaining", "_sleep_timer_mode",
    "_sleep_timer_target_album", "_sleep_timer_start_song", "_sleep_fade_active", "is_sleep_fading",
    "_sleep_fade_out_and_stop", "_sleep_timer", "_sleep_timer_smart", "_alarm_tasks",
    "_alarm_fade_in", "_alarm_loop", "_restore_alarms", "_register_alarm",
    "_parse_timer_minutes", "_parse_alarm_from_query", "_init_voice_engine", "_serialize_commands",
    "_is_voice_cmd_enabled", "_CN_DIGITS", "_parse_cn_number", "_MUTE_WORDS",
    "_volume_from_command", "_parse_volume_argument", "_match_playlist_by_name", "_playlist_songs_from_config",
    "_ARTIST_BLACKLIST", "_probe_sleep_timer", "_probe_sleep_timer_end_song", "_probe_sleep_timer_end_album",
    "_probe_cancel_timer", "_probe_create_alarm", "_probe_query_current_song", "_probe_seek_forward",
    "_probe_seek_backward", "_probe_seek_start", "_probe_play_artist", "_STYLE_KEYWORDS",
    "_DECADE_CN", "_QUERY_PREFIX_RE", "_album_tracks", "_decade_range",
    "_style_tracks", "_probe_play_album", "_probe_play_style", "_run_voice_regex_handlers",
    "_on_voice_message", "_on_native_playback_intercept", "_smart_resume_playback", "_voice_dedup",
    "_smart_resume_task", "_schedule_smart_resume", "_is_cross_device_duplicate", "VOICE_TYPE_META",
    "_KNOWN_VOICE_TYPES", "_VOICE_MODE_PARAMS", "_VOICE_VOLUME_PARAMS", "_play_online_song",
    "_voice_speak", "_play_song_list_on_device", "_find_song_index_by_hint", "_exec_sleep_timer",
    "_exec_sleep_timer_end", "_exec_cancel_timer", "_exec_alarm_from_query", "_exec_query_current_song",
    "_exec_seek", "_exec_play_artist", "_play_voice_song_list", "_exec_play_album",
    "_exec_play_style", "_exec_play_song", "_exec_next", "_exec_previous",
    "_exec_stop", "_exec_play_playlist", "_exec_play_favorite", "_exec_play_recent",
    "_exec_set_play_mode", "_exec_set_volume", "_exec_create_alarm", "_exec_download_current",
    "_exec_download", "_enrich_playlist_metadata", "_download_via_kuwo", "_exec_multiroom_play",
    "_exec_multiroom_stop", "_song_key",
    "_play_with_verify", "_play_on_device", "_parse_player_info", "_detect_lan_server_host",
    "_ensure_server_host", "_init_miot_client", "_monitor_lifecycle_lock", "_start_media_watcher",
    "_start_media_watcher_locked", "_stop_media_watcher", "_stop_media_watcher_locked", "_stop_monitor",
    "_stop_monitor_locked", "_device_refresh_loop", "_play_state_autosave_loop", "_start_monitor",
    "_start_monitor_locked", "_miot_init_lock", "_check_miot", "_device_list_cache",
    "_device_list_cache_at", "_DEVICE_LIST_CACHE_TTL", "_hardware_cache", "_get_device_list",
    "_restart_monitor_if_running", "_do_restart_monitor", "_get_target_device", "_get_device_hardware",
    "TRANSCODE_CACHE_DIR", "TRANSCODE_CACHE_MAX_BYTES", "_transcode_locks", "_transcode_status",
    "_TRANSCODE_STATUS_MAX", "_cleanup_transcode_cache", "_cleanup_transcode_status_index", "_ensure_transcode_cached",
    "_last_cover_cleanup_at", "_COVER_CACHE_MAX_BYTES", "_COVER_CACHE_DIR", "_NOCOVER_TTL_SEC",
    "_COVER_CACHE_VERSION", "_purge_legacy_cover_markers", "_cover_cache_key", "_invalidate_cover_cache",
    "_cleanup_cover_cache", "STATIC_DIR", "_DEFAULT_COVER_PATH", "_default_cover_response",
    "_serve_cover_from_dir", "_fix_play_state_after_delete", "_AUDIO_EXTS", "_is_safe_path",
    "_has_audio_files", "_delete_song_by_filepath", "_remove_file_sync", "_batch_remove_files",
    "_rmdir_if_empty_sync", "_ANCILLARY_EXTS", "_cleanup_dir_after_index_delete", "_ALLOWED_AUDIO_EXTS",
    "_apply_metadata_sync", "_COOKIE_SENTINEL", "_redact_config", "_config_type_ok",
    "_validate_config_updates", "_merge_config_updates", "_validate_music_path",
    "_validate_music_paths", "_validate_voice_command_payload",
    "_redact_log_text", "_app_start_time", "_is_token_invalid_cached", "_songs_with_index",
    "_find_playlist_sync_index", "_CONFIG_ENUM_VALUES", "_CONFIG_IGNORED_KEYS", "_CONFIG_NUM_RANGES",
    "_CONFIG_VALIDATORS", "_REDACTED_CONFIG_KEYS", "MiAuth", "needs_music_api",
    "needs_mp3", "ConversationMonitor", "MediaWatcher", "VoiceEngine",
    "_default_commands", "datetime",
]


# ===== R6-A6: 语音执行链 handler 注册表 =====
# 执行链拆成两组注册表：
#   * 正则前置指令（定时/闹钟/查询/seek/按歌手）：_VOICE_REGEX_HANDLERS
#   * VoiceEngine 匹配指令（play/transport/mode/volume/alarm/download）：_VOICE_EXEC_HANDLERS
# 新增一条语音指令只需实现 handler 并注册一行，不必再往单函数 if/elif 里加分支。
# 沙箱无真机，执行行为由 tests/test_voice_exec.py 的假设备用例做逻辑级回归。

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
    # R6-B9: 全屋语音（默认无关键词，需用户自行添加；未开启多房间时只提示不动作）
    "multiroom_play": _exec_multiroom_play,
    "multiroom_stop": _exec_multiroom_stop,
}
