"""语音指令执行层：播放/传输/模式/音量/闹钟/下载各 handler

R6-A10：由 app/core.py 拆分而来，只做物理搬迁，逻辑未改动。
拆分模块统一通过 `_core.<name>` 晚绑定访问 core 提供的符号（函数/常量/可变全局），
使 `core.X = ...` 的 monkeypatch 与全局重绑定语义与拆分前一致。
"""

import asyncio
import hashlib
import logging
import re
import time
from typing import Optional

from app.config import config
from app.core_tasks import _NativeSuppressor

logger = logging.getLogger("musicnest")

from app import core as _core  # noqa: E402  循环导入：只做运行期属性访问

__all__ = [
    "_play_online_song",
    "_voice_speak",
    "_play_song_list_on_device",
    "_find_song_index_by_hint",
    "_exec_sleep_timer",
    "_exec_sleep_timer_end",
    "_exec_cancel_timer",
    "_exec_alarm_from_query",
    "_exec_query_current_song",
    "_exec_seek",
    "_exec_play_artist",
    "_play_voice_song_list",
    "_exec_play_album",
    "_exec_play_style",
    "_exec_play_song",
    "_exec_next",
    "_exec_previous",
    "_exec_stop",
    "_exec_play_playlist",
    "_exec_play_favorite",
    "_exec_play_recent",
    "_exec_set_play_mode",
    "_exec_set_volume",
    "_exec_create_alarm",
    "_exec_download_current",
    "_exec_download",
    "_enrich_playlist_metadata",
    "_download_via_kuwo",
    "_exec_multiroom_play",
    "_exec_multiroom_stop",
]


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
    if not _core.miot_client:
        logger.warning("[VoiceCmd] 未登录小米账号，无法在线播放")
        return False, None, None

    # 并行获取 hardware，与搜索同时进行（避免串行等待 2 秒）
    hardware_task = asyncio.create_task(_core._get_device_hardware(device_id))
    # F1: 启用聚合搜索时并发查询酷我+网易云，否则用单源酷我
    if config.get("aggregate_search_enabled", True):
        from app.search.aggregate import aggregate_search_by_keyword
        kw_result = await aggregate_search_by_keyword(keyword)
    else:
        kw_result = await _core.search_by_keyword(keyword)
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
    _core._online_urls[url_hash] = (play_url_raw, time.time())
    _core._online_urls.move_to_end(url_hash)
    if len(_core._online_urls) > 5000:
        _core._online_urls.popitem(last=False)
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
    _core.miot_client.mark_own_play(device_id, _online_title, _online_duration)
    # 提前 mark_query_handled：避免 play 执行期间 MediaWatcher 反查到未处理 query 重复触发
    # 必须传原始用户语音文本（如"放一首周杰伦的晴天"），而非搜索词（如"晴天"），
    # 因为 monitor 用精确字符串匹配 message_buffer 中的原始 query
    if mark_query_handled and _core.monitor:
        _core.monitor.mark_query_handled(device_id, original_query or keyword)

    # R-3/N-4: 压制循环必须先停掉并等待在途 stop 落定，再发 play。
    # 否则 play_music_url 的 UBus 往返（1~2s）期间循环仍在发 stop，
    # 最后一批 stop 可能在 REPLACE_ALL 之后到达，把自己刚起播的音频停掉。
    if suppress is not None:
        await suppress.stop()

    if _core.needs_music_api(hardware):
        play_call = lambda: _core.miot_client.play_music_url(device_id, proxied_url)  # noqa: E731
    else:
        play_call = lambda: _core.miot_client.play_url(device_id, proxied_url)  # noqa: E731

    ok = await play_call()
    if ok:
        # C⑤/R-3: 在线路径同样做 0.6s 状态校验，被外部抢占时补发一次
        await asyncio.sleep(0.6)
        try:
            raw = await asyncio.wait_for(_core.miot_client.get_player_status(device_id), timeout=3.0)
            status = _core._parse_player_info(raw).get("status")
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
    client = _core.miot_client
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


async def _play_song_list_on_device(device_id: str, songs: list[dict], start_index: int = 0) -> bool:
    """把给定歌曲列表设为当前播放队列并在设备上起播

    V-12: 状态更新在锁内，设备 IO（1~2s 的 UBus 往返）放到锁外，
    避免阻塞 /api/player/state 等读接口。
    """
    if not songs:
        return False
    start_index = max(0, min(start_index, len(songs) - 1))
    async with _core._play_lock:
        _core.play_state.playlist = list(songs)
        _core.play_state.current_index = start_index
        _core.play_state.device_id = device_id
        song = _core.play_state.current_song() or {}
        if _core.miot_client:
            _core.miot_client.mark_own_play(device_id, song.get("title"), song.get("duration"))
        _core._schedule_play_state_save()
    ok = await _core._play_on_device(device_id, start_index)
    async with _core._play_lock:
        if ok:
            _core.play_state.is_playing = True
            _core.play_state._play_start_time = time.monotonic()
    return ok


async def _find_song_index_by_hint(song_hint: str) -> Optional[int]:
    """按歌名提示在本地曲库中定位索引（闹钟创建用，失败返回 None）"""
    results = await asyncio.to_thread(_core.scanner.search, song_hint)
    if not results:
        return None
    all_songs = _core.scanner.get_songs(limit=500)
    for i, s in enumerate(all_songs):
        if s.get("filepath") == results[0].get("filepath"):
            return i
    return None


async def _exec_sleep_timer(device_id: str, query: str, minutes: int) -> None:
    """X 分钟后停止播放"""
    if _core._sleep_timer_task:
        await _core._safe_cancel(_core._sleep_timer_task)
    _core._sleep_timer_mode = "duration"
    _core._sleep_timer_task = asyncio.create_task(_core._sleep_timer(minutes))
    logger.info(f"[VoiceCmd] 睡眠定时: {minutes} 分钟")


async def _exec_sleep_timer_end(device_id: str, query: str, mode: str) -> None:
    """播完这首 / 播完当前专辑就停"""
    if _core._sleep_timer_task:
        await _core._safe_cancel(_core._sleep_timer_task)
    _core._sleep_timer_mode = mode
    _core._sleep_timer_remaining = 0
    _core._sleep_timer_task = asyncio.create_task(_core._sleep_timer_smart(mode))
    if mode == "end_of_song":
        logger.info("[VoiceCmd] 智能定时: 播完当前歌曲后停止")
    else:
        logger.info("[VoiceCmd] 智能定时: 播完当前专辑后停止")


async def _exec_cancel_timer(device_id: str, query: str, _payload) -> None:
    if _core._sleep_timer_task:
        await _core._safe_cancel(_core._sleep_timer_task)
        _core._sleep_timer_task = None
    _core._sleep_timer_mode = ""
    _core._sleep_timer_remaining = 0
    logger.info("[VoiceCmd] 取消睡眠定时")


async def _exec_alarm_from_query(device_id: str, query: str, alarm_match: tuple) -> None:
    """正则路径创建闹钟（"每天早上X点播放" / "X点播放XXX"）"""
    hour_val, minute_val, song_hint = alarm_match
    song_index = await _core._find_song_index_by_hint(song_hint) if song_hint else None
    _core._register_alarm(hour_val, minute_val, song_hint or "", song_index)
    logger.info(
        f"[VoiceCmd] 创建闹钟: {hour_val:02d}:{minute_val:02d}"
        f"{' 歌曲:' + song_hint if song_hint else ''}"
    )


async def _exec_query_current_song(device_id: str, query: str, _payload) -> None:
    """播报当前歌曲信息（TTS 受 voice_feedback_enabled 控制）"""
    song = _core.play_state.current_song()
    if song:
        title = song.get("title", "未知")
        artist = song.get("artist", "未知歌手")
        album = song.get("album", "")
        info = f"当前播放: {artist} - {title}"
        if album:
            info += f" (专辑: {album})"
        logger.info(f"[VoiceCmd] 歌曲信息查询: {info}")
        # P0-4: 开启语音反馈时播报歌手+歌名
        await _core._voice_speak(device_id, f"{artist} 的 {title}" if artist else title)
        # 通过日志反馈（TTS 已移除，用户在 Web UI 可见）
        if _core.monitor:
            _core.monitor.mark_query_handled(device_id, query)
        return
    logger.info("[VoiceCmd] 歌曲信息查询: 当前无播放")
    await _core._voice_speak(device_id, "当前没有播放中的歌曲")
    if _core.monitor:
        _core.monitor.mark_query_handled(device_id, query)


async def _exec_seek(device_id: str, query: str, payload: tuple) -> None:
    """快进 / 后退 / 回到开头（统一 3s 请求级超时，避免卡住回调队列）"""
    direction, seconds = payload
    if _core.miot_client and _core.play_state.device_id:
        try:
            if direction == "start":
                await asyncio.wait_for(
                    _core.miot_client.seek(_core.play_state.device_id, 0), timeout=3.0
                )
                logger.info("[VoiceCmd] 回到开头")
            else:
                # 获取当前进度（用 _parse_player_info 解析 UBus 响应中的 info JSON）
                # R-12: 加请求级超时，避免接口抖动时单条 seek 占住回调队列 15s
                progress_resp = await asyncio.wait_for(
                    _core.miot_client.get_player_status(_core.play_state.device_id), timeout=3.0
                )
                if progress_resp:
                    info = _core._parse_player_info(progress_resp)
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
                        _core.miot_client.seek(_core.play_state.device_id, int(pos)), timeout=3.0
                    )
                    logger.info(f"[VoiceCmd] {label} {seconds}s -> pos={int(pos)}s")
        except Exception as e:
            label = "回到开头" if direction == "start" else ("快进" if direction == "forward" else "后退")
            logger.warning(f"[VoiceCmd] {label}失败: {e}")
    if _core.monitor:
        _core.monitor.mark_query_handled(device_id, query)


async def _exec_play_artist(device_id: str, query: str, artist_name: str) -> None:
    """播放 XX 的歌：本地曲库按歌手搜索并起播"""
    local_results = await asyncio.to_thread(_core.scanner.search, artist_name)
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
        async with _core._play_lock:
            _core.play_state.playlist = playlist
            _core.play_state.current_index = 0
            _core.play_state.device_id = device_id
        if _core.miot_client:
            # R5-02: 压制循环必须在 play 之前结束
            async with _core._suppress_native(device_id) as suppressor:
                await suppressor.stop()
                ok = await _core._play_on_device(device_id, 0)
                if ok:
                    async with _core._play_lock:
                        _core.play_state.is_playing = True
                        _core.play_state._play_start_time = time.monotonic()
                    logger.info(f"[VoiceCmd] 按歌手播放: {artist_name} ({len(playlist)} 首)")
    else:
        logger.info(f"[VoiceCmd] 本地无歌手 {artist_name} 的歌曲")
    if _core.monitor:
        _core.monitor.mark_query_handled(device_id, query)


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
    async with _core._play_lock:
        _core.play_state.playlist = playlist
        _core.play_state.current_index = 0
        _core.play_state.device_id = device_id
    if _core.miot_client:
        # R5-02: 压制循环必须在 play 之前结束
        async with _core._suppress_native(device_id) as suppressor:
            await suppressor.stop()
            ok = await _core._play_on_device(device_id, 0)
            if ok:
                async with _core._play_lock:
                    _core.play_state.is_playing = True
                    _core.play_state._play_start_time = time.monotonic()
                logger.info(f"[VoiceCmd] {label} ({len(playlist)} 首)")


async def _exec_play_album(device_id: str, query: str, payload: dict) -> None:
    """R6-B7: 播放专辑（payload: {album, artist?}）"""
    album = str(payload.get("album", "") or "")
    artist = str(payload.get("artist", "") or "")
    songs = _core._album_tracks(album, artist)
    await _core._play_voice_song_list(
        device_id, songs, f"按专辑播放: {artist + ' - ' if artist else ''}{album}"
    )
    if _core.monitor:
        _core.monitor.mark_query_handled(device_id, query)


async def _exec_play_style(device_id: str, query: str, payload: dict) -> None:
    """R6-B7: 播放年代/风格（payload: {keyword, kind}）"""
    keyword = str(payload.get("keyword", "") or "")
    songs = _core._style_tracks(keyword)
    await _core._play_voice_song_list(device_id, songs, f"按年代/风格播放: {keyword}")
    if _core.monitor:
        _core.monitor.mark_query_handled(device_id, query)


# ── VoiceEngine 匹配后的执行 handler ──
async def _exec_play_song(device_id: str, query: str, result) -> Optional[str]:
    """播放歌曲（本地命中优先，未命中走在线）；该分支自行收尾，返回 None 表示跳过公共收尾"""
    # 立即启动 stop_all_media（抢先劫持，打断小爱原生播放）
    # 注意：不能 fire-and-forget，否则 stop 命令可能在 play_music_url 之后到达音箱，
    # 把刚启动的播放给停掉（本地播放路径的竞态条件）。
    # 在线路径因 kuwo 搜索耗时，stop 会在 play 之前完成；本地路径必须显式 await。
    stop_task = None
    if _core.miot_client and device_id:
        stop_task = _core._create_background_task(_core.miot_client.stop_all_media(device_id), "stop_all_media")

    song_name = result.argument or query
    # online_only_voice 开关：语音指令只走在线播放（避免NAS转码耗时），web页面点播不受影响
    online_only_voice = config.get("online_only_voice", False)
    if online_only_voice:
        local_results = []
        logger.info(f"[VoiceCmd] online_only_voice 已开启，跳过本地搜索直接走在线: {song_name}")
    else:
        local_results = await asyncio.to_thread(_core.scanner.search, song_name)

    if local_results:
        # 本地命中：压制循环覆盖"等待stop_all_media + 状态更新"，
        # V-7: play_music_url 放到压制结束之后下发，避免水印音在压制窗口外起播。
        real_index = 0
        target = local_results[0]
        async with _core._suppress_native(device_id):
            # 等 stop_all_media 完成，确保 stop 命令在 play 之前到达音箱
            if stop_task:
                try:
                    await asyncio.wait_for(stop_task, timeout=3.5)
                except Exception as e:
                    logger.warning(f"[VoiceCmd] stop_all_media 等待失败: {e}")

            # 本地命中：直接 play_url
            all_songs = _core.scanner.get_songs(limit=5000)
            target_path = target.get("filepath", "")
            real_index = next(
                (i for i, s in enumerate(all_songs) if s.get("filepath") == target_path), None
            )
            async with _core._play_lock:
                if real_index is None:
                    real_index = 0
                    _core.play_state.playlist = list(local_results)
                else:
                    _core.play_state.playlist = list(all_songs)
                # 传赋值后的 playlist 对象本身（而非 all_songs）：
                # enrich 内通过身份校验防止 await 期间歌单被替换后写错位置
                new_playlist = _core.play_state.playlist
                _core.play_state.current_index = real_index
                _core.play_state.device_id = device_id

                # 元数据查询改 fire-and-forget（不阻塞播放）
                _core._create_background_task(_core._enrich_playlist_metadata(song_name, real_index, new_playlist), "enrich_metadata")

                # 记录下发曲目指纹（B 档）：轨道2 用它区分"自己下发的同一首"与"原生起播的另一首"
                if _core.miot_client:
                    _core.miot_client.mark_own_play(device_id, target.get("title"), target.get("duration"))

                # 提前 mark_query_handled：避免 _play_on_device 执行期间 MediaWatcher 反查到未处理 query 重复触发
                if _core.monitor:
                    _core.monitor.mark_query_handled(device_id, query)
                _core._schedule_play_state_save()

        # V-7/V-12: 压制结束、锁释放后再下发播放；C⑤: 带一次状态校验重试
        ok = await _core._play_with_verify(device_id, real_index)
        async with _core._play_lock:
            if ok:
                _core.play_state.is_playing = True
                _core.play_state._play_start_time = time.monotonic()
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
        if _core.monitor:
            _core.monitor.mark_query_handled(device_id, query)
        return None
    # 本地未命中：在线搜索
    # R-3/N-4: 压制循环只覆盖"搜索 + URL处理 + 等待stop"，
    # play 由 _play_online_song 在压制结束后下发（含 0.6s 状态校验）。
    async with _core._suppress_native(device_id) as suppressor:
        ok, song, song_data = await _core._play_online_song(
            device_id, song_name, stop_task=stop_task, mark_query_handled=True,
            original_query=query, suppress=suppressor,
        )
        if song:
            async with _core._play_lock:
                if ok:
                    _core.play_state.playlist = [song]
                    _core.play_state.current_index = 0
                    _core.play_state.device_id = device_id
                    _core.play_state.duration = int(song_data.get("duration", 0))
                    _core.play_state.is_playing = True
                    _core.play_state._play_start_time = time.monotonic()
                    logger.info(f"[VoiceCmd] 在线播放: {song['artist']} - {song['title']}")
                else:
                    logger.warning(f"[VoiceCmd] 在线播放失败: {song['title']}")

    if _core.monitor:
        _core.monitor.mark_query_handled(device_id, query)
    return None


async def _exec_next(device_id: str, query: str, result) -> str:
    next_idx = _core.play_state._get_next_index()
    # SINGLE 模式下 _get_next_index 返回 None，但用户明确要求"下一首"时应强制切到下一首
    if next_idx is None and _core.play_state.mode == _core.PlayMode.SINGLE and _core.play_state.playlist:
        nxt = (_core.play_state.current_index or 0) + 1
        if nxt < len(_core.play_state.playlist):
            next_idx = nxt
    device = _core.play_state.device_id or device_id
    if next_idx is not None and device:
        # V-7: 上下首同样纳入原生压制；V-12: 设备 IO 放到锁外
        async with _core._suppress_native(device):
            if _core.miot_client:
                await _core.miot_client.stop_all_media(device)
            async with _core._play_lock:
                _core.play_state.current_index = next_idx
                song = _core.play_state.current_song() or {}
                if _core.miot_client:
                    _core.miot_client.mark_own_play(device, song.get("title"), song.get("duration"))
                _core._schedule_play_state_save()
        ok = await _core._play_on_device(device, next_idx)
        async with _core._play_lock:
            if ok:
                _core.play_state.is_playing = True
                song = _core.play_state.current_song()
                song_title = song.get("title", "") if song else ""
                return f"已切换到《{song_title}》"
            return "切换失败"
    if _core.play_state.playlist:
        # 已 stop_all_media 但无下一曲，同步停止状态
        if _core.miot_client and device:
            await _core.miot_client.stop_all_media(device)
        async with _core._play_lock:
            _core.play_state.stop_playing()
        return "没有下一首了"
    return "播放列表为空"


async def _exec_previous(device_id: str, query: str, result) -> str:
    prev_idx = _core.play_state._get_prev_index()
    device = _core.play_state.device_id or device_id
    if prev_idx is not None and device:
        async with _core._suppress_native(device):
            if _core.miot_client:
                await _core.miot_client.stop_all_media(device)
            async with _core._play_lock:
                _core.play_state.current_index = prev_idx
                song = _core.play_state.current_song() or {}
                if _core.miot_client:
                    _core.miot_client.mark_own_play(device, song.get("title"), song.get("duration"))
                _core._schedule_play_state_save()
        ok = await _core._play_on_device(device, prev_idx)
        async with _core._play_lock:
            if ok:
                _core.play_state.is_playing = True
                song = _core.play_state.current_song()
                song_title = song.get("title", "") if song else ""
                return f"已切换到《{song_title}》"
            return "切换失败"
    if _core.play_state.current_index is not None and device:
        # 已是第一首，重播当前
        async with _core._suppress_native(device):
            if _core.miot_client:
                await _core.miot_client.stop_all_media(device)
        ok = await _core._play_on_device(device, _core.play_state.current_index)
        async with _core._play_lock:
            if ok:
                _core.play_state.is_playing = True
        return "已是第一首，重新播放" if ok else "重播失败"
    # 已 stop_all_media 但无当前歌曲，同步停止状态
    if _core.miot_client and device:
        await _core.miot_client.stop_all_media(device)
    async with _core._play_lock:
        _core.play_state.stop_playing()
    return "没有正在播放的歌曲"


async def _exec_stop(device_id: str, query: str, result) -> str:
    if _core.miot_client:
        await _core.miot_client.stop_all_media(device_id)
    async with _core._play_lock:
        _core.play_state.stop_playing()
    return "已停止播放"


async def _exec_play_playlist(device_id: str, query: str, result) -> str:
    """P0-3: 支持"播放歌单 睡前"点名 Web 歌单（含模糊匹配与序位）"""
    arg = (result.argument or "").strip()
    start_index = 0
    # 解析序位："第三首" / "第3首"
    ordinal_match = re.search(r'第?\s*([零一二两三四五六七八九十百\d]+)\s*首', arg or "")
    if ordinal_match:
        ordinal = _core._parse_cn_number(ordinal_match.group(1))
        if ordinal and ordinal > 0:
            start_index = ordinal - 1
        arg = (arg[:ordinal_match.start()] + arg[ordinal_match.end():]).strip()
    arg = re.sub(r'^(的|歌单)', '', arg).strip()

    target_playlist = _core._match_playlist_by_name(arg) if arg else None
    if arg and target_playlist is None:
        names = [pl.get("name", "") for pl in config.get("playlists", [])]
        if names:
            return f"没有找到歌单「{arg}」，现有歌单：{'、'.join(names[:5])}"
        return "还没有创建歌单，请先在网页的歌单管理中创建"

    if target_playlist is not None:
        songs = await asyncio.to_thread(_core._playlist_songs_from_config, target_playlist)
        playlist_label = target_playlist.get("name", arg)
        if not songs:
            songs = []
            return f"歌单「{playlist_label}」为空或歌曲已移除"
    else:
        songs = _core.scanner.get_songs(limit=500)
        playlist_label = ""
    if songs:
        # V-7: 歌单播放同样纳入原生压制，play 在压制结束后下发
        async with _core._suppress_native(device_id):
            if _core.miot_client and device_id:
                await _core.miot_client.stop_all_media(device_id)
        ok = await _core._play_song_list_on_device(device_id, songs, start_index)
        if ok:
            return f"正在播放歌单「{playlist_label}」" if playlist_label else "正在播放歌单"
        return "播放失败"
    return ""


async def _exec_play_favorite(device_id: str, query: str, result) -> str:
    """P1-7: "播放我喜欢的" → 收藏列表"""
    paths = await _core.get_favorite_filepaths()
    songs = await asyncio.to_thread(_core._songs_with_index, paths) if paths else []
    if not songs:
        return "还没有收藏歌曲，可以在网页音乐库里点小心心收藏"
    async with _core._suppress_native(device_id):
        if _core.miot_client and device_id:
            await _core.miot_client.stop_all_media(device_id)
    ok = await _core._play_song_list_on_device(device_id, songs, 0)
    return "正在播放我的收藏" if ok else "播放失败"


async def _exec_play_recent(device_id: str, query: str, result) -> str:
    """P1-7: "播放最近播放" → 播放历史"""
    paths = await _core.get_history_filepaths(50)
    songs = await asyncio.to_thread(_core._songs_with_index, paths) if paths else []
    if not songs:
        return "还没有播放记录"
    async with _core._suppress_native(device_id):
        if _core.miot_client and device_id:
            await _core.miot_client.stop_all_media(device_id)
    ok = await _core._play_song_list_on_device(device_id, songs, 0)
    return "正在播放最近播放" if ok else "播放失败"


async def _exec_set_play_mode(device_id: str, query: str, result) -> str:
    param = result.command.param
    mode_map = {
        "random": _core.PlayMode.SHUFFLE,
        "single": _core.PlayMode.SINGLE_LOOP,
        "loop": _core.PlayMode.LIST_LOOP,
        "order": _core.PlayMode.LIST,
    }
    mode_names = {"random": "随机", "single": "单曲循环", "loop": "列表循环", "order": "顺序"}

    # "循环播放XXX" 带歌曲名时，用户期望单曲循环（循环播放这首歌）
    # 否则"循环播放"（不带歌曲名）仍为列表循环
    arg = (result.argument or "").strip()
    if param == "loop" and arg:
        param = "single"
        logger.info(f"[VoiceCmd] 带歌曲名的'循环播放'识别为单曲循环: {arg}")

    if param in mode_map:
        async with _core._play_lock:
            _core.play_state.mode = mode_map[param]
        logger.info(f"[VoiceCmd] 播放模式切换为: {_core.play_state.mode.value}")
        result_text = f"已切换到{mode_names.get(param, param)}模式"
    else:
        result_text = "模式切换失败"

    # 特殊处理："循环播放XXX" / "随机播放XXX" 等，XXX 是歌曲名时，切换模式后播放该歌曲
    if arg and _core.miot_client and device_id:
        logger.info(f"[VoiceCmd] set_play_mode 带歌曲名，尝试播放: {arg}")
        # 启动 stop_all_media（set_play_mode 分支没有 stop_task，这里创建）
        stop_task2 = _core._create_background_task(_core.miot_client.stop_all_media(device_id), "stop_all_media")
        # 复用 play_song 的处理逻辑
        if config.get("online_only_voice", False):
            local_results = []
        else:
            local_results = await asyncio.to_thread(_core.scanner.search, arg)
        if local_results:
            try:
                await asyncio.wait_for(stop_task2, timeout=3.5)
            except Exception as e:
                logger.warning(f"[VoiceCmd] stop_all_media 等待失败: {e}")
            all_songs = _core.scanner.get_songs(limit=5000)
            target = local_results[0]
            target_path = target.get("filepath", "")
            real_index = next(
                (i for i, s in enumerate(all_songs) if s.get("filepath") == target_path), None
            )
            # R-11: 本地分支补压制；锁内只做状态赋值，设备 IO 移到锁外
            ok = False
            # R5-02: 先结束压制循环再下发 play，避免 stop 晚于 play 把自己停掉
            async with _core._suppress_native(device_id) as suppressor:
                async with _core._play_lock:
                    if real_index is None:
                        real_index = 0
                        _core.play_state.playlist = list(local_results)
                    else:
                        _core.play_state.playlist = list(all_songs)
                    _core.play_state.current_index = real_index
                    _core.play_state.device_id = device_id
                    # 提前 mark_own_play：避免 MediaWatcher 误拦截
                    if _core.miot_client:
                        _core.miot_client.mark_own_play(device_id)
                await suppressor.stop()
                ok = await _core._play_on_device(device_id, real_index)
                async with _core._play_lock:
                    if ok:
                        _core.play_state.is_playing = True
            if ok:
                logger.info(f"[VoiceCmd] 模式+本地播放: {target.get('title', arg)}")
                result_text = f"已切换到{mode_names.get(param, param)}模式，播放 {target.get('title', arg)}"
        else:
            # 在线搜索（压制循环覆盖搜索+处理，play 在压制结束后下发）
            async with _core._suppress_native(device_id) as suppressor:
                ok, song_dict, song_data = await _core._play_online_song(
                    device_id, arg, stop_task=stop_task2,
                    mark_query_handled=True, original_query=query,
                    suppress=suppressor,
                )
                if song_dict:
                    async with _core._play_lock:
                        _core.play_state.playlist = [song_dict]
                        _core.play_state.current_index = 0
                        _core.play_state.device_id = device_id
                        _core.play_state.duration = int(song_data.get("duration", 0) or 0)
                        if ok:
                            _core.play_state.is_playing = True
                            _core.play_state._play_start_time = time.monotonic()
                            logger.info(f"[VoiceCmd] 模式+在线播放: {song_dict.get('artist')} - {song_dict.get('title')}")
                            result_text = f"已切换到{mode_names.get(param, param)}模式，播放 {song_dict.get('title', arg)}"
    return result_text


async def _exec_set_volume(device_id: str, query: str, result) -> str:
    param = result.command.param
    arg = result.argument
    parsed = None
    if param == "absolute":
        # 支持中文数字（如"百分之三十" → 30）、阿拉伯数字与"静音/关闭音量"
        parsed = _core._volume_from_command(arg, result.keyword)
        vol = parsed if parsed is not None else _core.play_state.volume
    elif param == "up":
        vol = min(100, _core.play_state.volume + 10)
    elif param == "down":
        vol = max(0, _core.play_state.volume - 10)
    else:
        vol = _core.play_state.volume

    # R6-10: 超范围明确 clamp，并把实际生效值告诉用户（不再静默）
    clamped = min(100, max(0, vol))
    if clamped != vol:
        logger.info(f"[VoiceCmd] 音量 {vol} 超出 0-100，已限制为 {clamped}")
        vol = clamped
    if _core.miot_client:
        await _core.miot_client.set_volume(device_id, vol)
    async with _core._play_lock:
        _core.play_state.volume = vol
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
    alarm_match = _core._parse_alarm_from_query(alarm_text) if alarm_text else None
    if not alarm_match:
        return "没听清闹钟时间，试试说「设置闹钟 每天早上8点播放」"
    hour_val, minute_val, song_hint = alarm_match
    song_index = await _core._find_song_index_by_hint(song_hint) if song_hint else None
    _core._register_alarm(hour_val, minute_val, song_hint or "", song_index)
    log_msg = f"创建闹钟: 每天 {hour_val:02d}:{minute_val:02d}"
    if song_hint:
        log_msg += f" 歌曲: {song_hint}"
    logger.info(f"[VoiceCmd] {log_msg}")
    song_info = f" 播放《{song_hint}》" if song_hint else ""
    return f"已创建闹钟，每天 {hour_val:02d}:{minute_val:02d}{song_info}"


async def _exec_download_current(device_id: str, query: str, result) -> str:
    """下载当前播放的歌曲：判断是否本地，非本地走下载流程"""
    song = _core.play_state.current_song()
    if not song:
        return "没有正在播放的歌曲"
    filepath = song.get("filepath", "")
    # 判断是否本地歌曲：filepath 在 scanner 中存在
    is_local = bool(filepath) and _core.scanner.get_index_by_filepath(filepath) is not None
    if is_local:
        return "当前歌曲已在本地，无需下载"
    # 在线播放的歌曲，从标题+歌手构建搜索词
    title = song.get("title") or song.get("display_title") or ""
    artist = song.get("artist") or song.get("display_artist") or ""
    keyword = f"{artist} {title}".strip() if artist else title
    if not keyword:
        return "无法获取当前歌曲信息"
    # 后台执行避免阻塞语音回调链
    _core._create_background_task(_core._download_via_kuwo(keyword), "voice_download_current")
    return f"正在后台下载: {keyword}"


async def _exec_download(device_id: str, query: str, result) -> str:
    """直接下载指定歌曲：argument 为搜索词"""
    keyword = result.argument
    if not keyword:
        return "请告诉我要下载哪首歌，比如「下载 周杰伦 青花瓷」"
    _core._create_background_task(_core._download_via_kuwo(keyword), "voice_download")
    return f"正在后台下载: {keyword}"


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
        kw_search = await _core.search_by_keyword(song_name)
        if kw_search.get("code") == 0 and kw_search.get("data"):
            online = kw_search["data"]
            if real_index is not None and real_index < len(playlist):
                async with _core._play_lock:
                    # 锁内身份校验：playlist 在 await 期间可能已被整体替换
                    if _core.play_state.playlist is playlist and real_index < len(playlist):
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
        results = await _core.kuwo_search(keyword, limit=1, skip_formats=True)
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
        await _core.add_task(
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


# ===== R6-B9: 全屋语音（可选，默认无关键词，需用户在语音指令页自行添加） =====

async def _exec_multiroom_play(device_id: str, query: str, result) -> str:
    """语音「全屋播放」：对全部已配置分组下发同步播放

    该类型默认不注册关键词（`_default_commands` 不含），用户可在「语音指令」页
    新增 type=multiroom_play 的指令；未开启多房间时只回提示、不做任何设备操作。
    """
    from app.multiroom import MultiRoomError, multiroom
    if not multiroom.enabled():
        return "多房间同步未开启"
    try:
        data = await multiroom.play_all_rooms()
    except MultiRoomError as e:
        return f"全屋播放失败: {e}"
    started = set(data.get("started") or [])
    if not started:
        return "全屋播放失败：没有可用设备"
    return f"已向 {len(started)} 台设备下发全屋播放"


async def _exec_multiroom_stop(device_id: str, query: str, result) -> str:
    """语音「全屋停止」：停止全部已配置分组的设备（逐设备独立）"""
    from app.multiroom import MultiRoomError, multiroom
    if not multiroom.enabled():
        return "多房间同步未开启"
    try:
        data = await multiroom.stop_all_rooms()
    except MultiRoomError as e:
        return f"全屋停止失败: {e}"
    stopped = set(data.get("stopped") or [])
    if not stopped:
        return "全屋停止失败：没有可用设备"
    return f"已停止 {len(stopped)} 台设备"
