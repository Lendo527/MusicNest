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
import difflib
import json
import logging
import re
import time
from collections import deque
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

# R-2: 拦截执行 worker 数量（轮询只负责检出/入队，stop+回调在 worker 中执行）
INTERCEPT_WORKERS = 2

# R-9: stop_all_media 全失败后的重试次数与退避基数（秒）
STOP_RETRY_ATTEMPTS = 3
STOP_RETRY_BACKOFF = 0.4

# R-15: 冷却字典惰性裁剪周期（秒）
COOLDOWN_PRUNE_INTERVAL = 60.0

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


def _titles_similar(a: str, b: str) -> bool:
    """R-5: 归一化后近似相等（而非任意子串），避免"夜"匹配"夜曲"这类漏杀"""
    if not a or not b:
        return False
    if a == b:
        return True
    return difflib.SequenceMatcher(None, a, b).ratio() >= 0.7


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

        # Q-7: 拦截队列满导致本次投递失败时标记待重试（下一轮轮询立即重试）
        self._pending_retry: dict[str, bool] = {}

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

        # R-14: 按设备分片记录最近错误（成功只清自己，避免被同轮其它设备成功覆盖）
        self._device_last_error: dict[str, tuple[str, float]] = {}

        # R-2: 拦截执行与状态轮询解耦（轮询只检出+入队，worker 负责 stop+回调）
        self._intercept_queue: asyncio.Queue = asyncio.Queue(maxsize=200)
        self._intercept_tasks: list[asyncio.Task] = []
        # 同设备串行、跨设备并行的执行锁（避免同一设备两条指令的 stop/播放互相打断）
        self._device_locks: dict[str, asyncio.Lock] = {}
        self._last_cooldown_prune: float = 0.0

        # R3-10: 最近拦截事件（供前端"拦截诊断"卡片展示）
        self._recent_events: deque = deque(maxlen=20)

        # P2V-10: 已提示过"原始 info 解析异常"的设备，避免刷屏
        self._parse_warned: set[str] = set()

        # R-1: 已提示过"status=1 但 detail 为空"的设备（每设备仅一次，便于确认影响面）
        self._detail_missing_warned: set[str] = set()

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
        # R-2: 拦截 worker 独立于轮询循环（多个 worker 保证多设备拦截互不阻塞）
        self._intercept_tasks = [
            asyncio.create_task(self._intercept_worker(i)) for i in range(INTERCEPT_WORKERS)
        ]

    def _record_event(self, device_id: str, action: str, query: str = "",
                      status=None, own_track: Optional[dict] = None,
                      reason: str = "", mode: str = "") -> None:
        """R3-10: 记录一条拦截事件（最多 20 条，供前端诊断卡片展示）"""
        self._recent_events.append({
            "at": time.time(),
            "device_id": device_id,
            "device": device_id[:12],
            "action": action,
            "query": (query or "")[:120],
            "status": status,
            "own_title": (own_track or {}).get("title", ""),
            "reason": reason,
            "mode": mode,
        })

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
        # R-19: 设备被删除/改名后做差集清理，避免对已不存在的设备持续轮询
        if devices:
            valid = {d.get("deviceID", "") for d in devices if d.get("deviceID")}
            removed = [did for did in self._device_states if did not in valid]
            for did in removed:
                self._device_states.pop(did, None)
                self._device_selected.pop(did, None)
                self._last_status.pop(did, None)
                self._last_fingerprint.pop(did, None)
                self._consecutive_failures.pop(did, None)
                self._paused_at.pop(did, None)
                self._device_initialized.pop(did, None)
                self._device_last_error.pop(did, None)
                self._pending_retry.pop(did, None)
                self._parse_warned.discard(did)
                self._detail_missing_warned.discard(did)
                self._last_intercept_key = {
                    k: v for k, v in self._last_intercept_key.items() if k[0] != did
                }
            if removed and log:
                logger.info("[MediaWatcher] 移除已不存在的设备: %s", ", ".join(x[:12] for x in removed))
        return added

    async def stop(self) -> None:
        self._enabled = False
        for task in [self._task, *self._intercept_tasks]:
            if task:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._task = None
        self._intercept_tasks = []

    def get_status(self) -> dict:
        # R-14: 顶层 last_error 取"最近一次按设备记录的失败"，不会被其它设备成功清空
        latest_error = max(self._device_last_error.values(), key=lambda x: x[1], default=None)
        return {
            "is_running": self.is_running,
            "poll_interval": self._poll_interval,
            "native_guard_mode": self._guard_mode(),
            "last_error": latest_error[0] if latest_error else self._last_error,
            "pending_intercepts": self._intercept_queue.qsize(),
            "recent_events": list(self._recent_events)[-20:],
            "devices": [
                {
                    "device_id": did,
                    "state": state.value,
                    "last_status": self._last_status.get(did, 0),
                    "fingerprint": self._last_fingerprint.get(did, ""),
                    "failures": self._consecutive_failures.get(did, 0),
                    "last_error": self._device_last_error.get(did, ("", 0.0))[0],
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
        # Q-17: 显式检查每个设备的异常结果并记录到 /api/monitor/status，
        # 不再让 gather(return_exceptions=True) 静默吞掉 _watch_device 的未知异常
        results = await asyncio.gather(
            *[self._watch_device(did) for did in selected_ids],
            return_exceptions=True
        )
        for did, res in zip(selected_ids, results):
            if isinstance(res, Exception):
                self._device_error(did, f"_watch_device: {res}")
                logger.warning(
                    "[MediaWatcher] 设备 %s 轮询异常: %s", did[:12], res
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
            self._device_error(device_id, f"get_player_status timeout ({device_id[:12]})")
            self._bump_failure(device_id, "请求超时")
            return
        except Exception as e:
            self._device_error(device_id, f"get_player_status: {e}")
            self._bump_failure(device_id, str(e))
            return

        detail = self._parse_status_detail(raw)
        if detail is None:
            self._device_error(device_id, f"解析播放状态失败 ({device_id[:12]})")
            self._bump_failure(device_id, "解析失败", parse=True, raw=raw)
            return

        self._consecutive_failures[device_id] = 0
        # R-14: 成功只清本设备的错误记录
        self._device_last_error.pop(device_id, None)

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
        # Q-7: 上一轮因拦截队列满被丢弃 → 本轮立即重试（不依赖 0→1/指纹变化）
        retry = bool(self._pending_retry.pop(device_id, False))
        if not (started or replaced or retry):
            return

        # R-2: 只做检出/判定/入队，stop 与回调交给拦截 worker，避免阻塞其它设备轮询
        try:
            self._handle_detected_playback(
                device_id, detail,
                "status_0_to_1" if started else ("fingerprint_changed" if replaced else "retry_after_queue_full"),
            )
        except Exception as e:
            self._device_error(device_id, f"_handle_detected_playback: {e}")
            logger.error(
                "[MediaWatcher] 起播处理异常: device=%s error=%s",
                device_id[:12], e, exc_info=True
            )

    def _device_error(self, device_id: str, message: str) -> None:
        """R-14: 按设备记录最近错误（不被同轮其它设备成功覆盖）"""
        self._device_last_error[device_id] = (message, time.time())

    def _bump_failure(self, device_id: str, reason: str, parse: bool = False, raw=None) -> None:
        """累计失败次数，达到阈值后暂停该设备"""
        self._consecutive_failures[device_id] = self._consecutive_failures.get(device_id, 0) + 1
        # R5-A8: 设备连续失败达到阈值 → 发一条 device_offline 事件（供 Webhook/HA 告警）
        if self._consecutive_failures[device_id] == MAX_CONSECUTIVE_FAILURES:
            try:
                from app.events import emit
                emit("device_offline", device_id=device_id, reason=reason,
                     failures=self._consecutive_failures[device_id])
            except Exception:
                pass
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
        """判断设备回报的曲目是否就是我们下发的曲目（B 档指纹校验）

        R-1/R-5 修正：
          * 我方指纹缺失 → 无法判定，保守按"自己播放"（C8b 对称）
          * 设备 detail 缺失（name/duration 都为空，部分机型 status=1 时尚未填充）
            → 无法判定，同样保守按"自己播放"，避免自己的播放被误杀
          * 标题要求规范化后近似相等（SequenceMatcher≥0.7），不再用任意子串
          * 标题一致但时长明确超出容差 → 判为原生（同名不同版本）
        """
        own_title = _normalize_title(own.get("title", ""))
        cur_title = _normalize_title(detail.get("name", ""))
        own_dur = float(own.get("duration") or 0)
        cur_dur = float(detail.get("duration") or 0)

        # 我方指纹缺失 → 保守回退
        if not own_title and own_dur <= 0:
            return True
        # R-1: 设备侧 detail 缺失 → 无法判定，保守回退
        if not cur_title and cur_dur <= 0:
            return True
        if own_title and cur_title:
            if _titles_similar(own_title, cur_title):
                if own_dur > 0 and cur_dur > 0 and abs(own_dur - cur_dur) > OWN_TRACK_DURATION_TOLERANCE:
                    return False  # 同名但时长明显不同（现场版/不同编曲）
                return True
            return False
        # 仅一侧有标题 → 用时长兜底
        if own_dur > 0 and cur_dur > 0:
            return abs(own_dur - cur_dur) <= OWN_TRACK_DURATION_TOLERANCE
        return False

    def _prune_cooldowns(self, now: float) -> None:
        """R-15: 惰性清理过期冷却键，避免长期运行无限增长"""
        if now - self._last_cooldown_prune < COOLDOWN_PRUNE_INTERVAL:
            return
        self._last_cooldown_prune = now
        cutoff = now - max(INTERCEPT_COOLDOWN_SEC * 4, 60.0)
        self._last_intercept_key = {
            k: ts for k, ts in self._last_intercept_key.items() if ts >= cutoff
        }

    def _handle_detected_playback(self, device_id: str, detail: dict, reason: str) -> None:
        """R-2: 起播判定（同步、无网络 IO）后投递到拦截队列

        轮询协程只做判定与入队，`stop_all_media` 与语音回调由 `_intercept_worker` 执行，
        保证任一设备拦截（最长 10s+）都不会阻塞其它设备的状态轮询。
        """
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
            # R-20: off = 关闭指纹校验，仍按 15s 自播窗口拦截（设置页已说明）
            if own_recent:
                self._device_states[device_id] = DevicePlayState.OWN_PLAYING
                return
        else:
            if own_track:
                # R-1: 记录"设备未回报曲目详情"的机型形态（每设备一次），便于确认影响面
                if not (detail.get("name") or detail.get("duration")):
                    if device_id not in self._detail_missing_warned:
                        self._detail_missing_warned.add(device_id)
                        logger.info(
                            "[MediaWatcher] 设备 %s status=1 但 play_song_detail 为空，"
                            "按自己播放保守处理（如需确认机型可查 /api/monitor/status）",
                            device_id[:12],
                        )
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

        self._prune_cooldowns(now)

        # V-4: 冷却按 (设备, query/指纹) 维度，不同指令不共享冷却。
        # R-2: 冷却时间戳在"投递"时记录，避免 worker 排队期间重复触发。
        cooldown_key = (device_id, (recent_query or detail.get("fingerprint") or ""))
        last_at = self._last_intercept_key.get(cooldown_key, 0.0)
        if now - last_at < INTERCEPT_COOLDOWN_SEC:
            logger.debug(
                "[MediaWatcher] 设备 %s 同指令冷却中（%.1fs < %.1fs），跳过: %r",
                device_id[:12], now - last_at, INTERCEPT_COOLDOWN_SEC, cooldown_key[1][:40]
            )
            return

        # R-18: shadow 也置 NATIVE，避免 all_idle 降频到 1s 影响观测精度（不影响拦截）
        self._device_states[device_id] = DevicePlayState.NATIVE_PLAYING
        self._last_intercept_key[cooldown_key] = now

        if mode == "shadow":
            # B 档 shadow：只观察不干预，日志用于验证指纹判定准确率
            logger.warning(
                "[MediaWatcher] [shadow] 检测到疑似原生起播（不拦截）: device=%s query=%r fp=%r",
                device_id[:12], (recent_query or "")[:40], detail.get("fingerprint", ""),
            )
            self._record_event(
                device_id, "shadow", recent_query or "", detail.get("status"),
                own_track, reason, mode,
            )
            return

        # R-2: 只入队，执行交给 _intercept_worker（同设备在 worker 内串行，跨设备并行）
        try:
            self._intercept_queue.put_nowait(
                (device_id, detail, reason, recent_query, cooldown_key, own_track, mode)
            )
        except asyncio.QueueFull:
            # Q-7: 队列满时回滚冷却时间戳并标记待重试，否则 5s 内同指令不会再尝试 stop
            self._last_intercept_key.pop(cooldown_key, None)
            self._pending_retry[device_id] = True
            self._device_error(device_id, "intercept queue full")
            logger.error(
                "[MediaWatcher] 拦截队列已满，已回滚冷却并安排下一轮重试: device=%s query=%r",
                device_id[:12], (recent_query or "")[:40],
            )

    async def _intercept_worker(self, index: int) -> None:
        """R-2: 串行消费拦截队列（多个 worker 让多设备互不阻塞）"""
        while self._enabled:
            try:
                event = await self._intercept_queue.get()
            except asyncio.CancelledError:
                return
            device_id = event[0]
            lock = self._device_locks.setdefault(device_id, asyncio.Lock())
            try:
                # 同设备串行：防止两条指令的 stop/播放互相打断；跨设备由多 worker 并行
                async with lock:
                    await self._execute_intercept(*event)
            except asyncio.CancelledError:
                return
            except Exception as e:
                self._device_error(device_id, f"intercept worker: {e}")
                logger.error(
                    "[MediaWatcher] 拦截执行异常(worker=%d): device=%s error=%s",
                    index, device_id[:12], e, exc_info=True,
                )

    async def _stop_with_retry(self, device_id: str) -> bool:
        """R-9: stop_all_media 失败后按退避重试，返回是否已确认下发成功"""
        for attempt in range(1, STOP_RETRY_ATTEMPTS + 1):
            try:
                ok = await self._client.stop_all_media(device_id)
            except Exception as e:
                ok = False
                logger.debug("[MediaWatcher] stop_all_media 第 %d 次异常: %s", attempt, e)
            if ok is None or ok is True:
                return True
            if attempt < STOP_RETRY_ATTEMPTS:
                await asyncio.sleep(STOP_RETRY_BACKOFF * attempt)
        return False

    async def _execute_intercept(self, device_id: str, detail: dict, reason: str,
                                 recent_query: Optional[str], cooldown_key: tuple,
                                 own_track: Optional[dict], mode: str) -> None:
        """执行一次拦截：降音量 → stop（带重试）→ 认领 → 语音回调"""
        # D 档可选：检测到原生起播时临时压低音量（默认关闭）
        restorable_volume = await self._duck_volume(device_id)

        # V-1: 无论 query 是否被轨道1 处理，都先停掉原生播放
        stopped = await self._stop_with_retry(device_id)

        if restorable_volume is not None:
            # N-15: 用 core 的后台任务集合托管，避免任务被 GC 回收导致音量不恢复
            try:
                from app import core as _core
                _core._create_background_task(
                    self._restore_volume_later(device_id, restorable_volume), "restore_volume"
                )
            except Exception:
                asyncio.create_task(self._restore_volume_later(device_id, restorable_volume))

        if stopped:
            logger.warning(
                "[MediaWatcher] ⚠️ 确认拦截: device=%s query=%r reason=%s",
                device_id[:12], (recent_query or "")[:60], reason,
            )
            self._record_event(
                device_id, "stopped", recent_query or "", detail.get("status"),
                own_track, reason, mode,
            )
        else:
            # R-9: 全部重试失败 → 明确记录，不再打"确认拦截"
            self._device_error(device_id, "stop_all_media 全部重试失败")
            logger.error(
                "[MediaWatcher] 拦截失败：stop_all_media 重试 %d 次仍未成功: device=%s query=%r reason=%s",
                STOP_RETRY_ATTEMPTS, device_id[:12], (recent_query or "")[:60], reason,
            )
            self._record_event(
                device_id, "stop_failed", recent_query or "", detail.get("status"),
                own_track, reason, mode,
            )

        if not recent_query:
            logger.info(
                "[MediaWatcher] 设备 %s 已停止原生播放，但无最近对话可反查（仅 stop）",
                device_id[:12]
            )
            return

        # V-1: handled 只用于避免重复执行同一 query，不再阻断"停掉原生播放"
        # R-6: 传 within_sec=0 关闭 age 过滤——排队耗时不应让指令过期
        claim = getattr(self._monitor, "try_claim_query", None)
        claimed = True
        if claim is not None:
            claimed = claim(device_id, recent_query, within_sec=0)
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
            # R6-B2: 睡眠淡出进行中不做 duck，否则会把正在下降的音量抬回 restore_to
            if _core.is_sleep_fading():
                logger.debug("[MediaWatcher] 睡眠淡出中，跳过 duck")
                return None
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
            # R6-B2: 淡出已开始/结束后不再恢复音量（淡出优先，避免把音量拉回去）
            try:
                from app import core as _core
                if _core.is_sleep_fading():
                    logger.debug("[MediaWatcher] 睡眠淡出中，取消音量恢复")
                    return
            except Exception:
                pass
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
        # V-10: 兼容直接传 {"status": 1} 的简化形态（部分调用方/探针只取 status）
        if not isinstance(parsed, dict) and isinstance(raw.get("status"), (int, float, str, bool, dict)):
            parsed = raw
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
