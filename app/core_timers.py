"""睡眠定时（含淡出）与闹钟调度

R6-A10：由 app/core.py 拆分而来，只做物理搬迁，逻辑未改动。
拆分模块统一通过 `_core.<name>` 晚绑定访问 core 提供的符号（函数/常量/可变全局），
使 `core.X = ...` 的 monkeypatch 与全局重绑定语义与拆分前一致。
"""

import asyncio
import logging
import re
import uuid
from datetime import datetime
from datetime import timedelta
from typing import Optional

from app.config import config

logger = logging.getLogger("musicnest")

from app import core as _core  # noqa: E402  循环导入：只做运行期属性访问

__all__ = [
    "_sleep_timer_task",
    "_sleep_timer_remaining",
    "_sleep_timer_mode",
    "_sleep_timer_target_album",
    "_sleep_timer_start_song",
    "_sleep_fade_active",
    "is_sleep_fading",
    "_sleep_fade_out_and_stop",
    "_sleep_timer",
    "_sleep_timer_smart",
    "_alarm_tasks",
    "_alarm_fade_in",
    "_alarm_loop",
    "_restore_alarms",
    "_register_alarm",
    "_parse_timer_minutes",
    "_parse_alarm_from_query",
]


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
    return _core._sleep_fade_active


async def _sleep_fade_out_and_stop(device_id: str) -> None:
    """B2: 睡眠定时到点淡出后停止（sleep_fade_seconds=0 时直接停止）

    淡出期间统一走这里设音量，避免其它音量写入把音量拉回去打断淡出。
    R6-B2: 用 _sleep_fade_active 与 MediaWatcher 的 duck/restore 做仲裁。
    """
    fade = int(config.get("sleep_fade_seconds", 10) or 0)
    client = await _core._check_miot()
    if client and device_id and fade > 0:
        _core._sleep_fade_active = True
        try:
            start_vol = int(_core.play_state.volume or 0)
            step = max(1, int(start_vol / max(1, fade)))
            vol = start_vol
            while vol > 0:
                vol = max(0, vol - step)
                await client.set_volume(device_id, vol)
                await asyncio.sleep(1)
        except Exception as e:
            logger.debug(f"[Timer] 淡出失败（继续停止）: {e}")
        finally:
            _core._sleep_fade_active = False
    if client and device_id:
        await client.stop_all_media(device_id)


async def _sleep_timer(minutes: int):
    """倒计时后停止播放（duration 模式，兼容原有接口）"""
    try:
        total_seconds = minutes * 60
        for remaining in range(total_seconds, 0, -1):
            _core._sleep_timer_remaining = remaining
            await asyncio.sleep(1)
        _core._sleep_timer_remaining = 0
        try:
            client = await _core._check_miot()
            if client and _core.play_state.device_id:
                # B2: 先淡出再停止，避免睡前被突然掐断
                await _core._sleep_fade_out_and_stop(_core.play_state.device_id)
                async with _core._play_lock:
                    _core.play_state.stop_playing()
                logger.info("[Timer] 睡眠定时结束，已停止所有媒体播放")
        except Exception as e:
            logger.error(f"[Timer] 停止播放失败: {e}", exc_info=True)
    finally:
        # L-4: 倒计时结束后重置模式与任务引用，避免状态里残留 mode=duration
        _core._sleep_timer_mode = ""
        _core._sleep_timer_remaining = 0
        _core._sleep_timer_task = None


async def _sleep_timer_smart(mode: str):
    """F5: 智能睡眠定时器 — 监听播放状态变化触发停止

    Args:
        mode: "end_of_song" — 当前歌曲结束后停止
              "end_of_album" — 当前专辑所有歌曲结束后停止
    """
    # 记录启动时的歌曲和专辑
    current_song = _core.play_state.current_song()
    if not current_song:
        logger.warning("[Timer] 智能定时器启动时无播放歌曲，取消")
        return
    _core._sleep_timer_start_song = current_song.get("title", "")
    if mode == "end_of_album":
        _core._sleep_timer_target_album = current_song.get("album", "")

    logger.info(f"[Timer] 智能定时器启动: mode={mode} song={_core._sleep_timer_start_song} album={_core._sleep_timer_target_album}")

    # 轮询监听播放状态变化
    last_song_title = _core._sleep_timer_start_song
    # 目标专辑内已播过的曲目（用于列表循环模式下检测"专辑播完从头开始"）
    seen_album_titles: set = {_core._sleep_timer_start_song}
    my_task = asyncio.current_task()
    while True:
        await asyncio.sleep(2.0)
        # 检查是否被取消或被新 task 替换（避免旧 task 醒来后误操作）
        if _core._sleep_timer_task is not my_task:
            return
        try:
            current = _core.play_state.current_song()
            # 只在真正停止时才触发：
            # - current 为 None 表示歌单播完
            # - _play_start_time==0 且 is_playing=False 表示被 stop_playing 清零（暂停时 _play_start_time 保留）
            if not current or (not _core.play_state.is_playing and _core.play_state._play_start_time == 0):
                logger.info("[Timer] 智能定时器: 播放已停止")
                break
            current_title = current.get("title", "")
            # 单曲循环模式下标题永不变化（音箱自己重播同一首），无法靠标题切换判定
            # 本曲结束：用播放进度超过时长（+3s 容差兜底元数据误差）判定重播点
            if (mode == "end_of_song"
                    and _core.play_state.duration > 0
                    and _core.play_state.is_playing
                    and _core.play_state._play_start_time > 0):
                from app.music.lyrics import estimate_play_position
                pos = estimate_play_position(
                    _core.play_state._play_start_time, _core.play_state.duration,
                    _core.play_state.is_playing, _core.play_state._pause_elapsed,
                )
                if pos >= _core.play_state.duration + 3:
                    logger.info(f"[Timer] 智能定时器: 播放进度已超过歌曲时长（{int(pos)}s/{_core.play_state.duration}s），视为本曲结束")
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
                    if current_album != _core._sleep_timer_target_album:
                        logger.info(f"[Timer] 智能定时器: 专辑已结束 ({_core._sleep_timer_target_album} -> {current_album})")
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
        client = await _core._check_miot()
        if client and _core.play_state.device_id:
            # B2: 智能定时同样淡出后停止
            await _core._sleep_fade_out_and_stop(_core.play_state.device_id)
            async with _core._play_lock:
                _core.play_state.stop_playing()
            logger.info(f"[Timer] 智能定时器触发停止: mode={mode}")
    except Exception as e:
        logger.error(f"[Timer] 智能定时器停止失败: {e}", exc_info=True)
    finally:
        # 只在当前 task 仍是活跃 task 时才清理，避免清清新启动 task 的状态
        if _core._sleep_timer_task is my_task:
            _core._sleep_timer_task = None
            _core._sleep_timer_mode = ""
            _core._sleep_timer_target_album = ""
            _core._sleep_timer_start_song = ""
            _core._sleep_timer_remaining = 0


# ===== 闹钟 =====
_alarm_tasks: dict[str, asyncio.Task] = {}


async def _alarm_fade_in(device_id: str, target: int, seconds: int) -> None:
    """B1: 闹钟渐入——每秒提升 1 档，避免突然最大音量"""

    async def _run():
        client = await _core._check_miot()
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

    _core._create_background_task(_run(), "alarm_fade_in")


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
                client = await _core._check_miot()
                # 用局部变量，避免闹钟触发覆盖用户当前选择的播放设备
                alarm_device_id = _core.play_state.device_id
                if not client or not alarm_device_id:
                    # 尝试获取设备
                    alarm_device_id = await _core._get_target_device()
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
                        alarm_songs = await asyncio.to_thread(_core._playlist_songs_from_config, pl)
                        if not alarm_songs:
                            logger.warning(f"[Alarm] 闹钟歌单 {playlist_id} 为空或歌曲已移除")
                    else:
                        logger.warning(f"[Alarm] 闹钟歌单 {playlist_id} 不存在，回退单曲/默认队列")

                if alarm_songs:
                    async with _core._suppress_native(alarm_device_id) as suppressor:
                        await suppressor.stop()
                        ok = await _core._play_song_list_on_device(alarm_device_id, alarm_songs, 0)
                    async with _core._play_lock:
                        _core.play_state.is_playing = ok
                        if ok:
                            _core.play_state.device_id = alarm_device_id
                    if ok and alarm_volume is not None and fade_in:
                        await _core._alarm_fade_in(alarm_device_id, alarm_volume, int(fade_in))
                    logger.info(f"[Alarm] 闹钟触发: id={alarm_id} 播放歌单 {playlist_id} ok={ok}")
                elif song_index is not None:
                    # 确保 playlist 有歌曲（防止启动后未播放过任何歌曲）
                    # Q-3/R-11: 锁内只做校验与状态赋值，_play_on_device 的设备 IO 移到锁外，
                    # 避免闹钟触发时 /api/player/state、语音回调等排队等锁最长 15s。
                    playlist_ready = False
                    async with _core._play_lock:
                        if not _core.play_state.playlist:
                            _core.play_state.playlist = _core.scanner.get_songs(limit=500)
                        if not _core.play_state.playlist:
                            logger.warning(f"[Alarm] 闹钟 id={alarm_id} 曲库为空，无法播放")
                        else:
                            # 校验 song_index 边界（曲库变化后可能失效）
                            if song_index < 0 or song_index >= len(_core.play_state.playlist):
                                logger.warning(f"[Alarm] 闹钟 id={alarm_id} song_index={song_index} 越界(playlist={len(_core.play_state.playlist)})，改用第一首")
                                song_index = 0
                            # 必须设置 current_index，否则 _play_on_device 内部 current_song() 用旧索引
                            _core.play_state.current_index = song_index
                            _alarm_song = _core.play_state.current_song() or {}
                            if _core.miot_client:
                                _core.miot_client.mark_own_play(
                                    alarm_device_id, _alarm_song.get("title"), _alarm_song.get("duration")
                                )
                            playlist_ready = True
                    if not playlist_ready:
                        continue
                    # 闹钟同样纳入原生压制，避免小爱原生版在 play 之前出声。
                    # R5-02: 压制必须在真正下发 play 之前显式结束——否则最后一批
                    # stop 会在 play 之后到达，把刚起播的闹钟停掉。
                    async with _core._suppress_native(alarm_device_id) as suppressor:
                        await suppressor.stop()
                        ok = await _core._play_on_device(alarm_device_id, song_index)
                    async with _core._play_lock:
                        _core.play_state.is_playing = ok
                        if ok:
                            _core.play_state.device_id = alarm_device_id  # 播放成功后才写回
                            logger.info(f"[Alarm] 闹钟触发: id={alarm_id} 播放歌曲 index={song_index}")
                        else:
                            logger.warning(f"[Alarm] 闹钟 id={alarm_id} 播放失败")
                    if ok and alarm_volume is not None and fade_in:
                        await _core._alarm_fade_in(alarm_device_id, alarm_volume, int(fade_in))
                else:
                    # 播放第一首可用歌曲
                    songs = _core.scanner.get_songs(limit=1)
                    if songs:
                        async with _core._play_lock:
                            _core.play_state.playlist = _core.scanner.get_songs(limit=500)
                            _core.play_state.current_index = 0
                            _alarm_song = _core.play_state.current_song() or {}
                            if _core.miot_client:
                                _core.miot_client.mark_own_play(
                                    alarm_device_id, _alarm_song.get("title"), _alarm_song.get("duration")
                                )
                        async with _core._suppress_native(alarm_device_id) as suppressor:
                            await suppressor.stop()
                            ok = await _core._play_on_device(alarm_device_id, 0)
                        async with _core._play_lock:
                            _core.play_state.is_playing = ok
                            if ok:
                                _core.play_state.device_id = alarm_device_id  # 播放成功后才写回
                        if ok and alarm_volume is not None and fade_in:
                            await _core._alarm_fade_in(alarm_device_id, alarm_volume, int(fade_in))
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
        _core._alarm_tasks.pop(alarm_id, None)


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
        if aid in _core._alarm_tasks:
            _core._alarm_tasks[aid].cancel()
        task = asyncio.create_task(_core._alarm_loop(
            aid, hour, minute, days, song_index,
            playlist_id=str(alarm.get("playlist_id", "") or ""),
            volume=alarm.get("volume"),
            fade_in=int(alarm.get("fade_in", 0) or 0),
            date=str(alarm.get("date", "") or ""),
        ))
        _core._alarm_tasks[aid] = task
        logger.info(f"[Alarm] 恢复闹钟: id={aid} {hour:02d}:{minute:02d}")


def _register_alarm(hour: int, minute: int, song_hint: str, song_index: Optional[int]) -> str:
    """创建闹钟任务并落盘配置，返回 alarm_id（语音正则与引擎两条路径共用）"""
    alarm_id = str(uuid.uuid4())[:8]
    days: list = []  # 默认每天
    task = asyncio.create_task(_core._alarm_loop(alarm_id, hour, minute, days, song_index))
    _core._alarm_tasks[alarm_id] = task
    alarms = config.get("alarms", [])
    alarms.append({
        "id": alarm_id, "hour": hour, "minute": minute,
        "days": days, "song_index": song_index, "enabled": True,
        "song_hint": song_hint or "",
    })
    config.set("alarms", alarms)
    return alarm_id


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
        cn = _core._parse_cn_number(text)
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
