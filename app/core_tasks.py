"""后台任务管理与小爱原生播放压制器

R6-A10：由 app/core.py 拆分而来，只做物理搬迁，逻辑未改动。
拆分模块统一通过 `_core.<name>` 晚绑定访问 core 提供的符号（函数/常量/可变全局），
使 `core.X = ...` 的 monkeypatch 与全局重绑定语义与拆分前一致。
"""

import asyncio
import logging
from typing import Optional

logger = logging.getLogger("musicnest")

from app import core as _core  # noqa: E402  循环导入：只做运行期属性访问

__all__ = [
    "_background_tasks",
    "_create_background_task",
    "_safe_cancel",
    "_NativeSuppressor",
    "_suppress_native",
]


_background_tasks: set = set()  # 强引用，防止后台任务被 GC 回收


def _create_background_task(coro, name: str = ""):
    """创建后台任务并自动记录异常"""
    task = asyncio.create_task(coro)
    _core._background_tasks.add(task)
    def _on_done(t: asyncio.Task):
        _core._background_tasks.discard(t)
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
            self._client = await _core._check_miot()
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
        await _core._safe_cancel(self._loop_task)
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
    return _core._NativeSuppressor(device_id)
