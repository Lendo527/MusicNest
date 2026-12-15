"""媒体状态监控器（轨道2） - 高频轮询设备播放状态，检测原生播放。

设计动机：
    轨道1（对话轮询）的延迟在 0.7~2.5s，加上小米服务器写入对话记录的延迟，
    小爱原生播放可能已经响 1~2 秒。本模块通过 200ms 高频轮询
    player_get_play_status，发现"非 MusicNest 下发"的起播时，立即 stop_all_media
    并反查对话记录触发拦截。

第二轮（REVIEW-2026-12-15 round2）改进：
    * V-1：不再用 handled 过滤拦截——是否 stop 取决于"内容是否我们下发的"，
      handled 只用于避免同一 query 被两个轨道重复执行
    * V-2：除 status 0→1 外，status 恒为 1 但 play_song_detail 指纹变化也视为原生起播
    * V-3：15s 自播窗口升级为"窗口 + 曲目指纹校验"，指纹不一致立即按原生处理
    * V-4：拦截冷却按 (设备, query/指纹) 维度去重，不再共享 5s 冷却
    * V-10：status 兼容 "1" / {"value":1} 等字符串/嵌套形态
    * V-11：支持运行期设备增补（update_devices），status 暴露 last_error
    * B 档：native_guard_mode = off / shadow / enforce（默认 enforce）
"""

import asyncio
import json
import logging
import re
import time
from enum import Enum
from typing import Awaitable, Callable, Optional

from app.miot.client import MinaHTTPClient

logger = logging.getLogger(__name__)

# 默认轮询间隔（秒）— 200ms 平衡了响应速度和服务器压力
DEFAULT_WATCH_INTERVAL = 0.2

# "自己触发的播放"判定窗口（秒）— 15 秒
# 覆盖 mark_own_play(UBus响应后) → 设备请求URL → 转码(首次5-8s) → 缓冲启动播放
OWN_PLAY_WINDOW_SEC = 15.0

# 曲目指纹比较的时长容差（秒）— 音箱回报的 duration 常与 ffprobe 有 ±1s 误差
OWN_TRACK_DURATION_TOLERANCE = 3.0

# 反查对话记录的窗口（秒）— 30 秒，覆盖转码+播放启动的全流程
RECENT_QUERY_WINDOW_SEC = 30.0

# 连续失败多少次后暂停 watcher
MAX_CONSECUTIVE_FAILURES = 20

# 连续失败暂停后的冷却时间（秒）— 冷却结束后重置计数器重试
FAILURE_COOLDOWN_SEC = 60.0

# 拦截冷却时间（秒）— 同一 (设备, query/指纹) 维度内防止重复触发
INTERCEPT_COOLDOWN_SEC = 5.0

# 空闲降频条件：近 N 秒没有任何语音事件才降频（V-8/B⑤）
VOICE_ACTIVE_WINDOW_SEC = 30.0

# 单次状态请求超时（秒）— 避免单个 UBus 卡住整轮轮询（V-8）
STATUS_TIMEOUT_SEC = 3.0

VALID_GUARD_MODES = ("off", "shadow", "enforce")


class DevicePlayState(Enum):
    """设备播放状态机"""
    IDLE = "idle"             # status=0 或解析失败
    OWN_PLAYING = "own"       # status=1 且 musicnest 自己触发
    NATIVE_PLAYING = "native" # status=1 且非自己触发（小爱原生播放）


# 拦截回调类型: async func(device_id, query) -> None
# query 是反查到的最近对话 query（可能为 None 表示没查到）
InterceptCallback = Callable[[str, Optional[str]], Awaitable[None]]


def _normalize_title(text: str) -> str:
    """归一化曲名：去空白/标点/大小写差异，用于指纹比较"""
    return re.sub(r"[\s\-_.,，。·・()（）\[\]【】'\"!！?？/]", "", (text or "")).lower()


class MediaWatcher:
    """播放状态监控器（轨道2：反应层）

    高频轮询设备播放状态，检测小爱原生播放并立即拦截。
    职责：快速反应，作为轨道1 的兜底。
    """

    def __init__(
        self,
        client: MinaHTTPClient,
        monitor: Optional[object] = None,
        poll_interval: float = DEFAULT_WATCH_INTERVAL,
    ):
        self._client = client
        self._monitor = monitor  # 用于反查最近对话
        self._poll_interval = max(0.1, min(5.0, poll_interval))

        self._enabled = False
        self._task: Optional[asyncio.Task] = None

        # 每设备状态
        self._device_states: dict[str, DevicePlayState] = {}
        self._device_selected: dict[str, bool] = {}  # device_id -> 是否勾选
        self._last_status: dict[str, int] = {}  # device_id -> 上次 status 值
        self._last_fingerprint: dict[str, str] = {}  # device_id -> 上次曲目指纹

        # 拦截回调列表
        self._intercept_callbacks: list[tuple[str, InterceptCallback]] = []

        # 拦截冷却（按 (device_id, query 或指纹) 维度，避免不同指令共享冷却）
        self._last_intercept_key: dict[tuple[str, str], float] = {}

        # 连续失败计数（用于自动暂停）
        self._consecutive_failures: dict[str, int] = {}

        # 连续失败暂停时间戳（用于冷却后重试）
        self._paused_at: dict[str, float] = {}

        # 首轮预热标志（per-device：首次读取只记录状态，不触发拦截）
        self._device_initialized: dict[str, bool] = {}

        # M-4: 勾选状态刷新时间戳（节流用）
        self._last_selection_refresh: float = 0.0

        # P2V-11: 最近一次设备/轮询错误，供 /api/monitor/status 观测
        self._last_error: str = ""

        # P2V-10: 已提示过"原始 info 解析异常"的设备，避免刷屏
        self._parse_warned: set[str] = set()

    @property
    def is_running(self) -> bool:
        # 校验 task 存活：循环意外退出后 _enabled 仍为 True，不检查 done() 会误报运行中
        return self._enabled and self._task is not None and not self._task.done()

    def register_intercept_callback(self, name: str, cb: InterceptCallback) -> None:
        """注册拦截回调（去重名称）"""
        self._intercept_callbacks = [(n, c) for n, c in self._intercept_callbacks if n != name]
        self._intercept_callbacks.append((name, cb))

    def unregister_intercept_callback(self, name: str) -> None:
        self._intercept_callbacks = [(n, c) for n, c in self._intercept_callbacks if n != name]

    def _guard_mode(self) -> str:
        """读取 native_guard_mode（off/shadow/enforce），非法值回落 enforce"""
        try:
            from app.config import config as app_config
            mode = str(app_config.get("native_guard_mode", "enforce") or "enforce").lower()
        except Exception:
            return "enforce"
        return mode if mode in VALID_GUARD_MODES else "enforce"

    async def start(self, devices: list[dict]) -> None:
        """启动 watcher

        Args:
            devices: 设备列表 [{"deviceID": "...", "name": "..."}, ...]
        """
        if self._enabled:
            return

        self.update_devices(devices, log=False)

        enabled_count = sum(1 for v in self._device_selected.values() if v)
        if enabled_count == 0:
            logger.warning("[MediaWatcher] 无勾选设备，watcher 仍启动但不会干预任何设备")
        else:
            logger.info(f"[MediaWatcher] {enabled_count} 个设备待监控，轮询间隔 {self._poll_interval}s")

        self._enabled = True
        self._task = asyncio.create_task(self._watch_loop())

    def update_devices(self, devices: list[dict], log: bool = True) -> list[str]:
        """V-11: 运行期设备增补/更新（新增设备自动纳入监控）

        Returns:
            新增的设备 ID 列表
        """
        from app.config import config as app_config
        selections: dict = app_config.get("device_selections", {})
        added: list[str] = []
        for d in devices or []:
            did = d.get("deviceID", "")
            if not did:
                continue
            self._device_selected[did] = bool(selections.get(did, False))
            if did not in self._device_states:
                self._device_states[did] = DevicePlayState.IDLE
                self._last_status[did] = 0
                self._consecutive_failures[did] = 0
                self._paused_at[did] = 0.0
                self._device_initialized[did] = False
                added.append(did)
        if added and log:
            logger.info("[MediaWatcher] 新增设备纳入监控: %s", ", ".join(x[:12] for x in added))
        return added

    async def stop(self) -> None:
        self._enabled = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    def get_status(self) -> dict:
        return {
            "is_running": self.is_running,
            "poll_interval": self._poll_interval,
            "native_guard_mode": self._guard_mode(),
            "last_error": self._last_error,
            "devices": [
                {
                    "device_id": did,
                    "state": state.value,
                    "last_status": self._last_status.get(did, 0),
                    "fingerprint": self._last_fingerprint.get(did, ""),
                    "failures": self._consecutive_failures.get(did, 0),
                }
                for did, state in self._device_states.items()
            ],
        }

    def _voice_active_recently(self) -> bool:
        """V-8/B⑤: 近 VOICE_ACTIVE_WINDOW_SEC 秒是否有语音事件（有则不允许降频）"""
        try:
            getter = getattr(self._monitor, "seconds_since_last_voice", None)
            if getter is None:
                return False
            secs = getter()
            return secs is not None and secs < VOICE_ACTIVE_WINDOW_SEC
        except Exception:
            return False

    async def _watch_loop(self) -> None:
        """主循环

        O4: 自适应轮询频率 — 所有设备 IDLE 且近 30s 无语音事件时降频到 1s，
        有设备活跃（status=1）或刚有语音事件时保持 0.2s 快速响应。
        """
        from app.miot.token_refresh import is_token_invalid
        _token_invalid_logged = False
        backoff = self._poll_interval
        _idle_slow_interval = 1.0  # IDLE 状态慢速轮询间隔
        while self._enabled:
            # token 失效时暂停轮询，避免疯狂 401（每30秒检查一次是否已重新登录）
            if is_token_invalid():
                if not _token_invalid_logged:
                    logger.warning("[MediaWatcher] token 已失效，暂停轮询等待重新登录")
                    _token_invalid_logged = True
                await asyncio.sleep(30)
                continue
            _token_invalid_logged = False
            try:
                await self._watch_all_devices()
                # O4: 所有勾选设备都 IDLE 且无近期语音事件时才降频
                all_idle = all(
                    self._device_states.get(did) == DevicePlayState.IDLE
                    for did, selected in self._device_selected.items() if selected
                )
                if all_idle and not self._voice_active_recently():
                    backoff = _idle_slow_interval
                else:
                    backoff = self._poll_interval
            except Exception as e:
                self._last_error = f"watch_all_devices: {e}"
                logger.warning(f"[MediaWatcher] _watch_all_devices 异常: {e}", exc_info=True)
                backoff = min(backoff * 2, 5.0)
            await asyncio.sleep(backoff)

    async def _watch_all_devices(self) -> None:
        """轮询所有勾选设备的状态"""
        # M-4: 运行期重读设备勾选状态，与轨道1（每轮重读 selections）保持一致。
        # 节流到 2 秒一次，避免 0.2s 轮询时每轮都深拷贝配置。
        now = time.time()
        if now - getattr(self, "_last_selection_refresh", 0.0) >= 2.0:
            self._last_selection_refresh = now
            self.refresh_selections()

        selected_ids = [
            did for did, selected in self._device_selected.items() if selected
        ]
        if not selected_ids:
            return
        await asyncio.gather(
            *[self._watch_device(did) for did in selected_ids],
            return_exceptions=True
        )

    def refresh_selections(self) -> None:
        """从配置重读设备勾选状态，并初始化新出现的设备运行时状态"""
        try:
            from app.config import config as app_config
            selections: dict = app_config.get("device_selections", {})
        except Exception:
            return
        for did, selected in selections.items():
            self._device_selected[did] = bool(selected)
            if did not in self._device_states:
                self._device_states[did] = DevicePlayState.IDLE
                self._last_status[did] = 0
                self._consecutive_failures[did] = 0
                self._paused_at[did] = 0.0
                self._device_initialized[did] = False

    async def _watch_device(self, device_id: str) -> None:
        """监控单个设备的状态变化"""
        # 失败次数过多，暂停该设备监控一段时间
        if self._consecutive_failures.get(device_id, 0) >= MAX_CONSECUTIVE_FAILURES:
            # 冷却结束后重置计数器重试
            paused_at = self._paused_at.get(device_id, 0)
            if paused_at > 0 and time.time() - paused_at >= FAILURE_COOLDOWN_SEC:
                logger.info(
                    "[MediaWatcher] 设备 %s 冷却完成，重置失败计数器重试",
                    device_id[:12]
                )
                self._consecutive_failures[device_id] = 0
                self._paused_at[device_id] = 0.0
            else:
                return

        try:
            # V-8: 单次状态请求加短超时，避免 UBus 卡住导致整轮轮询停摆
            raw = await asyncio.wait_for(
                self._client.get_player_status(device_id), timeout=STATUS_TIMEOUT_SEC
            )
        except asyncio.TimeoutError:
            self._last_error = f"get_player_status timeout ({device_id[:12]})"
            self._bump_failure(device_id, "请求超时")
            return
        except Exception as e:
            self._last_error = f"get_player_status: {e}"
            self._bump_failure(device_id, str(e))
            return

        detail = self._parse_status_detail(raw)
        if detail is None:
            self._last_error = f"解析播放状态失败 ({device_id[:12]})"
            self._bump_failure(device_id, "解析失败", parse=True, raw=raw)
            return

        self._consecutive_failures[device_id] = 0
        self._last_error = ""

        current_status = detail["status"]
        prev_status = self._last_status.get(device_id, 0)
        # 先取上一轮指纹，再写回本轮（否则 replaced 比较的是自己）
        prev_fp = self._last_fingerprint.get(device_id, "")
        fingerprint = detail["fingerprint"]

        self._last_status[device_id] = current_status
        if fingerprint:
            self._last_fingerprint[device_id] = fingerprint

        # status 回到 0（停止）时状态机转回 IDLE：
        # 否则设备播放过一次后 _device_states 永远停留在 OWN/NATIVE_PLAYING，
        # O4 自适应降频（全 IDLE 时 0.2s→1s）永久失效
        if current_status == 0:
            self._device_states[device_id] = DevicePlayState.IDLE

        # 首轮预热：只记录状态，不触发事件（避免对正在播放的设备触发误拦截）
        if not self._device_initialized.get(device_id, False):
            self._device_initialized[device_id] = True
            logger.info(
                "[MediaWatcher] 设备 %s 首轮预热: status=%s fingerprint=%r",
                device_id[:12], current_status, fingerprint
            )
            return

        # 起播判定：
        #   ① status 0→1（V-1/V-2 原路径）
        #   ② status 恒为 1 但曲目指纹变化（上一首还在播时被原生接管，V-2）
        started = prev_status != 1 and current_status == 1
        replaced = (
            current_status == 1 and prev_status == 1
            and prev_fp and fingerprint and prev_fp != fingerprint
        )
        if not (started or replaced):
            return

        try:
            await self._on_playback_started(
                device_id, detail, "status_0_to_1" if started else "fingerprint_changed"
            )
        except Exception as e:
            self._last_error = f"_on_playback_started: {e}"
            logger.error(
                "[MediaWatcher] _on_playback_started 异常: device=%s error=%s",
                device_id[:12], e, exc_info=True
            )

    def _bump_failure(self, device_id: str, reason: str, parse: bool = False, raw=None) -> None:
        """累计失败次数，达到阈值后暂停该设备"""
        self._consecutive_failures[device_id] = self._consecutive_failures.get(device_id, 0) + 1
        # P2V-10: 首次解析失败时把型号/原始 info 打到 INFO，便于定位机型差异
        if parse and device_id not in self._parse_warned:
            self._parse_warned.add(device_id)
            logger.info(
                "[MediaWatcher] 设备 %s 播放状态解析失败，原始响应=%r",
                device_id[:12], raw
            )
        if self._consecutive_failures[device_id] == MAX_CONSECUTIVE_FAILURES:
            self._paused_at[device_id] = time.time()
            logger.error(
                "[MediaWatcher] 设备 %s 连续失败 %d 次（%s），暂停监控",
                device_id[:12], MAX_CONSECUTIVE_FAILURES, reason
            )

    def _matches_own_track(self, own: dict, detail: dict) -> bool:
        """判断设备回报的曲目是否就是我们下发的曲目（B 档指纹校验）"""
        own_title = _normalize_title(own.get("title", ""))
        cur_title = _normalize_title(detail.get("name", ""))
        own_dur = float(own.get("duration") or 0)
        cur_dur = float(detail.get("duration") or 0)

        # 指纹字段都缺失 → 保守回退（调用方按"自己播放"处理并记 WARNING）
        if not own_title and not own_dur:
            return True
        if own_title and cur_title:
            if own_title == cur_title or own_title in cur_title or cur_title in own_title:
                return True
        if own_dur > 0 and cur_dur > 0:
            return abs(own_dur - cur_dur) <= OWN_TRACK_DURATION_TOLERANCE
        return False

    async def _on_playback_started(self, device_id: str, detail: dict, reason: str) -> None:
        """检测到设备开始播放（或曲目被替换）"""
        mode = self._guard_mode()
        now = time.time()
        own_recent = self._client.is_own_play_recent(device_id, OWN_PLAY_WINDOW_SEC)
        own_track = self._client.get_own_track(device_id, OWN_PLAY_WINDOW_SEC)

        # E 档: 每次起播都记录完整 info，便于离线核对机型差异与阈值
        logger.info(
            "[MediaWatcher] 起播观测: device=%s reason=%s status=%s name=%r duration=%.1fs "
            "position=%.1fs fp=%r own_recent=%s own_track=%r mode=%s raw_keys=%s",
            device_id[:12], reason, detail.get("status"), detail.get("name", ""),
            float(detail.get("duration") or 0), float(detail.get("position") or 0),
            detail.get("fingerprint", ""), own_recent, own_track, mode, detail.get("raw_keys", []),
        )

        # 判断是否 musicnest 自己触发
        if mode == "off":
            if own_recent:
                self._device_states[device_id] = DevicePlayState.OWN_PLAYING
                return
        else:
            if own_track:
                if self._matches_own_track(own_track, detail):
                    self._device_states[device_id] = DevicePlayState.OWN_PLAYING
                    logger.debug("[MediaWatcher] 设备 %s 指纹与下发曲目一致，判定为自己播放", device_id[:12])
                    return
                logger.warning(
                    "[MediaWatcher] 设备 %s 起播指纹与下发曲目不一致: 期望 %r(%.0fs) 实际 %r(%.0fs) mode=%s",
                    device_id[:12], own_track.get("title"), own_track.get("duration", 0),
                    detail.get("name", ""), detail.get("duration", 0), mode,
                )
            elif own_recent:
                # 指纹缺失（如老版本下发/播放 API 未带元数据）：保守回退为"自己播放"
                self._device_states[device_id] = DevicePlayState.OWN_PLAYING
                logger.warning(
                    "[MediaWatcher] 设备 %s 缺少下发曲目指纹，保守回退为自己播放（reason=%s）",
                    device_id[:12], reason,
                )
                return

        recent_query = None
        if self._monitor is not None:
            getter = getattr(self._monitor, "get_last_query_any", None)
            if getter is not None:
                recent_query = getter(device_id, RECENT_QUERY_WINDOW_SEC)

        # V-4: 冷却按 (设备, query/指纹) 维度，不同指令不共享冷却
        cooldown_key = (device_id, (recent_query or detail.get("fingerprint") or ""))
        last_at = self._last_intercept_key.get(cooldown_key, 0.0)
        if now - last_at < INTERCEPT_COOLDOWN_SEC:
            logger.debug(
                "[MediaWatcher] 设备 %s 同指令冷却中（%.1fs < %.1fs），跳过: %r",
                device_id[:12], now - last_at, INTERCEPT_COOLDOWN_SEC, cooldown_key[1][:40]
            )
            return

        if mode == "shadow":
            # B 档 shadow：只观察不干预，日志用于验证指纹判定准确率
            logger.warning(
                "[MediaWatcher] [shadow] 检测到疑似原生起播（不拦截）: device=%s query=%r fp=%r",
                device_id[:12], (recent_query or "")[:40], detail.get("fingerprint", ""),
            )
            return

        self._device_states[device_id] = DevicePlayState.NATIVE_PLAYING
        self._last_intercept_key[cooldown_key] = now
        logger.warning(
            "[MediaWatcher] ⚠️ 确认拦截: device=%s query=%r reason=%s",
            device_id[:12], (recent_query or "")[:60], reason,
        )

        # D 档可选：检测到原生起播时临时压低音量（默认关闭）
        restorable_volume = await self._duck_volume(device_id)

        # V-1: 无论 query 是否被轨道1 处理，都先停掉原生播放
        await self._client.stop_all_media(device_id)

        if restorable_volume is not None:
            asyncio.create_task(self._restore_volume_later(device_id, restorable_volume))

        if not recent_query:
            logger.info(
                "[MediaWatcher] 设备 %s 已停止原生播放，但无最近对话可反查（仅 stop）",
                device_id[:12]
            )
            return

        # V-1: handled 只用于避免重复执行同一 query，不再阻断"停掉原生播放"
        claim = getattr(self._monitor, "try_claim_query", None)
        claimed = True
        if claim is not None:
            claimed = claim(device_id, recent_query, within_sec=RECENT_QUERY_WINDOW_SEC)
        if not claimed:
            logger.info(
                "[MediaWatcher] 设备 %s 原生播放已停止；query %r 已被轨道1 处理，跳过重复执行",
                device_id[:12], recent_query[:40]
            )
            return

        success_count = 0
        for name, cb in self._intercept_callbacks:
            try:
                await cb(device_id, recent_query)
                success_count += 1
            except Exception as e:
                logger.error(
                    "[MediaWatcher] 拦截回调 %s 执行异常: %s", name, e, exc_info=True
                )

        # 拦截完成后刷新冷却时间戳，保证拦截结束后仍有完整 5s 冷却窗口
        self._last_intercept_key[cooldown_key] = time.time()

        # 全部回调失败时释放认领，让轨道1 兜底重试（避免用户指令被永久丢弃）
        if success_count == 0 and self._monitor is not None:
            unmark = getattr(self._monitor, "unmark_query", None)
            if unmark:
                unmark(device_id, recent_query)
            logger.warning(
                "[MediaWatcher] 设备 %s 所有拦截回调均失败，已释放认领（轨道1可兜底）",
                device_id[:12]
            )

    async def _duck_volume(self, device_id: str) -> Optional[int]:
        """D 档可选：原生起播时临时降音量，返回需要恢复的目标音量（None 表示未启用）"""
        try:
            from app.config import config as app_config
            if not app_config.get("tts_duck_enabled", False):
                return None
            duck_to = int(app_config.get("tts_duck_volume", 15))
        except Exception:
            return None
        try:
            from app import core as _core
            restore_to = int(getattr(_core.play_state, "volume", 50) or 50)
        except Exception:
            restore_to = 50
        try:
            await asyncio.wait_for(self._client.set_volume(device_id, duck_to), timeout=2.0)
            logger.info("[MediaWatcher] 已临时降音量 %d → %d（拦截结束后恢复）", restore_to, duck_to)
        except Exception as e:
            logger.debug("[MediaWatcher] 降音量失败: %s", e)
            return None
        return restore_to

    async def _restore_volume_later(self, device_id: str, restore_to: int) -> None:
        """拦截后恢复音量（best-effort，失败只记日志）"""
        try:
            await asyncio.sleep(2.0)
            await asyncio.wait_for(self._client.set_volume(device_id, restore_to), timeout=2.0)
            logger.info("[MediaWatcher] 音量已恢复为 %d", restore_to)
        except Exception as e:
            logger.warning("[MediaWatcher] 音量恢复失败（需手动调整）: %s", e)

    @staticmethod
    def _parse_status_detail(raw) -> Optional[dict]:
        """解析 player_get_play_status 的完整 info（status/曲名/时长/进度/指纹）

        V-10: 兼容以下形态
            {"status": 1} / {"status": "1"} / {"status": true} / {"status": {"value": 1}}
        """
        if not isinstance(raw, dict):
            return None

        data = raw.get("data")
        info = None
        if isinstance(data, dict):
            info = data.get("info")
        if info is None:
            info = raw.get("info")

        parsed = info
        if isinstance(info, str):
            try:
                parsed = json.loads(info)
            except (json.JSONDecodeError, TypeError, ValueError):
                return None
        if not isinstance(parsed, dict):
            return None

        status_raw = parsed.get("status")
        if isinstance(status_raw, dict):
            status_raw = status_raw.get("value")
        if isinstance(status_raw, bool):
            status = int(status_raw)
        elif isinstance(status_raw, (int, float)):
            status = int(status_raw)
        elif isinstance(status_raw, str) and status_raw.strip().lstrip("+-").isdigit():
            status = int(status_raw.strip())
        else:
            return None

        detail = parsed.get("play_song_detail")
        if not isinstance(detail, dict):
            detail = {}
        name = str(detail.get("name") or detail.get("title") or "")

        def _sec(value, ms_threshold: float) -> float:
            """时长/进度统一换算成秒（部分机型返回毫秒）"""
            try:
                num = float(value)
            except (TypeError, ValueError):
                return 0.0
            return num / 1000.0 if num > ms_threshold else num

        duration = _sec(detail.get("duration"), 10000)
        position = _sec(
            parsed.get("position") if parsed.get("position") is not None else detail.get("position"),
            3600,
        )
        fingerprint = f"{_normalize_title(name)}|{int(round(duration))}" if (name or duration) else ""
        return {
            "status": status,
            "name": name,
            "duration": duration,
            "position": position,
            "fingerprint": fingerprint,
            "raw_keys": sorted(parsed.keys())[:8],
        }

    @staticmethod
    def _parse_status(raw) -> Optional[int]:
        """从 player_get_play_status 响应中解析 status 字段（兼容字符串/嵌套形态）"""
        detail = MediaWatcher._parse_status_detail(raw)
        return None if detail is None else int(detail["status"])
