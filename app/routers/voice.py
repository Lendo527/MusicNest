"""语音指令 / 对话监控 / 闹钟 / 歌单（P2-10 从 app/main.py 拆分，逻辑未改动）。"""

from fastapi import APIRouter
import asyncio
import uuid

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
    # M-5: 非法 hour/minute 不再 500
    try:
        hour = int(body.get("hour", 8))
        minute = int(body.get("minute", 0))
    except (TypeError, ValueError):
        return {"code": 1, "msg": "hour/minute 必须是整数"}
    days = body.get("days", [])  # 0=Mon ... 6=Sun
    song_index = body.get("song_index")
    song_hint = body.get("song_hint", "")

    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return {"code": 1, "msg": "时间格式错误"}
    # N-12: bool 是 int 的子类，必须用 type() 严格判定，否则 [true] 会被落盘成周一
    if not isinstance(days, list) or any((type(d) is not int) or d < 0 or d > 6 for d in days):
        return {"code": 1, "msg": "days 必须是 0-6 的整数数组"}
    if song_index is not None and not isinstance(song_index, int):
        return {"code": 1, "msg": "song_index 必须是整数"}

    task = asyncio.create_task(_alarm_loop(alarm_id, hour, minute, days, song_index))
    _alarm_tasks[alarm_id] = task

    alarm_config = {
        "id": alarm_id, "hour": hour, "minute": minute,
        "days": days, "song_index": song_index, "enabled": True,
        "song_hint": song_hint,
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
