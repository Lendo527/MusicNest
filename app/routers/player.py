"""播放器 / 播放控制 / 歌词 / 睡眠定时 / 设备播放（P2-10 从 app/main.py 拆分，逻辑未改动）。"""

from fastapi import APIRouter
import asyncio
import time

import app.core as core
from app.core import (
    PlayMode,
    _PLAY_MODE_ORDER,
    _check_miot,
    _get_device_hardware,
    _get_target_device,
    _is_allowed_device_play_url,
    _is_safe_path,
    _parse_player_info,
    _play_lock,
    _play_on_device,
    _safe_cancel,
    _sleep_timer,
    _sleep_timer_smart,
    config,
    logger,
    needs_mp3,
    needs_music_api,
    play_state,
    scanner,
)


router = APIRouter()

# N-9: 外部播放匹配缓存（song_name -> (ts, matched_song, matched_index)）
_external_match_cache: dict[str, tuple[float, object, object]] = {}


@router.post("/api/device/play")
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


@router.post("/api/device/control")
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


@router.get("/api/player/state")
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
            # N-9: 前端每 5s 轮询一次，外部播放匹配结果缓存 8s，避免每次全库搜索
            cached = _external_match_cache.get(song_name)
            now_ts = time.time()
            if cached and now_ts - cached[0] < 8:
                _, matched_song, matched_index = cached
            else:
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
                if len(_external_match_cache) > 64:
                    _external_match_cache.clear()
                _external_match_cache[song_name] = (now_ts, matched_song, matched_index)
        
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


@router.post("/api/player/play")
async def api_player_play(body: dict) -> dict:
    """播放指定歌曲

    V-12: 锁内只做状态计算，`_play_on_device` 的 1~2s UBus 往返放到锁外，
    避免阻塞 /api/player/state 等读接口。
    """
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
        target = await _get_target_device()
        async with _play_lock:
            if not play_state.device_id:
                play_state.device_id = target
    async with _play_lock:
        if not play_state.device_id:
            return {"code": 1, "msg": "没有可用的播放设备（请确保设备在线且已勾选）"}
        active_device = play_state.device_id
        cur = play_state.current_song() or {}
        core._schedule_play_state_save()
        if core.miot_client:
            core.miot_client.mark_own_play(active_device, cur.get("title"), cur.get("duration"))

    # 实际播放（锁外）
    ok = await _play_on_device(active_device, song_index)
    async with _play_lock:
        if ok:
            play_state.is_playing = True
            play_state._play_start_time = time.monotonic()
        else:
            play_state.stop_playing()
    if not ok:
        return {"code": 1, "msg": "播放指令发送失败"}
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


@router.post("/api/player/toggle_play")
async def api_player_toggle_play(body: dict) -> dict:
    """切换播放/暂停（V-12：设备 IO 放锁外）"""
    device_id = body.get("device_id") or play_state.device_id
    try:
        client = await _check_miot()
        if not device_id:
            return {"code": 1, "msg": "未指定播放设备"}

        async with _play_lock:
            was_playing = play_state.is_playing
            has_song = play_state.current_index is not None
        if was_playing:
            ok = await client.player_pause(device_id)
            if not ok:
                return {"code": 1, "msg": "暂停指令发送失败"}
            async with _play_lock:
                play_state._pause_elapsed = time.monotonic() - play_state._play_start_time
                play_state.is_playing = False
            logger.info(f"[Player] 已暂停 (已播放 {play_state._pause_elapsed:.0f}s)")
        else:
            if not has_song:
                return {"code": 1, "msg": "没有正在播放的歌曲"}
            ok = await client.player_play(device_id)
            if not ok:
                return {"code": 1, "msg": "恢复播放失败"}
            async with _play_lock:
                play_state.is_playing = True
                # 回退开始时间，使估算从暂停位置继续
                play_state._play_start_time = time.monotonic() - play_state._pause_elapsed
            logger.info(f"[Player] 已恢复播放 (从 {play_state._pause_elapsed:.0f}s 继续)")
        core._schedule_play_state_save()
        return {"code": 0, "data": play_state.get_state_dict()}
    except Exception as e:
        logger.error(f"[API] /api/player/toggle_play 切换播放失败: {e}", exc_info=True)
        return {"code": 1, "msg": str(e)}


@router.post("/api/player/pause")
async def api_player_pause(body: dict = None) -> dict:
    """暂停播放（P1-8: 本机播放接管时用于静音音箱）"""
    device_id = ((body or {}).get("device_id") or play_state.device_id)
    try:
        client = await _check_miot()
        if not device_id:
            return {"code": 1, "msg": "未指定播放设备"}
        ok = await client.player_pause(device_id)
        if ok:
            async with _play_lock:
                if play_state.is_playing:
                    play_state._pause_elapsed = time.monotonic() - play_state._play_start_time
                    play_state.is_playing = False
            core._schedule_play_state_save()
        return {"code": 0, "data": {"success": ok}}
    except Exception as e:
        logger.error(f"[API] /api/player/pause 暂停失败: {e}", exc_info=True)
        return {"code": 1, "msg": str(e)}


@router.post("/api/player/next")
async def api_player_next() -> dict:
    """下一曲（V-12：设备 IO 放锁外）"""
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
        device = play_state.device_id
        song = play_state.current_song() or {}
        if device and core.miot_client:
            core.miot_client.mark_own_play(device, song.get("title"), song.get("duration"))
    if not device:
        async with _play_lock:
            play_state.stop_playing()
        return {"code": 0, "data": play_state.get_state_dict()}
    ok = await _play_on_device(device, next_idx)
    async with _play_lock:
        play_state.is_playing = ok
    core._schedule_play_state_save()
    if not ok:
        return {"code": 1, "msg": "播放指令发送失败"}
    return {"code": 0, "data": play_state.get_state_dict()}


@router.post("/api/player/prev")
async def api_player_prev() -> dict:
    """上一曲（V-12：设备 IO 放锁外）"""
    # B9: _get_prev_index 读取 current_index 必须在锁内，避免竞态
    async with _play_lock:
        prev_idx = play_state._get_prev_index()
        if prev_idx is None:
            # 重播当前歌曲
            if play_state.current_index is not None and play_state.device_id:
                replay_idx = play_state.current_index
                device = play_state.device_id
            else:
                return {"code": 0, "data": play_state.get_state_dict(), "msg": "没有上一曲"}
        else:
            play_state.current_index = prev_idx
            replay_idx = prev_idx
            device = play_state.device_id
            song = play_state.current_song() or {}
            if device and core.miot_client:
                core.miot_client.mark_own_play(device, song.get("title"), song.get("duration"))
    if not device:
        async with _play_lock:
            play_state.stop_playing()
        return {"code": 0, "data": play_state.get_state_dict()}
    ok = await _play_on_device(device, replay_idx)
    async with _play_lock:
        play_state.is_playing = ok
    core._schedule_play_state_save()
    if not ok:
        return {"code": 1, "msg": "播放指令发送失败"}
    return {"code": 0, "data": play_state.get_state_dict()}


@router.post("/api/player/mode")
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


@router.post("/api/player/playlist")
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


@router.get("/api/player/progress")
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
@router.get("/api/lyrics/current")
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


@router.get("/api/lyrics/file")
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


@router.post("/api/player/seek")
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


@router.post("/api/player/volume")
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


@router.post("/api/timer/sleep")
async def api_timer_sleep(body: dict) -> dict:
    """设置睡眠定时

    F5: 支持三种模式
    - body 含 "minutes": 倒计时模式（兼容原有）
    - body 含 "mode": "end_of_song" — 播完当前歌曲后停止
    - body 含 "mode": "end_of_album" — 播完当前专辑后停止
    """

    mode = body.get("mode", "")
    # N-11: 非空且不在枚举内 → 明确报错，避免静默降级成 30 分钟倒计时（到点意外停播）
    if mode and mode not in ("end_of_song", "end_of_album"):
        return {"code": 1, "msg": f"不支持的 mode: {mode}（仅 end_of_song / end_of_album）"}
    if mode in ("end_of_song", "end_of_album"):
        # 智能模式
        if core._sleep_timer_task:
            await _safe_cancel(core._sleep_timer_task)
        core._sleep_timer_mode = mode
        core._sleep_timer_remaining = 0
        core._sleep_timer_task = asyncio.create_task(_sleep_timer_smart(mode))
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
    if core._sleep_timer_task:
        await _safe_cancel(core._sleep_timer_task)
    core._sleep_timer_mode = "duration"
    core._sleep_timer_task = asyncio.create_task(_sleep_timer(minutes))
    logger.info(f"[Timer] 睡眠定时设置: {minutes} 分钟")
    return {"code": 0, "data": {"minutes": minutes, "mode": "duration"}}


@router.get("/api/timer/sleep")
async def api_timer_sleep_status() -> dict:
    """获取睡眠定时状态"""
    active = core._sleep_timer_task is not None and not core._sleep_timer_task.done()
    return {
        "code": 0,
        "data": {
            "active": active,
            "remaining_seconds": core._sleep_timer_remaining,
            "mode": core._sleep_timer_mode,
        }
    }


@router.post("/api/timer/sleep/cancel")
async def api_timer_sleep_cancel() -> dict:
    """取消睡眠定时"""
    if core._sleep_timer_task:
        await _safe_cancel(core._sleep_timer_task)
        core._sleep_timer_task = None
    core._sleep_timer_remaining = 0
    core._sleep_timer_mode = ""
    return {"code": 0, "msg": "已取消"}
