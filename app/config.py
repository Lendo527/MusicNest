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


# ===== R6-A7: 配置单一事实源 =====
# CONFIG_SCHEMA 描述每个键的默认值 / 范围 / 枚举 / 脱敏 / 禁写 / 忽略 / 特殊校验：
#   default       默认值（dict 型键改用 fields，由子键默认值组装）
#   range         数值范围（含嵌套键，写成 "父.子"）
#   enum          枚举合法值
#   redact        不通过 GET /api/config 返回明文
#   write_blocked 不允许走通用 /api/config 写入（凭据/结构化业务数据）
#   ignore        GET 派生字段或历史键，POST 时忽略
#   validator     额外校验器名（当前只有 webhook_url）
# DEFAULT_CONFIG、脱敏/禁写/忽略三张 key 元组、范围/枚举表全部由本表派生，
# 新增配置键只改这一处（core._validate_config_updates 也读这里的元数据）。
_NO_DEFAULT = object()

CONFIG_SCHEMA: dict[str, dict] = {
    "server_host": {"default": "http://localhost:58092"},
    "miot_token": {"default": "", "redact": True, "write_blocked": True},
    "miot_user_id": {"default": "", "write_blocked": True},
    "miot_device_id": {"default": "", "write_blocked": True},
    "miot_ssecurity": {"default": "", "redact": True, "write_blocked": True},
    # 历史凭据：不在 DEFAULT_CONFIG 中，但需要脱敏/禁写
    "miot_pass_token": {"redact": True, "write_blocked": True},
    "music_path": {"default": os.environ.get("MUSIC_PATH", "/music")},
    # R6-B8: 多音乐根目录（空=沿用 music_path 单根；非空时 music_path 始终同步为第一项）
    "music_paths": {"default": []},
    "poll_interval": {"default": 0.2, "range": (0.1, 10.0)},  # 对话轮询间隔（轨道1）
    "conversation_monitor_enabled": {"default": True},  # 第二轮 A 档：默认开启拦截链路
    "media_watcher_enabled": {"default": True},         # 轨道2：播放状态高频轮询兜底
    "media_watcher_interval": {"default": 0.2, "range": (0.1, 10.0)},
    # 第二轮 B 档：原生播放识别模式 off=只按旧逻辑 / shadow=只告警不拦截 / enforce=指纹校验并拦截
    "native_guard_mode": {"default": "enforce", "enum": ("off", "shadow", "enforce")},
    "monitor_device_refresh_interval": {"default": 60, "range": (20, 600)},
    # 第二轮 D 档：检测到云端原生播放时临时降音量（默认关闭，拦截后自动恢复）
    "tts_duck_enabled": {"default": False},
    "tts_duck_volume": {"default": 15, "range": (0, 100)},
    "log_lines": {"default": 200, "range": (10, 5000)},
    "auto_scan_interval": {"default": 0, "range": (0, 10080)},  # 自动扫描间隔（分钟）
    "voice_engine_enabled": {"default": True},
    "voice_feedback_enabled": {"default": False},  # 语音反馈（查询/失败类指令用 TTS 播报）
    "auto_music_api": {"default": True},  # 自动按设备型号选择 play_music_url / play_url
    "online_only_voice": {"default": False},  # 语音指令只走在线播放
    "debug_logging": {"default": True},  # 输出到 /data/debug.log
    "aggregate_search_enabled": {"default": True},  # 语音搜索聚合酷我+网易云双源
    "preferred_device_id": {"default": ""},  # 播放器优先设备（空=第一个在线且勾选的设备）
    "device_selections": {"default": {}, "write_blocked": True},  # deviceID -> bool
    "device_aliases": {"default": {}},  # R4-11: deviceID -> 本地别名
    # R6-B9: 多房间同步播放（默认关闭；关闭时单设备行为完全不变）
    "multiroom_enabled": {"default": False},
    # 分组结构：["id","devices"] 等结构化数据只能走 /api/multiroom/groups
    "multiroom_groups": {"default": [], "write_blocked": True},
    "multiroom_sync_interval": {"default": 5, "range": (2, 60)},  # 设备状态轮询间隔（秒）
    # A9/C2: 事件钩子（可选，默认关闭）
    "webhook_enabled": {"default": False},
    "webhook_url": {"default": "", "validator": "webhook_url"},
    # R5-A8/C2: Webhook 硬化——签名 secret、事件类型白名单（空=全部）、loopback 放行开关
    "webhook_secret": {"default": "", "redact": True},
    "webhook_events": {"default": []},
    "webhook_allow_loopback": {"default": False},
    # B2: 睡眠定时淡出时长（秒，0=直接停止）
    "sleep_fade_seconds": {"default": 10, "range": (0, 60)},
    # R6-C4: 事件 → 音箱 TTS 播报（默认关闭；quiet_hours 形如 "23:00-08:00"）
    "event_tts_enabled": {"default": False},
    "event_tts_events": {"default": []},
    "event_tts_min_priority": {"default": "normal", "enum": ("low", "normal", "high")},
    "event_tts_quiet_hours": {"default": ""},
    "event_tts_target_device": {"default": ""},
    "event_tts_cooldown": {"default": 20, "range": (0, 3600)},
    "event_tts_skip_when_playing": {"default": True},
    # R6-C6: MQTT 双向（可选，默认关闭；paho-mqtt 为可选依赖，未安装时功能禁用）
    "mqtt_enabled": {"default": False},
    "mqtt_host": {"default": ""},
    "mqtt_port": {"default": 1883, "range": (1, 65535)},
    "mqtt_tls": {"default": False},
    "mqtt_topic_prefix": {"default": "musicnest"},
    "mqtt_username": {"default": ""},
    "mqtt_password": {"default": "", "redact": True},
    # R6-B5: 智能歌单规则（结构化业务数据，只能走专用接口写入）
    "smart_playlists": {"default": [], "write_blocked": True},
    # R5-A1: 启用的插件音源列表（空=自动启用插件目录下全部插件）
    "search_sources": {"default": []},
    # R4-15: 无 .lrc 时是否按 title+artist 在线取歌词
    "online_lyrics_enabled": {"default": False},
    "voice_commands": {"default": [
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
        # 以下指令由 core.py 正则直接匹配（模糊匹配），关键词仅用于前端展示和 enabled 开关
        {"type": "sleep_timer", "keywords": ["分钟后停止", "分钟停止", "定时分钟"], "enabled": True},
        {"type": "sleep_timer_end_song", "keywords": ["播完这首停", "播完这首歌停"], "param": "end_of_song", "enabled": True},
        {"type": "sleep_timer_end_album", "keywords": ["播完专辑停", "播完这张专辑停"], "param": "end_of_album", "enabled": True},
        {"type": "cancel_timer", "keywords": ["取消定时", "取消睡眠定时", "关掉定时"], "enabled": True},
        {"type": "query_current_song", "keywords": ["什么歌", "啥歌", "现在放什么"], "enabled": True},
        {"type": "seek_forward", "keywords": ["快进", "前进"], "enabled": True},
        {"type": "seek_backward", "keywords": ["后退", "倒退"], "enabled": True},
        {"type": "seek_start", "keywords": ["回到开头", "从头开始", "重新开始"], "enabled": True},
        {"type": "play_artist", "keywords": ["播放的歌"], "enabled": True},
        # R6-B7: 正则匹配，关键词只用于前端展示/启停
        {"type": "play_album", "keywords": ["播放专辑", "播放唱片"], "enabled": True},
        {"type": "play_style", "keywords": ["播放80年代", "来点摇滚"], "enabled": True},
        {"type": "play_favorite", "keywords": ["播放我喜欢的", "播放收藏", "我的收藏", "我喜欢的歌"], "enabled": True},
        {"type": "play_recent", "keywords": ["播放最近播放", "最近听的歌", "播放最近添加"], "enabled": True},
    ], "write_blocked": True},
    "alarms": {"default": [], "write_blocked": True},
    "playlists": {"default": [], "write_blocked": True},  # [{"id", "name", "songs", "created_at"}]
    "playlist_sync": {"default": [], "write_blocked": True},
    "playlist_sync_interval": {"default": 1800, "range": (60, 86400)},
    "download": {"fields": {
        "flac_priority": {"default": True},          # 优先下载 FLAC
        "max_concurrent": {"default": 2, "range": (1, 6)},
        # P2-4: 落盘命名预设
        "naming_preset": {
            "default": "artist_album_title",
            "enum": ("artist_album_title", "artist_title", "title"),
        },
    }},
    "netease": {"fields": {
        "cookie": {"default": ""},   # 网易云 Cookie（GET 侧单独脱敏）
        "enabled": {"default": True},
    }},
    # 历史/派生键：读取时允许，但不写入配置文件
    "netease_cookie": {"redact": True, "ignore": True},
    "_auth_lp_url": {"redact": True},
    "_auth_device_id": {"redact": True},
    "version": {"ignore": True},
    "netease_cookie_set": {"ignore": True},
    "webhook_secret_set": {"ignore": True},
    "_device_autoselect_done": {"ignore": True},
    "_device_autoselect_user_id": {"ignore": True},
}


def _build_default_config() -> dict[str, Any]:
    """由 CONFIG_SCHEMA 生成 DEFAULT_CONFIG（dict 型键由 fields 组装）"""
    out: dict[str, Any] = {}
    for key, spec in CONFIG_SCHEMA.items():
        if "fields" in spec:
            out[key] = {
                sub_key: copy.deepcopy(sub_spec["default"])
                for sub_key, sub_spec in spec["fields"].items()
            }
            continue
        default = spec.get("default", _NO_DEFAULT)
        if default is _NO_DEFAULT:
            continue
        out[key] = copy.deepcopy(default)
    return out


def _iter_schema_specs():
    """遍历顶层与嵌套键（嵌套键名为 "父.子"）"""
    for key, spec in CONFIG_SCHEMA.items():
        yield key, spec
        for sub_key, sub_spec in spec.get("fields", {}).items():
            yield f"{key}.{sub_key}", sub_spec


DEFAULT_CONFIG = _build_default_config()

# 脱敏 / 禁写 / 忽略三张 key 元组由 schema 派生（core 直接引用，不再维护副本）
REDACTED_CONFIG_KEYS = tuple(k for k, s in CONFIG_SCHEMA.items() if s.get("redact"))
CONFIG_WRITE_BLOCKED_KEYS = tuple(k for k, s in CONFIG_SCHEMA.items() if s.get("write_blocked"))
CONFIG_IGNORED_KEYS = tuple(k for k, s in CONFIG_SCHEMA.items() if s.get("ignore"))

# 数值范围 / 枚举 / 特殊校验（含嵌套键）
CONFIG_NUM_RANGES = {
    name: tuple(spec["range"]) for name, spec in _iter_schema_specs() if "range" in spec
}
CONFIG_ENUM_VALUES = {
    name: tuple(spec["enum"]) for name, spec in _iter_schema_specs() if "enum" in spec
}
CONFIG_VALIDATORS = {
    name: spec["validator"] for name, spec in _iter_schema_specs() if "validator" in spec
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
            # R6-B8: 旧配置只有 music_path 时自动迁移出 music_paths（并落盘一次）
            try:
                if self._normalize_music_roots():
                    self._save()
            except Exception as e:
                logging.getLogger("musicnest.config").warning(
                    "[Config] music_paths 迁移失败（沿用内存值）: %s", e
                )
        else:
            self._save()

    def _normalize_music_roots(self) -> bool:
        """R6-B8: 保持 music_path 与 music_paths 一致，返回是否发生迁移

        * music_paths 为空 → 用 music_path 作为唯一根（旧配置自动迁移）；
        * music_paths 非空 → music_path 同步为第一项（下载/磁盘统计等旧逻辑仍可用）。
        """
        with self._lock:
            raw_roots = self._data.get("music_paths") or []
            if not isinstance(raw_roots, list):
                raw_roots = []
            roots = [str(p).strip() for p in raw_roots if str(p).strip()]
            primary = str(self._data.get("music_path") or "").strip()
            changed = False
            if not roots and primary:
                roots = [primary]
                changed = True
            if roots and primary != roots[0]:
                self._data["music_path"] = roots[0]
                changed = True
            if raw_roots != roots:
                self._data["music_paths"] = roots
                changed = True
            return changed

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

    def music_roots(self) -> list[str]:
        """R6-B8: 当前生效的音乐根目录列表（music_paths 优先，空则回退 music_path）"""
        with self._lock:
            roots = [str(p).strip() for p in (self._data.get("music_paths") or []) if str(p).strip()]
            if roots:
                return roots
            primary = str(self._data.get("music_path") or "").strip()
            return [primary] if primary else []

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
