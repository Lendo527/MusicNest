"""设备播放：起播下发、状态校验重试与 UBus 状态解析

R6-A10：由 app/core.py 拆分而来，只做物理搬迁，逻辑未改动。
拆分模块统一通过 `_core.<name>` 晚绑定访问 core 提供的符号（函数/常量/可变全局），
使 `core.X = ...` 的 monkeypatch 与全局重绑定语义与拆分前一致。
"""

import asyncio
import hashlib
import json
import logging
import time

from app.config import config

logger = logging.getLogger("musicnest")

from app import core as _core  # noqa: E402  循环导入：只做运行期属性访问

__all__ = [
    "_song_key",
    "_play_with_verify",
    "_play_on_device",
    "_parse_player_info",
]


def _song_key(filepath: str) -> str:
    """N-4: 稳定的播放键（基于文件路径哈希），避免用曲库下标做 URL 导致切歌错位"""
    return _core.song_key(filepath)


async def _play_with_verify(device_id: str, song_index: int, delay: float = 0.6) -> bool:
    """C⑤: 下发播放后短暂校验设备状态，被外部抢占时补发一次

    小爱原生播放可能在我们 stop 之后才真正起播，导致"命令成功但没声音"。
    这里按报告建议做 0.6s 状态校验 + 一次重试，仍失败则返回结果交给上层提示。
    """
    ok = await _core._play_on_device(device_id, song_index)
    if not ok or not _core.miot_client:
        return ok
    await asyncio.sleep(delay)
    try:
        raw = await asyncio.wait_for(_core.miot_client.get_player_status(device_id), timeout=3.0)
        info = _core._parse_player_info(raw)
    except Exception as e:
        logger.debug(f"[Player] 起播校验查询失败（忽略）: {e}")
        return ok
    if info.get("status") == 1:
        return True
    logger.warning(
        "[Player] 起播后 0.6s 状态校验为 %s，补发一次播放: index=%s device=%s",
        info.get("status"), song_index, device_id[:12],
    )
    return await _core._play_on_device(device_id, song_index)


async def _play_on_device(device_id: str, song_index: int) -> bool:
    """在指定设备上播放指定索引的歌曲，自动根据设备型号选择 API 和转码"""
    try:
        client = await _core._check_miot()
        selections: dict = config.get("device_selections", {})
        if not selections.get(device_id, False):
            logger.warning(f"[Player] 设备未勾选: {device_id[:12]}...")
            return False
        # H-1: localhost 在容器内指向容器自身，音箱无法拉流，直接给出明确错误
        server_host = _core._ensure_server_host()
        if not server_host or "localhost" in server_host or "127.0.0.1" in server_host:
            logger.error(
                "[Player] server_host 仍为 localhost，音箱无法拉取音频；"
                "请在「系统设置 → 服务地址」填写 NAS 的局域网地址"
            )
            return False

        # 通过 filepath 找到正确的 scanner 索引（解决子集播放索引错位）
        # 优先用传入的 song_index 从 playlist 取歌（current_index 可能已被并发修改）
        if 0 <= song_index < len(_core.play_state.playlist):
            song = _core.play_state.playlist[song_index]
        else:
            song = _core.play_state.current_song()
        if not song:
            logger.warning("[Player] 当前无歌曲")
            return False
        filepath = song.get("filepath", "")
        hardware = await _core._get_device_hardware(device_id)
        auto_api = config.get("auto_music_api", True)
        use_music_api = auto_api and _core.needs_music_api(hardware)

        # M-1: 在线歌曲（http URL）走代理播放，不能回落到本地数字索引
        if filepath.startswith(("http://", "https://")):
            url_hash = hashlib.md5(filepath.encode()).hexdigest()[:16]
            _core._online_urls[url_hash] = (filepath, time.time())
            _core._online_urls.move_to_end(url_hash)
            if len(_core._online_urls) > 5000:
                _core._online_urls.popitem(last=False)
            url = f"{server_host}/api/music/proxy/{url_hash}"
            logger.info(f"[Player] 在线歌曲经代理播放: index={song_index} url={url}")
            client.mark_own_play(device_id, song.get("title"), song.get("duration"))
            if use_music_api:
                ok = await client.play_music_url(device_id, url)
            else:
                ok = await client.play_url(device_id, url)
            if ok:
                _core.play_state._play_start_time = time.monotonic()
                _core.play_state._pause_elapsed = 0.0
                # M-2: 切歌后无条件重置时长（取不到时置 0，进度/seek 走"未知时长"分支）
                _core.play_state.duration = int(song.get("duration") or 0)
                # B2: 记录设备/来源/时长（播放历史上限 2000 条）
                _core._create_background_task(
                    _core.record_play_history(
                        filepath, device_id=device_id,
                        source=str(song.get("source") or "online"),
                        duration=int(song.get("duration") or 0),
                    ),
                    "play_history",
                )
            return ok

        real_index = _core.scanner.get_index_by_filepath(filepath)
        if real_index is None:
            logger.warning(f"[Player] 歌曲 filepath 不在扫描器中: {filepath[-60:]}")
            # 不再回落到 song_index（会播放错误歌曲），直接失败并提示
            return False

        # 根据型号决定是否转码
        needs_mp3_flag = _core.needs_mp3(hardware)
        transcode_suffix = "?transcode=1" if needs_mp3_flag else ""
        url = f"{server_host}/api/music/play/key/{_core._song_key(filepath)}{transcode_suffix}"
        logger.info(f"[Player] 构造播放URL: server_host={server_host} song_index={song_index} "
                     f"real_index={real_index} filepath={filepath[-40:]} "
                     f"hardware={hardware!r} needs_mp3={needs_mp3_flag} url={url}")

        # 预转码：fire-and-forget 启动转码（不阻塞 play 命令）
        # 原因：若 await 转码完成（5-8秒），这期间空窗期小爱版会插进来。
        # 改为：立即 play 抢占通道（REPLACE_ALL），后台并行启动转码。
        # 音箱请求 URL 时，HTTP 端点会 await _ensure_transcode_cached 等待转码完成（per-file 锁复用），
        # 确保 FileResponse 返回完整文件（不会 416）。
        if needs_mp3_flag and not filepath.lower().endswith('.mp3'):
            _core._create_background_task(_core._ensure_transcode_cached(filepath), "pretranscode")

        # 自动选择播放 API：auto_music_api 开关 + 型号能力（needs_music_api 当前恒 True，保留作扩展点）
        logger.info(f"[Player] device={device_id[:12]}... hardware={hardware!r} "
                    f"transcode={'yes' if transcode_suffix else 'no'} "
                    f"api={'play_music_url' if use_music_api else 'play_url'}")

        if use_music_api:
            # mark_own_play：告诉 MediaWatcher 这是 musicnest 自己触发的播放，避免误拦截
            # 同时记录下发曲目指纹（B 档：内容不一致时轨道2 仍按原生处理）
            client.mark_own_play(device_id, song.get("title"), song.get("duration"))
            ok = await client.play_music_url(device_id, url)
        else:
            client.mark_own_play(device_id, song.get("title"), song.get("duration"))
            ok = await client.play_url(device_id, url)

        if ok:
            logger.info(f"[Player] UBus 播放命令发送成功: index={song_index} device={device_id[:12]}...")
            _core.play_state._play_start_time = time.monotonic()
            _core.play_state._pause_elapsed = 0.0  # 切歌后重置暂停偏移，避免恢复时回退到旧位置
            # M-2: 切歌时无条件重置时长；取不到时长置 0（前端显示 --:--，seek 拒绝）
            _core.play_state.duration = int(song.get("duration") or 0)
            # R5-A8: 播放开始事件（供 Webhook/SSE/HA 使用，内部非阻塞）
            try:
                from app.events import emit
                emit("play", device_id=device_id, title=song.get("title", ""),
                     artist=song.get("artist", ""), index=song_index)
            except Exception:
                pass
            _core._create_background_task(
                _core.record_play_history(
                    filepath, device_id=device_id,
                    source=str(song.get("source") or "local"),
                    duration=int(song.get("duration") or 0),
                ),
                "play_history",
            )
        else:
            logger.error(f"[Player] UBus 播放命令返回失败: index={song_index} device={device_id[:12]}...")
        return ok
    except Exception as e:
        logger.error(f"[Player] 播放异常: {e}", exc_info=True)
        return False


def _parse_player_info(raw: dict) -> dict:
    """解析 UBus player_get_play_status 响应。

    响应格式: {"code":0, "data":{"info":'{"status":1,"play_song_detail":{"position":12000,"duration":240000,"name":"歌名"}}'}}

    R-10: 与轨道2（MediaWatcher._parse_status_detail）对齐，兼容
        {"status": 1} / {"status": "1"} / {"status": true} / {"status": {"value": 1}}
        以及 data.info 直接是 dict 的形态。

    Returns:
        {"status": int, "position": int(秒), "duration": int(秒), "name": str}
        status: 1=播放中, 0=空闲/暂停; 解析失败返回 {"status": -1, ...}
    """
    result = {"status": -1, "position": 0, "duration": 0, "name": ""}
    if not isinstance(raw, dict):
        return result
    data = raw.get("data")
    info = data.get("info") if isinstance(data, dict) else None
    if info is None:
        info = raw.get("info")
    parsed = info
    if isinstance(info, str):
        try:
            parsed = json.loads(info)
        except (json.JSONDecodeError, TypeError, ValueError):
            return result
    if not isinstance(parsed, dict):
        return result

    status_raw = parsed.get("status")
    if isinstance(status_raw, dict):
        status_raw = status_raw.get("value")
    if isinstance(status_raw, bool):
        result["status"] = int(status_raw)
    elif isinstance(status_raw, (int, float)):
        result["status"] = int(status_raw)
    elif isinstance(status_raw, str) and status_raw.strip().lstrip("+-").isdigit():
        result["status"] = int(status_raw.strip())

    detail = parsed.get("play_song_detail")
    if isinstance(detail, dict):
        try:
            result["position"] = int(detail.get("position", 0)) // 1000  # ms → s
            result["duration"] = int(detail.get("duration", 0)) // 1000
        except (TypeError, ValueError):
            pass
        result["name"] = str(detail.get("name", "") or detail.get("title", ""))
    return result
