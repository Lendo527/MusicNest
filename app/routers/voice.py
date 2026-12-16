"""语音指令 / 对话监控 / 闹钟 / 歌单（P2-10 从 app/main.py 拆分，逻辑未改动）。"""

from fastapi import APIRouter
import asyncio
import time
import uuid
from collections import deque

import app.core as core
from app.core import (
    VoiceCommand,
    _alarm_loop,
    _alarm_tasks,
    _default_commands,
    _safe_cancel,
    _serialize_commands,
    _validate_voice_command_payload,
    config,
    datetime,
    logger,
    voice_engine,
)


router = APIRouter()


@router.get("/api/monitor/status")
async def api_monitor_status() -> dict:
    """获取对话监控状态（第二轮 A⑤：附带 last_error 与轨道2 各设备失败数）"""
    data = core.monitor.get_status() if core.monitor else {
        "is_running": False, "device_count": 0, "message_count": 0,
    }
    data["media_watcher"] = core.media_watcher.get_status() if core.media_watcher else {
        "is_running": False, "devices": [],
    }
    if not data.get("last_error") and core.media_watcher:
        data["last_error"] = core.media_watcher.get_status().get("last_error", "")
    return {"code": 0, "data": data}


@router.get("/api/monitor/messages")
async def api_monitor_messages(limit: int = 50) -> dict:
    """获取对话消息"""
    if core.monitor:
        msgs = core.monitor.get_messages(limit=limit)
        return {"code": 0, "data": msgs}
    return {"code": 0, "data": []}


@router.post("/api/alarm")
async def api_alarm_create(body: dict) -> dict:
    """创建闹钟"""
    alarm_id = str(uuid.uuid4())[:8]
    # M-5/R5-12/R6-08: 严格整数——布尔/浮点/字符串不再被 int() 静默截断
    raw_hour = body.get("hour", 8)
    raw_minute = body.get("minute", 0)
    if type(raw_hour) is not int or type(raw_minute) is not int:
        return {"code": 1, "msg": "hour/minute 必须是整数"}
    hour = raw_hour
    minute = raw_minute
    days = body.get("days", [])  # 0=Mon ... 6=Sun
    song_index = body.get("song_index")
    song_hint = body.get("song_hint", "")
    # B1: 闹钟升级——歌单/音量/渐入/一次性日期
    playlist_id = str(body.get("playlist_id", "") or "")
    raw_volume = body.get("volume")
    raw_fade = body.get("fade_in", 0)
    date = str(body.get("date", "") or "").strip()

    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return {"code": 1, "msg": "时间格式错误"}
    # N-12: bool 是 int 的子类，必须用 type() 严格判定，否则 [true] 会被落盘成周一
    if not isinstance(days, list) or any((type(d) is not int) or d < 0 or d > 6 for d in days):
        return {"code": 1, "msg": "days 必须是 0-6 的整数数组"}
    if song_index is not None and type(song_index) is not int:
        return {"code": 1, "msg": "song_index 必须是整数"}
    if raw_volume is not None and (type(raw_volume) is not int or not (0 <= raw_volume <= 100)):
        return {"code": 1, "msg": "volume 必须是 0-100 的整数"}
    if type(raw_fade) is not int or not (0 <= raw_fade <= 300):
        return {"code": 1, "msg": "fade_in 必须是 0-300 的整数秒"}
    if date:
        from datetime import datetime as _dt
        try:
            _dt.strptime(date, "%Y-%m-%d")
        except ValueError:
            return {"code": 1, "msg": "date 格式必须是 YYYY-MM-DD"}
    if playlist_id:
        if not any(p.get("id") == playlist_id for p in config.get("playlists", [])):
            return {"code": 1, "msg": "歌单不存在"}

    task = asyncio.create_task(_alarm_loop(
        alarm_id, hour, minute, days, song_index,
        playlist_id=playlist_id, volume=raw_volume, fade_in=raw_fade, date=date,
    ))
    _alarm_tasks[alarm_id] = task

    alarm_config = {
        "id": alarm_id, "hour": hour, "minute": minute,
        "days": days, "song_index": song_index, "enabled": True,
        "song_hint": song_hint,
        "playlist_id": playlist_id, "volume": raw_volume,
        "fade_in": raw_fade, "date": date,
    }
    alarms = config.get("alarms", [])
    alarms.append(alarm_config)
    config.set("alarms", alarms)

    return {"code": 0, "data": alarm_config}


@router.get("/api/alarm")
async def api_alarm_list() -> dict:
    """列出所有闹钟"""
    return {"code": 0, "data": config.get("alarms", [])}


@router.post("/api/alarm/delete")
async def api_alarm_delete(body: dict) -> dict:
    """删除闹钟"""
    alarm_id = body.get("id", "")
    if alarm_id in _alarm_tasks:
        await _safe_cancel(_alarm_tasks[alarm_id])
        _alarm_tasks.pop(alarm_id, None)
    alarms = [a for a in config.get("alarms", []) if a.get("id") != alarm_id]
    config.set("alarms", alarms)
    return {"code": 0}


@router.get("/api/playlist")
async def api_playlist_list() -> dict:
    """获取所有歌单"""
    playlists = config.get("playlists", [])
    return {"code": 0, "data": playlists}


@router.post("/api/playlist")
async def api_playlist_create(body: dict) -> dict:
    """创建歌单 {name}"""
    raw_name = body.get("name", "")
    if not isinstance(raw_name, str):
        return {"code": 1, "msg": "歌单名称必须是字符串"}
    name = raw_name.strip()
    if not name:
        return {"code": 1, "msg": "歌单名称不能为空"}
    playlists = config.get("playlists", [])
    # 检查重名
    for pl in playlists:
        if pl.get("name") == name:
            return {"code": 1, "msg": "同名歌单已存在"}
    playlist_id = str(uuid.uuid4())[:8]
    playlist = {
        "id": playlist_id,
        "name": name,
        "songs": [],
        "created_at": datetime.now().isoformat(),
    }
    playlists.append(playlist)
    config.set("playlists", playlists)
    logger.info(f"[Playlist] 创建歌单: id={playlist_id} name={name}")
    return {"code": 0, "data": playlist}


@router.post("/api/playlist/import")
async def api_playlist_import_route(body: dict) -> dict:
    """B4: 导入 M3U（静态路由必须先于 /api/playlist/{playlist_id} 注册）"""
    return await _import_m3u(body)


@router.post("/api/playlist/{playlist_id}")
async def api_playlist_update(playlist_id: str, body: dict) -> dict:
    """更新歌单 {name?, songs?}"""
    # N-6/N-7: 入参类型校验——name 必须是非空字符串，songs 必须是字符串列表
    if not isinstance(body, dict):
        return {"code": 1, "msg": "请求体必须是 JSON 对象"}
    if "name" in body:
        if not isinstance(body["name"], str):
            return {"code": 1, "msg": "歌单名称必须是字符串"}
        if not body["name"].strip():
            return {"code": 1, "msg": "歌单名称不能为空"}
    if "songs" in body:
        songs_in = body["songs"]
        if not isinstance(songs_in, list) or not all(isinstance(x, str) for x in songs_in):
            return {"code": 1, "msg": "songs 必须是字符串数组"}
    playlists = config.get("playlists", [])
    for pl in playlists:
        if pl.get("id") == playlist_id:
            if "name" in body:
                new_name = body["name"].strip()
                # 检查重名（排除自己）
                for pl2 in playlists:
                    if pl2.get("id") != playlist_id and pl2.get("name") == new_name:
                        return {"code": 1, "msg": "同名歌单已存在"}
                pl["name"] = new_name
            if "songs" in body:
                pl["songs"] = list(body["songs"])
            config.set("playlists", playlists)
            logger.info(f"[Playlist] 更新歌单: id={playlist_id}")
            return {"code": 0, "data": pl}
    return {"code": 1, "msg": "歌单不存在"}


@router.get("/api/playlist/{playlist_id}/export.m3u")
async def api_playlist_export_m3u(playlist_id: str):
    """B4: 导出歌单为 M3U（兼容 VLC/foobar2000/手机播放器）

    使用 NAS 绝对路径；同时给出扩展信息便于支持 EXTINF 的播放器显示歌名。
    """
    from fastapi import Response
    from urllib.parse import quote as _quote

    playlists = config.get("playlists", [])
    pl = next((p for p in playlists if p.get("id") == playlist_id), None)
    if not pl:
        return {"code": 1, "msg": "歌单不存在"}
    paths = [str(p) for p in (pl.get("songs") or []) if isinstance(p, str)]
    songs = await asyncio.to_thread(
        lambda: [s for fp in paths if (s := core.scanner.get_song_by_filepath(fp))]
    )

    def _clean(text: str) -> str:
        return str(text or "").replace("\r", " ").replace("\n", " ")

    lines = ["#EXTM3U", f"#PLAYLIST:{_clean(pl.get('name', ''))}"]
    for s in songs:
        duration = int(s.get("duration") or -1)
        title = _clean(s.get("title") or "")
        artist = _clean(s.get("artist") or "")
        lines.append(f"#EXTINF:{duration},{artist} - {title}".rstrip(" -"))
        lines.append(str(s.get("filepath") or ""))
    body = "\n".join(lines) + "\n"
    filename = _quote(f"{pl.get('name', 'playlist')}.m3u")
    return Response(
        body,
        media_type="audio/x-mpegurl",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}"},
    )


async def _import_m3u(body: dict) -> dict:
    """B4: 导入 M3U/M3U8（按音乐库根目录解析相对路径，越界/不存在条目跳过）

    body: {name?, playlist_id?, m3u: "<文本>"}；playlist_id 存在时追加到该歌单。
    """
    from pathlib import Path

    if not isinstance(body, dict):
        return {"code": 1, "msg": "请求体必须是 JSON 对象"}
    content = body.get("m3u", body.get("content", ""))
    if not isinstance(content, str) or not content.strip():
        return {"code": 1, "msg": "缺少 m3u 内容"}
    if len(content) > 2 * 1024 * 1024:
        return {"code": 1, "msg": "M3U 文件过大（上限 2MB）"}

    # R6-B8: 多音乐根目录——相对路径按第一根解析，绝对路径只要落在任一配置根内即可
    music_roots = [
        Path(root).resolve()
        for root in (config.music_roots() or [config.get("music_path", "/music")])
    ]
    music_root = music_roots[0]

    def _in_music_roots(path: Path) -> bool:
        for root in music_roots:
            try:
                path.relative_to(root)
                return True
            except ValueError:
                continue
        return False

    raw_lines = [ln.strip() for ln in content.splitlines()]
    candidates: list[str] = []
    # R5-15: 越界/无法解析的条目也要计入 skipped，前端"跳过 N 条"才可信
    skipped = 0
    for ln in raw_lines:
        if not ln or ln.startswith("#"):
            continue
        # Windows 播放器导出的路径用反斜杠
        ln = ln.replace("\\", "/")
        p = Path(ln)
        if not p.is_absolute():
            p = music_root / ln
        try:
            resolved = p.resolve()
        except OSError:
            skipped += 1
            continue
        # 路径必须在音乐库内（防 ../ 逃逸），且真实存在于索引中
        if not _in_music_roots(resolved):
            skipped += 1
            continue
        candidates.append(str(resolved))

    added: list[str] = []
    for fp in candidates:
        idx = await asyncio.to_thread(core.scanner.get_index_by_filepath, fp)
        if idx is None:
            skipped += 1
            continue
        if fp not in added:
            added.append(fp)

    playlists = config.get("playlists", [])
    playlist_id = str(body.get("playlist_id", "") or "")
    if playlist_id:
        pl = next((p for p in playlists if p.get("id") == playlist_id), None)
        if not pl:
            return {"code": 1, "msg": "目标歌单不存在"}
        existing = [s for s in (pl.get("songs") or []) if isinstance(s, str)]
        merged = existing + [fp for fp in added if fp not in existing]
        pl["songs"] = merged
        config.set("playlists", playlists)
        return {"code": 0, "data": {"playlist_id": playlist_id, "added": len(merged) - len(existing), "skipped": skipped}}

    name = body.get("name", "")
    name = name.strip() if isinstance(name, str) else ""
    if not name:
        name = "导入歌单"
    if any(p.get("name") == name for p in playlists):
        name = f"{name}-{datetime.now().strftime('%m%d%H%M')}"
    playlist = {
        "id": str(uuid.uuid4())[:8],
        "name": name,
        "songs": added,
        "created_at": datetime.now().isoformat(),
    }
    playlists.append(playlist)
    config.set("playlists", playlists)
    logger.info(f"[Playlist] 导入 M3U: id={playlist['id']} added={len(added)} skipped={skipped}")
    return {"code": 0, "data": {"playlist_id": playlist["id"], "added": len(added), "skipped": skipped}}


@router.post("/api/playlist/{playlist_id}/delete")
async def api_playlist_delete(playlist_id: str) -> dict:
    """删除歌单"""
    playlists = config.get("playlists", [])
    new_list = [pl for pl in playlists if pl.get("id") != playlist_id]
    if len(new_list) == len(playlists):
        return {"code": 1, "msg": "歌单不存在"}
    config.set("playlists", new_list)
    logger.info(f"[Playlist] 删除歌单: id={playlist_id}")
    return {"code": 0, "msg": "已删除"}


@router.post("/api/playlist/{playlist_id}/add")
async def api_playlist_add_song(playlist_id: str, body: dict) -> dict:
    """向歌单添加歌曲 {filepath}"""
    filepath = body.get("filepath")
    if not filepath:
        return {"code": 1, "msg": "缺少 filepath"}
    # N-6: 非字符串 filepath 不能被强行 str() 后落盘（会污染歌单并连带打挂其它端点）
    if not isinstance(filepath, str):
        return {"code": 1, "msg": "filepath 必须是字符串"}
    playlists = config.get("playlists", [])
    for pl in playlists:
        if pl.get("id") == playlist_id:
            songs = pl.get("songs", [])
            if filepath not in songs:
                songs.append(filepath)
                pl["songs"] = songs
                config.set("playlists", playlists)
                logger.info(f"[Playlist] 添加歌曲: playlist={playlist_id} filepath={filepath[-40:]}")
                return {"code": 0, "data": pl}
            return {"code": 0, "data": pl, "msg": "歌曲已在歌单中"}
    return {"code": 1, "msg": "歌单不存在"}


@router.post("/api/playlist/{playlist_id}/remove")
async def api_playlist_remove_song(playlist_id: str, body: dict) -> dict:
    """从歌单移除歌曲 {filepath}"""
    filepath = body.get("filepath")
    if not filepath:
        return {"code": 1, "msg": "缺少 filepath"}
    filepath = str(filepath)
    playlists = config.get("playlists", [])
    for pl in playlists:
        if pl.get("id") == playlist_id:
            songs = pl.get("songs", [])
            if filepath in songs:
                songs.remove(filepath)
                pl["songs"] = songs
                config.set("playlists", playlists)
                logger.info(f"[Playlist] 移除歌曲: playlist={playlist_id}")
                return {"code": 0, "data": pl}
            return {"code": 0, "data": pl, "msg": "歌曲不在歌单中"}
    return {"code": 1, "msg": "歌单不存在"}


# C1: 通用文本意图 API 的简易限流（单用户内网，30 次/分钟足够自动化使用）
_intent_calls: deque = deque(maxlen=120)


@router.post("/api/voice/intent")
async def api_voice_intent(body: dict) -> dict:
    """C1: 通用文本意图接口——"用一句话控制 MusicNest"

    供 Home Assistant / iOS 快捷指令 / 自写脚本调用。复用与真实语音完全相同的
    匹配与执行链，返回 matched/type/argument/result_text，便于自动化判断结果。

    安全边界：文本 ≤200 字、30 次/分钟限流、只允许已勾选设备（与 /api/player/* 同级）。
    """
    if not isinstance(body, dict):
        return {"code": 1, "msg": "请求体必须是 JSON 对象"}
    text = body.get("text", "")
    if not isinstance(text, str) or not text.strip():
        return {"code": 1, "msg": "缺少 text"}
    # R5-21: README 写"限 200 字"，超长不能再静默截断后仍进入匹配
    if len(text.strip()) > 200:
        return {"code": 1, "msg": "文本过长（最多 200 字）"}
    text = text.strip()

    now = time.time()
    while _intent_calls and now - _intent_calls[0] > 60:
        _intent_calls.popleft()
    if len(_intent_calls) >= 30:
        return {"code": 1, "msg": "请求过于频繁（限 30 次/分钟）"}
    _intent_calls.append(now)

    match = voice_engine.match_command(text)
    if not match:
        return {"code": 0, "data": {"matched": False, "text": text, "result_text": ""}}

    device_id = str(body.get("device_id", "") or "")
    if device_id and not (config.get("device_selections", {}) or {}).get(device_id, False):
        return {"code": 1, "msg": "设备未勾选，请先在设备管理页启用"}
    if not device_id:
        device_id = core.play_state.device_id or await core._get_target_device()
    if not device_id:
        return {"code": 1, "msg": "没有可用设备（请先登录并勾选音箱）"}

    msg = {"query": text, "answer": "", "timestamp_ms": int(time.time() * 1000)}
    try:
        # _claimed=True：跳过消息缓冲区认领（外部调用没有 monitor 消息记录）
        await core._on_voice_message(device_id, msg, _claimed=True)
    except Exception as e:
        logger.error(f"[Intent] 执行失败: {e}", exc_info=True)
        return {"code": 1, "msg": f"执行失败: {e}"}

    return {
        "code": 0,
        "data": {
            "matched": True,
            "text": text,
            "type": match.command.type,
            "keyword": match.keyword,
            "argument": match.argument,
            "param": match.command.param,
            "device_id": device_id,
            # 早返回分支（定时/seek/查询）没有 result_text 时给出通用可读结果
            "result_text": core._last_voice_result or _intent_fallback_text(match.command.type),
        },
    }


def _intent_fallback_text(cmd_type: str) -> str:
    return {
        "sleep_timer": "已设置睡眠定时",
        "sleep_timer_end_song": "已设置播完当前歌曲后停止",
        "sleep_timer_end_album": "已设置播完当前专辑后停止",
        "cancel_timer": "已取消定时",
        "seek_forward": "已快进",
        "seek_backward": "已后退",
        "seek_start": "已回到开头",
        "play_artist": "已按歌手播放",
        "create_alarm": "已设置闹钟",
        "query_current_song": "已查询当前歌曲",
    }.get(cmd_type, "已执行")


@router.get("/api/voice/types")
async def api_voice_types() -> dict:
    """A4: 语音指令类型枚举 + 元数据（前端下拉/校验由此驱动，新增类型只改后端注册表）"""
    meta = core.VOICE_TYPE_META
    return {
        "code": 0,
        "data": [
            {"type": t, "label": m.get("label", t), "params": m.get("params", [])}
            for t, m in meta.items()
        ],
    }


def _dry_run_executable(match) -> tuple[bool, str]:
    """R5-16: 判断命中结果在真机上是否"可执行"

    只做参数可解析性检查（不触发任何副作用）：音量必须有数字或静音映射，
    定时/闹钟必须能解析出时间。
    """
    cmd_type = match.command.type
    arg = (match.argument or "").strip()
    if cmd_type == "set_volume" and (match.command.param or "absolute") == "absolute":
        parsed = core._volume_from_command(arg, match.keyword)
        if parsed is None:
            return False, "命中但参数无法解析为 0-100 音量（可加“静音/百分之三十”等说法）"
        if parsed > 100:
            return True, "音量将限制为 100"
        if parsed < 0:
            return True, "音量将限制为 0"
    if cmd_type == "create_alarm":
        if not core._parse_alarm_from_query(arg):
            return False, "命中但未解析出具体时间（可加“早上七点半”等说法）"
    if cmd_type == "sleep_timer":
        if core._parse_timer_minutes(arg) is None:
            return False, "命中但未解析出分钟数"
    return True, ""


@router.post("/api/voice/test")
async def api_voice_test(body: dict) -> dict:
    """R4-12: 试说（dry-run）——只返回匹配结果，不触发播放/拦截等任何副作用"""
    if not isinstance(body, dict):
        return {"code": 1, "msg": "请求体必须是 JSON 对象"}
    text = body.get("text", "")
    if not isinstance(text, str):
        return {"code": 1, "msg": "text 必须是字符串"}
    text = text.strip()
    if not text:
        return {"code": 1, "msg": "请输入要试说的文本"}
    if len(text) > 200:
        return {"code": 1, "msg": "试说文本过长（最多 200 字）"}
    match = voice_engine.match_command(text)
    if not match:
        return {"code": 0, "data": {"matched": False, "text": text}}
    executable, warning = _dry_run_executable(match)
    return {
        "code": 0,
        "data": {
            "matched": True,
            "text": text,
            "type": match.command.type,
            "keyword": match.keyword,
            "argument": match.argument,
            "param": match.command.param,
            "score": len(match.keyword or ""),
            "source": "rule",
            "executable": executable,
            "warning": warning,
        },
    }


@router.get("/api/voice/misses")
async def api_voice_misses() -> dict:
    """R4-12: 最近未命中的语音文本（内存最多 20 条，重启清空）"""
    return {"code": 0, "data": voice_engine.get_recent_misses()}


@router.get("/api/voice/commands")
async def api_voice_commands() -> dict:
    """获取所有语音指令"""
    return {"code": 0, "data": _serialize_commands()}


@router.post("/api/voice/commands")
async def api_voice_add_command(body: dict) -> dict:
    """添加语音指令"""
    _validate_voice_command_payload(body)
    cmd_type = body.get("type")
    keywords = body.get("keywords", [])
    param = body.get("param")
    enabled = body.get("enabled", True)

    cmd = VoiceCommand(type=cmd_type, keywords=keywords, param=param, enabled=enabled,
                       id=uuid.uuid4().hex[:12])
    voice_engine.add_command(cmd)
    config.set("voice_commands", _serialize_commands())
    logger.info(f"[VoiceCmd] 新增指令: type={cmd_type} keywords={keywords}")
    return {"code": 0, "msg": "添加成功", "data": _serialize_commands()}


@router.put("/api/voice/commands/by-id/{cmd_id}")
async def api_voice_update_command_by_id(cmd_id: str, body: dict) -> dict:
    """N-7: 按稳定 id 更新语音指令（前端不再依赖数组下标）"""
    commands = voice_engine.commands
    index = next((i for i, c in enumerate(commands) if getattr(c, "id", "") == cmd_id), -1)
    if index < 0:
        return {"code": 1, "msg": "指令不存在"}
    return await api_voice_update_command(index, body)


@router.delete("/api/voice/commands/by-id/{cmd_id}")
async def api_voice_delete_command_by_id(cmd_id: str) -> dict:
    """N-7: 按稳定 id 删除语音指令"""
    commands = voice_engine.commands
    index = next((i for i, c in enumerate(commands) if getattr(c, "id", "") == cmd_id), -1)
    if index < 0:
        return {"code": 1, "msg": "指令不存在"}
    return await api_voice_delete_command(index)


@router.put("/api/voice/commands/{index}")
async def api_voice_update_command(index: int, body: dict) -> dict:
    """更新指定索引的语音指令"""
    commands = voice_engine.commands
    if index < 0 or index >= len(commands):
        return {"code": 1, "msg": "索引越界"}

    old = commands[index]
    merged = {
        "type": body.get("type", old.type),
        "keywords": body.get("keywords", old.keywords),
        "param": body.get("param", old.param),
        "enabled": body.get("enabled", old.enabled),
    }
    _validate_voice_command_payload(merged)

    updated = VoiceCommand(id=old.id or uuid.uuid4().hex[:12], **merged)

    all_cmds = voice_engine.commands
    all_cmds[index] = updated
    voice_engine.set_commands(all_cmds)
    config.set("voice_commands", _serialize_commands())
    logger.info(f"[VoiceCmd] 更新指令 [{index}]: type={updated.type}")
    return {"code": 0, "msg": "更新成功", "data": _serialize_commands()}


@router.delete("/api/voice/commands/{index}")
async def api_voice_delete_command(index: int) -> dict:
    """删除指定索引的语音指令"""
    removed = voice_engine.remove_command(index)
    if removed is None:
        return {"code": 1, "msg": "索引越界"}
    config.set("voice_commands", _serialize_commands())
    logger.info(f"[VoiceCmd] 删除指令 [{index}]: type={removed.type}")
    return {"code": 0, "msg": "删除成功", "data": _serialize_commands()}


@router.post("/api/voice/commands/reset")
async def api_voice_reset_commands() -> dict:
    """重置为默认语音指令"""
    voice_engine.set_commands(_default_commands())
    config.set("voice_commands", _serialize_commands())
    logger.info("[VoiceCmd] 已重置为默认指令")
    return {"code": 0, "msg": "重置成功", "data": _serialize_commands()}


@router.get("/api/voice/status")
async def api_voice_status() -> dict:
    """语音引擎状态"""
    return {
        "code": 0,
        "data": {
            "enabled": voice_engine.enabled,
            "total_commands": len(voice_engine.commands),
        },
    }
