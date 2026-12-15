"""对话监控器（轨道1） - 定时轮询小爱对话记录，检测新消息。

优化点：
  - 默认轮询间隔 0.5s → 0.2s（快速捕获语音指令）
  - 时间窗口 2s → 30s（不丢消息，避免时钟漂移导致漏拦）
  - _poll_loop 异常不再静默，logger.warning 输出
  - 多条新消息全部触发回调（不只取最新一条）
  - _initialized 字段真正生效：首次拉取跳过历史消息
"""

import asyncio
import json
import logging
import os
import pathlib
import time
from collections import deque
from typing import Awaitable, Callable, Optional

from app.miot.client import MinaHTTPClient

logger = logging.getLogger(__name__)

# 回调类型: async func(device_id, message) -> None
MessageCallback = Callable[[str, dict], Awaitable[None]]

# 默认轮询间隔（秒）— 0.2s，比原版 0.5s 更快捕获
DEFAULT_POLL_INTERVAL = 0.2

# 时间窗口（秒）— 放宽到 30s，避免时钟漂移导致漏拦
MESSAGE_TTL_SEC = 30.0

# V-5: 首次拉取只丢弃"早于该秒数"的历史，窗口内的消息照常处理
# （重启容器后第一条指令不再被首拉吞掉）
FIRST_PULL_SKIP_SEC = 15.0

# V-8: 单设备单轮拉取超时（秒）— 避免在线搜索/接口抖动拖垮整轮轮询
POLL_TIMEOUT_SEC = 3.5


class ConversationMonitor:
    """小爱音箱对话监控器（轨道1：语义层）

    定时轮询设备对话记录，去重后触发回调。
    职责：理解"用户说了什么"。
    """

    def __init__(self, client: MinaHTTPClient, poll_interval: float = DEFAULT_POLL_INTERVAL):
        self._client = client
        self._poll_interval = max(0.1, min(30.0, poll_interval))  # 限制范围 0.1s~30s
        self._enabled = False
        self._task: Optional[asyncio.Task] = None
        self._callbacks: list[tuple[str, MessageCallback]] = []
        self._last_timestamps: dict[str, int] = {}  # device_id -> last_timestamp_ms
        self._initialized: dict[str, bool] = {}  # device_id -> 是否已完成首次拉取
        self._message_buffer: deque = deque(maxlen=500)  # 环形缓冲区
        self._device_info: dict[str, dict] = {}  # device_id -> {hardware, name}
        # V-8: 回调改队列 + 独立 worker，轮询只负责入队，不再被搜索阻塞
        self._callback_queue: asyncio.Queue = asyncio.Queue(maxsize=500)
        self._callback_task: Optional[asyncio.Task] = None
        # 最近一次"看到新语音"的时间（供轨道2 判断是否允许空闲降频）
        self._last_voice_at: float = 0.0
        # V-11: 最近一次拉取错误，供 /api/monitor/status 观测
        self._last_error: str = ""

    @property
    def is_running(self) -> bool:
        # 校验 task 存活：循环意外退出（非 stop 场景）后 _enabled 仍为 True，
        # 若不检查 done() 会误报"运行中"，且 start() 的幂等保护会阻止重新拉起
        return self._enabled and self._task is not None and not self._task.done()

    def register_callback(self, name: str, cb: MessageCallback) -> None:
        """注册回调（去重名称）"""
        self._callbacks = [(n, c) for n, c in self._callbacks if n != name]
        self._callbacks.append((name, cb))

    def unregister_callback(self, name: str) -> None:
        self._callbacks = [(n, c) for n, c in self._callbacks if n != name]

    def get_last_query(self, device_id: str, within_sec: float = 5.0) -> Optional[str]:
        """获取设备最近 within_sec 秒内的对话 query（供轨道2反查使用）"""
        cutoff_ms = int((time.time() - within_sec) * 1000)
        for m in reversed(self._message_buffer):
            if m.get("device_id") == device_id and m.get("timestamp_ms", 0) >= cutoff_ms:
                return m.get("query", "")
        return None

    def get_last_unhandled_query(self, device_id: str, within_sec: float = 30.0) -> Optional[str]:
        """获取设备最近 within_sec 秒内未处理的对话 query（供轨道2反查，跳过已处理）"""
        cutoff_ms = int((time.time() - within_sec) * 1000)
        for m in reversed(self._message_buffer):
            if (m.get("device_id") == device_id
                and m.get("timestamp_ms", 0) >= cutoff_ms
                and not m.get("handled", False)):
                return m.get("query", "")
        return None

    def get_last_query_any(self, device_id: str, within_sec: float = 30.0) -> Optional[str]:
        """获取设备最近 within_sec 秒内的对话 query（不区分是否已处理，V-1）

        轨道2 用它反查"这次起播对应哪句话"，handled 不再阻断 stop。
        """
        cutoff_ms = int((time.time() - within_sec) * 1000)
        for m in reversed(self._message_buffer):
            if (m.get("device_id") == device_id
                and m.get("timestamp_ms", 0) >= cutoff_ms):
                return m.get("query", "")
        return None

    def set_last_error(self, message: str) -> None:
        """V-11: 记录最近一次错误（供 /api/monitor/status 观测）"""
        self._last_error = message

    def seconds_since_last_voice(self) -> Optional[float]:
        """距最近一次发现新语音消息的秒数（无记录返回 None）"""
        if not self._last_voice_at:
            return None
        return max(0.0, time.time() - self._last_voice_at)

    def update_devices(self, devices: list[dict]) -> list[str]:
        """V-11: 运行期设备增补（新增设备自动纳入轮询，名称/型号同步更新）

        R-19: 同时做差集清理——设备被删除/改名后不再无限累积轮询请求。
        """
        added: list[str] = []
        for d in devices or []:
            did = d.get("deviceID", "")
            if not did:
                continue
            if did not in self._last_timestamps:
                self._last_timestamps[did] = 0
                self._initialized[did] = False
                added.append(did)
            info = self._device_info.setdefault(did, {})
            if d.get("hardware"):
                info["hardware"] = d.get("hardware", "")
            if d.get("name"):
                info["name"] = d.get("name", "")
        if devices:
            valid = {d.get("deviceID", "") for d in devices if d.get("deviceID")}
            removed = [did for did in self._last_timestamps if did not in valid]
            for did in removed:
                self._last_timestamps.pop(did, None)
                self._initialized.pop(did, None)
                self._device_info.pop(did, None)
            if removed:
                logger.info("[Monitor] 移除已不存在的设备: %s", ", ".join(x[:12] for x in removed))
        if added:
            logger.info("[Monitor] 新增设备纳入监控: %s", ", ".join(x[:12] for x in added))
        return added

    def _state_path(self) -> Optional[pathlib.Path]:
        """R-8: 对话游标落盘路径（与 DB_PATH 同目录，容器内即 /data）"""
        try:
            db = os.environ.get("DB_PATH", "/data/musicnest.db")
            return pathlib.Path(db).parent / "monitor_state.json"
        except Exception:
            return None

    def _load_state(self) -> None:
        """R-8: 启动时恢复各设备的对话游标，避免重启重放最近 15s 指令"""
        path = self._state_path()
        if path is None:
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return
        devices = data.get("devices") if isinstance(data, dict) else None
        if not isinstance(devices, dict):
            return
        restored = 0
        for did, ts in devices.items():
            if did in self._last_timestamps and isinstance(ts, int) and ts > 0:
                self._last_timestamps[did] = ts
                # 有落盘游标 → 视为已完成首拉，重启后不再重放窗口内消息
                self._initialized[did] = True
                restored += 1
        if restored:
            logger.info("[Monitor] 已从 %s 恢复 %d 个设备的对话游标", path, restored)

    def _persist_state(self) -> None:
        """R-8: 轻量落盘游标（原子写，失败只记 debug）"""
        path = self._state_path()
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps({
                    "devices": self._last_timestamps,
                    "saved_at": int(time.time()),
                }, ensure_ascii=False),
                encoding="utf-8",
            )
            os.replace(tmp, path)
        except Exception as e:
            logger.debug("[Monitor] 游标落盘失败: %s", e)

    def mark_query_handled(self, device_id: str, query: str) -> None:
        """标记某设备的某条 query 已被处理，防止跨轨道重复处理"""
        for m in reversed(self._message_buffer):
            if (m.get("device_id") == device_id
                and m.get("query", "") == query
                and not m.get("handled", False)):
                m["handled"] = True
                # 不 break：标记所有匹配项，防止短时间内重复语音指令被多次处理

    def is_query_handled(self, device_id: str, query: str, within_sec: float = 30.0) -> bool:
        """检查某个 query 是否已被轨道1处理过"""
        cutoff_ms = int((time.time() - within_sec) * 1000)
        for m in reversed(self._message_buffer):
            if (m.get("device_id") == device_id
                and m.get("timestamp_ms", 0) >= cutoff_ms
                and m.get("query", "") == query):
                return m.get("handled", False)
        return False

    def try_claim_query(self, device_id: str, query: str, within_sec: float = 30.0,
                        message_ts: Optional[int] = None) -> bool:
        """原子认领一条 query：未处理过则立即标记 handled 并返回 True

        双轨道（对话监控/媒体拦截）并发到达同一指令时只有一个能认领成功，
        消除"先检查、处理后标记"之间隔多个 await 点导致的 TOCTOU 重复执行。
        认领后若处理全部失败，可调用 unmark_query 释放，让另一轨道兜底。

        R-6: within_sec<=0 表示关闭 age 过滤（靠缓冲区反序匹配最近一条），
        避免回调队列排队耗时把指令挤出 30s 窗口后静默丢弃。

        R5-19: 传入 message_ts 时按消息自身时间戳精确匹配这一次回调，
        不再"认领最后一条同文本"——用户连说两遍"下一首"时两条都会被各认领一次。
        """
        cutoff_ms = int((time.time() - within_sec) * 1000) if within_sec and within_sec > 0 else 0
        for m in reversed(self._message_buffer):
            if (m.get("device_id") == device_id
                and m.get("timestamp_ms", 0) >= cutoff_ms
                and m.get("query", "") == query
                and (message_ts is None or m.get("timestamp_ms") == message_ts)):
                if m.get("handled", False):
                    return False
                m["handled"] = True
                return True
        # 缓冲区里找不到（如已滑出 500 条环形缓冲），按已处理对待避免重复执行
        return False

    def unmark_query(self, device_id: str, query: str) -> None:
        """释放认领（认领后处理全部失败时调用，允许另一轨道兜底重试）"""
        for m in reversed(self._message_buffer):
            if (m.get("device_id") == device_id
                and m.get("query", "") == query):
                m["handled"] = False

    async def start(self, devices: Optional[list[dict]] = None) -> None:
        """启动监控

        Args:
            devices: 设备列表 [{"deviceID": "...", "hardware": "...", "name": "..."}, ...]
        """
        if self._enabled:
            return

        if devices:
            from app.config import config as app_config
            selections: dict = app_config.get("device_selections", {})
            selected_count = 0
            for d in devices:
                did = d.get("deviceID", "")
                self._last_timestamps.setdefault(did, 0)
                self._initialized[did] = False  # 标记该设备待首次拉取
                self._device_info[did] = {
                    "hardware": d.get("hardware", ""),
                    "name": d.get("name", ""),
                }
                if selections.get(did, False):
                    selected_count += 1
            if selected_count == 0:
                logger.warning(f"[Monitor] 共 {len(devices)} 个设备，但无一勾选，请前往设备管理页勾选需要监控的设备")
            else:
                logger.info(f"[Monitor] {selected_count}/{len(devices)} 个设备已勾选，仅监控已勾选设备")

        # R-8: 恢复落盘游标（有游标的设备直接视为已完成首拉，不重放窗口内消息）
        self._load_state()

        self._enabled = True
        self._task = asyncio.create_task(self._poll_loop())
        # V-8: 回调 worker 独立于轮询循环，轮询只负责入队
        self._callback_task = asyncio.create_task(self._callback_worker())

    async def stop(self) -> None:
        """停止监控"""
        self._enabled = False
        for task in (self._task, self._callback_task):
            if task:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._task = None
        self._callback_task = None

    def get_messages(self, limit: int = 50, since_ts: int = 0) -> list[dict]:
        """获取消息记录"""
        result = list(self._message_buffer)
        if since_ts > 0:
            result = [m for m in result if m.get("timestamp_ms", 0) > since_ts]
        if limit > 0 and len(result) > limit:
            result = result[-limit:]
        return result

    def get_status(self) -> dict:
        """获取监控状态"""
        return {
            "is_running": self.is_running,
            "device_count": len(self._last_timestamps),
            "message_count": len(self._message_buffer),
            "callback_queue": self._callback_queue.qsize(),
            "last_error": self._last_error,
            "last_voice_ago": self.seconds_since_last_voice(),
            "devices": [
                {
                    "device_id": did,
                    "name": self._device_info.get(did, {}).get("name", ""),
                    "last_ts": ts,
                }
                for did, ts in self._last_timestamps.items()
            ],
        }

    async def _callback_worker(self) -> None:
        """V-8: 串行消费回调队列，轮询不再等待在线搜索等长耗时处理"""
        while self._enabled:
            try:
                device_id, msg = await self._callback_queue.get()
            except asyncio.CancelledError:
                return
            try:
                for name, cb in self._callbacks:
                    try:
                        await cb(device_id, msg)
                    except Exception as e:
                        logger.error("[Monitor] 回调 %s 执行异常: %s", name, e, exc_info=True)
            finally:
                self._callback_queue.task_done()

    async def _poll_loop(self) -> None:
        """轮询循环（异常不静默 + 指数退避防刷屏）"""
        from app.miot.token_refresh import is_token_invalid
        _token_invalid_logged = False
        backoff = self._poll_interval
        while self._enabled:
            # token 失效时暂停轮询，避免疯狂 401（每30秒检查一次是否已重新登录）
            if is_token_invalid():
                if not _token_invalid_logged:
                    logger.warning("[Monitor] token 已失效，暂停轮询等待重新登录")
                    _token_invalid_logged = True
                await asyncio.sleep(30)
                continue
            _token_invalid_logged = False
            try:
                await self._poll_all()
                self._last_error = ""
                backoff = self._poll_interval
            except Exception as e:
                self._last_error = f"poll_all: {e}"
                logger.warning(f"[Monitor] _poll_all 异常: {e}", exc_info=True)
                backoff = min(backoff * 2, 5.0)
            await asyncio.sleep(backoff)

    async def _poll_all(self) -> None:
        """轮询所有已勾选的设备（跳过未勾选的）"""
        from app.config import config as app_config
        selections: dict = app_config.get("device_selections", {})
        selected_ids = [
            did for did in list(self._last_timestamps.keys())
            if selections.get(did, False)
        ]
        if not selected_ids:
            return
        # 并发轮询所有设备，避免单设备耗时拉长整个周期
        await asyncio.gather(
            *[self._poll_device_guarded(did) for did in selected_ids],
            return_exceptions=True
        )

    async def _poll_device_guarded(self, device_id: str) -> None:
        """V-8: 单设备拉取加超时，避免接口抖动阻塞整轮轮询"""
        try:
            await asyncio.wait_for(self._poll_device(device_id), timeout=POLL_TIMEOUT_SEC)
        except asyncio.TimeoutError:
            self._last_error = f"poll timeout ({device_id[:12]})"
            logger.debug("[Monitor] 设备 %s 本轮拉取超时(%.1fs)，跳过", device_id[:12], POLL_TIMEOUT_SEC)
        except Exception as e:
            self._last_error = f"poll: {e}"
            logger.debug("[Monitor] 设备 %s 本轮拉取异常: %s", device_id[:12], e)

    async def _poll_device(self, device_id: str) -> None:
        """轮询单个设备的对话记录

        逻辑：
          1. 首次拉取：只更新 _last_timestamps，不触发回调（避免启动时回放历史）
          2. 后续拉取：时间戳去重 + 缓冲区记录 + 30s 时间窗口过滤 + 多条全部触发
        """
        info = self._device_info.get(device_id, {})
        hardware = info.get("hardware", "")

        # 获取对话记录
        messages = await self._client.get_latest_ask(device_id, hardware, limit=5)

        if not messages:
            # 首拉为空也要置 _initialized：否则设备启动时没说过话，
            # 之后第一条真实语音指令会被当历史消息吞掉（每次重启都重现）
            if not self._initialized.get(device_id, False):
                self._initialized[device_id] = True
                self._last_timestamps[device_id] = 0
            return

        # V-5: 首次拉取只丢弃"早于 FIRST_PULL_SKIP_SEC"的历史消息，
        # 窗口内的消息照常回调（重启容器后第一条语音不再被吞）
        if not self._initialized.get(device_id, False):
            now_ms = int(time.time() * 1000)
            stale_cutoff = now_ms - int(FIRST_PULL_SKIP_SEC * 1000)
            stale = [m for m in messages if m.get("timestamp_ms", 0) <= stale_cutoff]
            stale_max = max((m.get("timestamp_ms", 0) for m in stale), default=0)
            self._last_timestamps[device_id] = stale_max
            self._initialized[device_id] = True
            logger.info(
                "[Monitor] 设备 %s 首次拉取完成: 跳过 %d 条历史(age>%.0fs)，保留 %d 条窗口内消息",
                device_id[:12], len(stale), FIRST_PULL_SKIP_SEC, len(messages) - len(stale),
            )

        last_ts = self._last_timestamps.get(device_id, 0)
        new_messages = []
        max_ts = last_ts

        for msg in messages:
            ts = msg.get("timestamp_ms", 0)

            # 跳过已处理过的记录（基于时间戳去重）
            if ts <= last_ts:
                continue

            # 新记录：存入仪表盘缓冲区
            self._message_buffer.append({
                "device_id": device_id,
                "device_name": info.get("name", ""),
                "timestamp_ms": ts,
                "query": msg.get("query", ""),
                "answer": msg.get("answer", ""),
                "handled": False,
            })
            # E/V-8 观测：记录"说话→被看到"的时延
            self._last_voice_at = time.time()

            # 取最大时间戳防止乱序消息遗漏
            if ts > max_ts:
                max_ts = ts

            # 每条消息独立判断时间窗口（30s，避免时钟漂移导致漏拦）
            now_ms = int(time.time() * 1000)
            age = (now_ms - ts) / 1000
            logger.info(
                "[Monitor] 新消息: device=%s age=%.2fs query=%r",
                device_id[:12], age, msg.get("query", "")[:60],
            )
            if now_ms - ts > MESSAGE_TTL_SEC * 1000:
                logger.debug(
                    "[Monitor] 消息超时跳过回调: device=%s ts=%d age=%.2fs query=%r",
                    device_id[:12], ts, age, msg.get("query", "")[:60]
                )
                continue

            new_messages.append(msg)

        # 更新最后时间戳为最大值
        if max_ts > last_ts:
            self._last_timestamps[device_id] = max_ts
            # R-8: 落盘游标，容器重启后不重放最近 15s 内已处理过的指令
            self._persist_state()

        if not new_messages:
            return

        logger.info(
            "[Monitor] 发现新消息: device=%s count=%d",
            device_id[:12], len(new_messages)
        )

        # V-8: 回调只入队，由 _callback_worker 串行消费（轮询不再被搜索阻塞）
        for msg in new_messages:
            logger.info(
                "[Monitor] 回调入队: device=%s query=%r",
                device_id[:12], msg.get("query", "")[:80]
            )
            try:
                self._callback_queue.put_nowait((device_id, msg))
            except asyncio.QueueFull:
                self._last_error = "callback queue full"
                logger.warning(
                    "[Monitor] 回调队列已满，丢弃消息: device=%s query=%r",
                    device_id[:12], msg.get("query", "")[:60]
                )
