"""配置管理 - 持久化到 /data/config.yaml"""

import atexit
import copy
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

import yaml


DEFAULT_CONFIG = {
    "server_host": "http://localhost:58092",
    "miot_token": "",
    "miot_user_id": "",
    "miot_device_id": "",
    "miot_ssecurity": "",
    "music_path": os.environ.get("MUSIC_PATH", "/music"),
    "poll_interval": 0.2,                       # 对话轮询间隔（轨道1）— 0.2s 快速捕获
    "conversation_monitor_enabled": True,       # 第二轮 A 档：默认开启拦截链路（可在设备页关闭）
    "media_watcher_enabled": True,              # 轨道2：播放状态高频轮询兜底
    "media_watcher_interval": 0.2,              # 轨道2 轮询间隔（秒）
    # 第二轮 B 档：原生播放识别模式 off=只按旧逻辑 / shadow=只告警不拦截 / enforce=指纹校验并拦截
    "native_guard_mode": "enforce",
    "monitor_device_refresh_interval": 60,      # 设备列表刷新间隔（秒），启动失败/新增设备自愈用
    # 第二轮 D 档：检测到云端原生播放时临时降音量（默认关闭，拦截后自动恢复）
    "tts_duck_enabled": False,
    "tts_duck_volume": 15,
    "log_lines": 200,
    "auto_scan_interval": 0,                    # 自动扫描间隔（分钟）
    "voice_engine_enabled": True,
    "voice_feedback_enabled": False,            # 语音反馈（查询/失败类指令用 TTS 播报，默认关）
    "auto_music_api": True,         # 自动根据设备型号选择播放 API（play_music_url vs play_url）
    "online_only_voice": False,     # 语音指令只走在线播放（不播NAS，避免转码耗时）；web页面点播不受影响
    "debug_logging": True,          # 启用调试日志（输出到 /data/debug.log）
    "aggregate_search_enabled": True,  # 语音搜索聚合酷我+网易云双源
    "preferred_device_id": "",      # 播放器优先使用的设备（空=第一个在线且勾选的设备）
    "device_selections": {},  # deviceID -> bool: 勾选的设备才参与拦截和播放
    "device_aliases": {},     # R4-11: deviceID -> 本地别名（不写回 MiOT，全站统一显示）
    # A9/C2: 事件钩子（可选，默认关闭）。配置后把拦截/下载等事件 POST 到 Home Assistant 等
    "webhook_enabled": False,
    "webhook_url": "",
    # R5-A8/C2: Webhook 硬化——签名 secret、事件类型白名单（空=全部）、loopback 放行开关
    "webhook_secret": "",
    "webhook_events": [],
    "webhook_allow_loopback": False,
    # B2: 睡眠定时淡出时长（秒，0=直接停止）
    "sleep_fade_seconds": 10,
    # R5-A1: 启用的插件音源列表（空=自动启用插件目录下全部插件）
    "search_sources": [],
    # R4-15: 无 .lrc 时是否按 title+artist 在线取歌词（默认关，避免外网请求）
    "online_lyrics_enabled": False,
    "voice_commands": [
        {"type": "play_playlist", "keywords": ["播放歌单", "放歌单", "播放列表"], "enabled": True},
        {"type": "play_song", "keywords": ["播放歌曲", "放歌曲", "我想听", "播放"], "enabled": True},
        {"type": "set_play_mode", "keywords": ["随机播放", "随机模式"], "param": "random", "enabled": True},
        {"type": "set_play_mode", "keywords": ["单曲循环", "循环播放这首"], "param": "single", "enabled": True},
        {"type": "set_play_mode", "keywords": ["列表循环", "循环播放"], "param": "loop", "enabled": True},
        {"type": "set_play_mode", "keywords": ["顺序播放"], "param": "order", "enabled": True},
        {"type": "set_volume", "keywords": ["设置音量", "音量调到", "音量", "声音", "声音调到"], "param": "absolute", "enabled": True},
        {"type": "set_volume", "keywords": ["大声一点", "声音大一点", "音量大一点"], "param": "up", "enabled": True},
        {"type": "set_volume", "keywords": ["小声一点", "声音小一点", "音量小一点"], "param": "down", "enabled": True},
        {"type": "next", "keywords": ["下一首", "切歌", "换一首", "下一曲"], "enabled": True},
        {"type": "previous", "keywords": ["上一首", "上一曲"], "enabled": True},
        {"type": "stop", "keywords": ["停止播放", "停止", "别播了", "关掉音乐", "关闭音乐"], "enabled": True},
        {"type": "download_current", "keywords": ["下载当前歌曲", "下载这首歌", "下载当前", "下载此歌"], "enabled": True},
        {"type": "download", "keywords": ["下载歌曲", "下载"], "enabled": True},
        {"type": "create_alarm", "keywords": ["设置闹钟", "新建闹钟", "添加闹钟"], "enabled": True},
        # 以下指令由 main.py 正则直接匹配（模糊匹配），关键词仅用于前端展示和 enabled 开关
        {"type": "sleep_timer", "keywords": ["分钟后停止", "分钟停止", "定时分钟"], "enabled": True},
        {"type": "sleep_timer_end_song", "keywords": ["播完这首停", "播完这首歌停"], "param": "end_of_song", "enabled": True},
        {"type": "sleep_timer_end_album", "keywords": ["播完专辑停", "播完这张专辑停"], "param": "end_of_album", "enabled": True},
        {"type": "cancel_timer", "keywords": ["取消定时", "取消睡眠定时", "关掉定时"], "enabled": True},
        {"type": "query_current_song", "keywords": ["什么歌", "啥歌", "现在放什么"], "enabled": True},
        {"type": "seek_forward", "keywords": ["快进", "前进"], "enabled": True},
        {"type": "seek_backward", "keywords": ["后退", "倒退"], "enabled": True},
        {"type": "seek_start", "keywords": ["回到开头", "从头开始", "重新开始"], "enabled": True},
        {"type": "play_artist", "keywords": ["播放的歌"], "enabled": True},
        {"type": "play_favorite", "keywords": ["播放我喜欢的", "播放收藏", "我的收藏", "我喜欢的歌"], "enabled": True},
        {"type": "play_recent", "keywords": ["播放最近播放", "最近听的歌", "播放最近添加"], "enabled": True},
    ],
    "alarms": [],
    "playlists": [],  # [{"id", "name", "songs": [索引列表], "created_at"}]
    "playlist_sync": [],  # [{"source", "id", "name", "enabled"}]
    "playlist_sync_interval": 1800,  # 歌单同步间隔（秒）
    "download": {
        "flac_priority": True,  # 优先下载 FLAC 格式
        "max_concurrent": 2,    # 并发下载数（1-6）
        # P2-4: 落盘命名预设
        # artist_album_title=歌手/专辑/歌名（默认）; artist_title=歌手/歌名; title=平铺歌名
        "naming_preset": "artist_album_title",
    },
    "netease": {
        "cookie": "",  # 网易云 Cookie
        "enabled": True,
    },
}

CONFIG_PATH = os.environ.get("CONFIG_PATH", "/data/config.yaml")


class ConfigManager:
    """线程安全的配置管理器，自动持久化到 YAML 文件"""

    def __init__(self, config_path: str = CONFIG_PATH):
        self._config_path = config_path
        self._lock = threading.Lock()
        # 防抖保存的 timer 和 lock 改为实例变量，避免多实例共享同一 timer 导致互相取消
        self._save_timer: threading.Timer | None = None
        self._save_lock = threading.Lock()
        # 文件写入互斥：timer 线程的 _save 与 flush_save 的 _save 可能并发执行，
        # pid+毫秒时间戳的 tmp 文件名在多线程同毫秒下会重名，两个 writer
        # 交错写同一 tmp 后各自 os.replace 会导致配置文件损坏
        self._file_lock = threading.Lock()
        # C1: 深拷贝避免 DEFAULT_CONFIG 被永久污染
        self._data: dict[str, Any] = copy.deepcopy(DEFAULT_CONFIG)
        try:
            self._load()
        except Exception as e:
            logging.getLogger("musicnest.config").warning(
                "[Config] 配置加载失败，使用默认配置: %s", e
            )
        if not Path(self._config_path).exists():
            try:
                self._save()
            except Exception as e:
                logging.getLogger("musicnest.config").warning(
                    "[Config] 默认配置保存失败，使用内存配置: %s", e
                )

    def _deep_merge(self, default: dict, loaded: dict) -> dict:
        """递归合并：loaded 覆盖 default，对 dict 子键递归合并"""
        result = copy.deepcopy(default)
        for key, val in loaded.items():
            if key in result and isinstance(result[key], dict) and isinstance(val, dict):
                result[key] = self._deep_merge(result[key], val)
            else:
                result[key] = val
        return result

    def _load(self) -> None:
        """从文件加载配置，不存在则创建默认配置"""
        path = Path(self._config_path)
        if path.exists():
            try:
                with open(path, "r", encoding="utf-8") as f:
                    loaded = yaml.safe_load(f) or {}
                with self._lock:
                    self._data = self._deep_merge(dict(DEFAULT_CONFIG), loaded)
            except Exception as e:
                logging.getLogger("musicnest.config").warning(
                    "[Config] 配置文件加载失败，使用默认配置: %s", e
                )
        else:
            self._save()

    def _save(self) -> None:
        """保存配置到文件（原子写入）"""
        path = Path(self._config_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            data = copy.deepcopy(self._data)
        with self._file_lock:
            # pid+线程id+时间戳的唯一临时文件名，避免并发写入时同名冲突
            tmp_path = path.parent / (
                f"config.{os.getpid()}.{threading.get_ident()}.{int(time.time() * 1000)}.tmp"
            )
            try:
                with open(tmp_path, "w", encoding="utf-8") as f:
                    yaml.safe_dump(data, f, allow_unicode=True, default_flow_style=False)
                # 配置含小米 serviceToken/ssecurity/passToken 与网易云 Cookie，
                # 收紧到仅属主可读写（rename 保留 inode 权限，最终文件同为 0600）
                try:
                    os.chmod(tmp_path, 0o600)
                except OSError:
                    pass
                os.replace(str(tmp_path), str(path))  # 原子替换
            except Exception as e:
                logging.getLogger("musicnest.config").error(
                    "[Config] 配置保存失败: %s", e
                )
                if tmp_path.exists():
                    try:
                        tmp_path.unlink()
                    except Exception:
                        pass

    def _schedule_save(self) -> None:
        """防抖保存：延迟 500ms 合并多次写入，避免高频调用时频繁写文件"""
        with self._save_lock:
            if self._save_timer is not None:
                self._save_timer.cancel()
            self._save_timer = threading.Timer(0.5, self._save)
            self._save_timer.daemon = True
            self._save_timer.start()

    def flush_save(self) -> None:
        """立即刷新待保存的配置（用于进程退出前调用）"""
        with self._save_lock:
            if self._save_timer is not None:
                self._save_timer.cancel()
                self._save_timer = None
        self._save()

    def get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            val = self._data.get(key, default)
            if isinstance(val, (list, dict)):
                return copy.deepcopy(val)
            return val

    def set(self, key: str, value: Any) -> None:
        # M1: 先更新内存后持久化，_save 失败时内存已改但文件未持久化（接受此语义，避免回滚引入复杂性）
        # H1: 深拷贝入参，避免外部对象与配置内部状态共享引用
        with self._lock:
            self._data[key] = copy.deepcopy(value)
        self._schedule_save()

    def update(self, updates: dict[str, Any]) -> None:
        # M1: 先更新内存后持久化，_save 失败时内存已改但文件未持久化（接受此语义，避免回滚引入复杂性）
        # H1: 深拷贝入参，避免外部对象与配置内部状态共享引用
        with self._lock:
            for k, v in updates.items():
                self._data[k] = copy.deepcopy(v)
        self._schedule_save()

    def get_all(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._data)

    @property
    def miot_token(self) -> str:
        return self.get("miot_token", "")

    @miot_token.setter
    def miot_token(self, value: str) -> None:
        self.set("miot_token", value)

    @property
    def miot_user_id(self) -> str:
        return self.get("miot_user_id", "")

    @miot_user_id.setter
    def miot_user_id(self, value: str) -> None:
        self.set("miot_user_id", value)

    def is_miot_configured(self) -> bool:
        """检查小米账号是否已配置"""
        return bool(self.miot_token and self.miot_user_id)


# 全局单例
config = ConfigManager()

atexit.register(config.flush_save)
