"""下载队列 / 歌单监听 / 双源在线搜索（P2-10 从 app/main.py 拆分，逻辑未改动）。"""

from fastapi import APIRouter
import asyncio
import time
import uuid

from app.core import (
    _find_playlist_sync_index,
    add_task,
    cancel_task,
    clear_finished_tasks,
    config,
    delete_task,
    get_download_stats,
    get_synced_ids,
    get_task_by_id,
    get_tasks,
    kuwo_search,
    logger,
    netease_get_playlist_tracks,
    netease_search,
    record_sync,
    retry_all_failed,
    update_task_status,
)


router = APIRouter()

# R3-06: 音质取值归一化（前端可选 FLAC/320K/192K/128K）；未指定时才由 flac_priority 决定默认
_FORMAT_ALIASES = {
    "flac": "flac", "ape": "ape", "mp3": "mp3",
    "320k": "320k", "320": "320k",
    "192k": "192k", "192": "192k",
    "128k": "128k", "128": "128k",
}


def _resolve_format_type(body: dict) -> tuple[str, str]:
    """R3-06: 返回 (任务格式, 错误信息)

    显式选择优先；留空/auto 时才按 download.flac_priority 决定默认值，
    不再无条件把用户选的 320K/128K 覆盖成 flac。
    """
    raw = str(body.get("format_type", "") or "").strip().lower()
    if raw in ("", "auto"):
        default = "flac" if config.get("download", {}).get("flac_priority", True) else "mp3"
        return default, ""
    norm = _FORMAT_ALIASES.get(raw)
    if not norm:
        return "", f"不支持的音质: {raw}（可选 flac/320k/192k/128k/mp3）"
    return norm, ""


@router.get("/api/search/online")
async def api_search_online(keyword: str = "", search_type: str = "song", source: str = "all", limit: int = 20) -> dict:
    """在线音乐搜索（酷我 + 网易云）
    search_type: song(歌曲), artist(歌手), album(专辑)
    """
    # N-17: docstring 必须在函数首行，limit 归一化放在其之后，/docs 才有接口说明
    limit = min(max(limit, 1), 50)
    if not keyword:
        return {"code": 1, "msg": "缺少 keyword", "data": []}

    tasks = []
    if source in ("all", "kuwo"):
        tasks.append(kuwo_search(keyword, limit=limit, search_type=search_type, skip_formats=True))
    if source in ("all", "netease"):
        cookie = config.get("netease", {}).get("cookie", "")
        tasks.append(netease_search(keyword, limit=limit, search_type=search_type, cookie=cookie, skip_formats=True))

    if not tasks:
        return {"code": 1, "msg": "无效的音源", "data": []}

    results_lists = await asyncio.gather(*tasks, return_exceptions=True)

    all_results = []
    for r in results_lists:
        if isinstance(r, list):
            all_results.extend(r)

    # 所有结果全量发送到前端（前端自己按 title|artist 分组合并显示多音源）
    return {"code": 0, "data": [r.to_dict() for r in all_results]}


@router.get("/api/artist/{source}/{artist_id}")
async def api_artist_detail(source: str, artist_id: str) -> dict:
    """获取歌手详情（基本信息 + 热门歌曲 + 专辑列表）"""
    try:
        if source == "kuwo":
            from app.search.kuwo import get_artist_detail as kuwo_artist
            data = await kuwo_artist(artist_id)
        elif source == "netease":
            from app.search.netease import get_artist_detail as netease_artist
            data = await netease_artist(artist_id)
        else:
            return {"code": 1, "msg": f"不支持的音源: {source}"}
        return {"code": 0, "data": data}
    except Exception as e:
        logger.error(f"[Artist] 获取歌手详情失败: {e}", exc_info=True)
        return {"code": 1, "msg": str(e)}


@router.get("/api/album/{source}/{album_id}")
async def api_album_detail(source: str, album_id: str) -> dict:
    """获取专辑详情（基本信息 + 曲目列表）"""
    try:
        if source == "kuwo":
            from app.search.kuwo import get_album_detail as kuwo_album
            data = await kuwo_album(album_id)
        elif source == "netease":
            from app.search.netease import get_album_detail as netease_album
            data = await netease_album(album_id)
        else:
            return {"code": 1, "msg": f"不支持的音源: {source}"}
        return {"code": 0, "data": data}
    except Exception as e:
        logger.error(f"[Album] 获取专辑详情失败: {e}", exc_info=True)
        return {"code": 1, "msg": str(e)}


@router.post("/api/download/song")
async def api_download_song(body: dict) -> dict:
    """添加歌曲到下载队列"""
    source = body.get("source", "")
    music_id = body.get("music_id", "")
    title = body.get("title", "")
    artist = body.get("artist", "")
    album = body.get("album", "")
    cover_url = body.get("cover_url", "")
    format_type, fmt_err = _resolve_format_type(body)
    if fmt_err:
        return {"code": 1, "msg": fmt_err}

    if not source or not music_id:
        return {"code": 1, "msg": "缺少 source 或 music_id"}

    task_id = f"dl_{uuid.uuid4().hex[:12]}"
    task = await add_task(
        task_id=task_id,
        source=source,
        music_id=music_id,
        title=title or "未知歌曲",
        artist=artist or "未知歌手",
        album=album or "未知专辑",
        cover_url=cover_url or "",
        format_type=format_type,
    )

    stats = await get_download_stats()
    position = stats.get("waiting", 0) + stats.get("loading", 0)

    logger.info(f"[Download] 添加到队列: {task_id} {title} - {artist} [{source}]")
    return {
        "code": 0,
        "data": {
            "task_id": task_id,
            "position_in_queue": position,
        },
    }


@router.post("/api/download/album")
async def api_download_album(body: dict) -> dict:
    """下载整张专辑"""
    source = body.get("source", "")
    album_id = body.get("album_id", "")
    title = body.get("title", "")
    artist = body.get("artist", "")
    album_name = body.get("album", "")
    cover_url = body.get("cover_url", "")
    format_type, fmt_err = _resolve_format_type(body)
    if fmt_err:
        return {"code": 1, "msg": fmt_err}

    if not source or not album_id:
        return {"code": 1, "msg": "缺少 source 或 album_id"}

    tracks = []
    if source == "netease":
        from app.search.netease import get_album_tracks
        cookie = config.get("netease", {}).get("cookie", "")
        tracks = await get_album_tracks(album_id, cookie=cookie)
    elif source == "kuwo":
        # P2-5: 酷我整张专辑下载（复用 get_album_detail 的曲目列表）
        from app.search.kuwo import get_album_detail as kuwo_album_detail
        detail = await kuwo_album_detail(album_id)
        tracks = detail.get("tracks", []) if isinstance(detail, dict) else []
        if not album_name:
            album_name = detail.get("name", "") if isinstance(detail, dict) else ""
    else:
        return {"code": 1, "msg": f"暂不支持该音源的专辑下载: {source}"}

    if not tracks:
        return {"code": 1, "msg": "未获取到专辑歌曲"}

    count = 0
    for track in tracks:
        task_id = f"dl_{uuid.uuid4().hex[:12]}"
        await add_task(
            task_id=task_id,
            source=source,
            music_id=track.id.replace(f"{source}_", ""),
            title=track.title,
            artist=track.artist,
            album=track.album,
            cover_url=track.cover or cover_url or "",
            format_type=format_type,
        )
        count += 1

    logger.info(f"[Download] 专辑下载: {album_name} 共 {count} 首已加入队列")
    return {
        "code": 0,
        "data": {"count": count, "album": album_name},
    }


@router.get("/api/download/tasks")
async def api_download_tasks(status: str = "", limit: int = 50, offset: int = 0) -> dict:
    """获取下载任务列表"""
    tasks = await get_tasks(status=status, limit=limit, offset=offset)
    stats = await get_download_stats()
    return {
        "code": 0,
        "data": {
            "tasks": [t.to_dict() for t in tasks],
            "stats": stats,
        },
    }


@router.get("/api/download/stats")
async def api_download_stats() -> dict:
    """获取下载统计"""
    return {"code": 0, "data": await get_download_stats()}


@router.post("/api/download/tasks/{task_id}/retry")
async def api_download_retry(task_id: str) -> dict:
    """重试失败的下载任务"""
    task = await get_task_by_id(task_id)
    if not task:
        return {"code": 1, "msg": "任务不存在"}
    if task.status != "error":
        return {"code": 1, "msg": "只能重试失败的任务"}
    await update_task_status(task_id, "waiting", error_msg="", file_path="")
    logger.info(f"[Download] 重试任务: {task_id}")
    return {"code": 0, "msg": "已重新加入队列"}


@router.post("/api/download/tasks/retry_failed")
async def api_download_retry_failed() -> dict:
    """P2-4: 批量重试所有失败任务"""
    count = await retry_all_failed()
    logger.info(f"[Download] 批量重试失败任务: {count} 个")
    return {"code": 0, "data": {"count": count}}


@router.post("/api/download/tasks/{task_id}/cancel")
async def api_download_cancel(task_id: str) -> dict:
    """P2-4: 取消等待中的下载任务（下载中的任务不可中断）"""
    ok = await cancel_task(task_id)
    if not ok:
        return {"code": 1, "msg": "任务不存在或已在下载中，无法取消"}
    return {"code": 0, "msg": "已取消"}


@router.delete("/api/download/tasks/{task_id}")
async def api_download_delete_task(task_id: str) -> dict:
    """删除下载任务"""
    await delete_task(task_id)
    return {"code": 0, "msg": "已删除"}


@router.post("/api/download/tasks/clear")
async def api_download_clear_tasks(status: str = "success") -> dict:
    """清空下载任务（L-6: 默认只清成功，失败记录需显式 status=error/all）"""
    # N-8: canceled 也是终态，支持单独清空或 all 一并清空
    if status not in ("success", "error", "canceled", "all"):
        return {"code": 1, "msg": "status 仅支持 success/error/canceled/all"}
    await clear_finished_tasks(status)
    return {"code": 0, "msg": "已清空"}


@router.get("/api/playlist-sync")
async def api_playlist_sync_list() -> dict:
    """获取所有监听歌单"""
    playlists = config.get("playlist_sync", [])
    # 补充同步状态
    result = []
    for pl in playlists:
        source = pl.get("source", "")
        pl_id = pl.get("id", "")
        synced = len(await get_synced_ids(source, pl_id))
        pl_copy = dict(pl)
        pl_copy["synced_count"] = synced
        result.append(pl_copy)
    return {"code": 0, "data": result}


@router.post("/api/playlist-sync")
async def api_playlist_sync_add(body: dict) -> dict:
    """添加歌单监听"""
    try:
        source = body.get("source", "netease")
        playlist_url_or_id = body.get("url", "").strip()

        if not playlist_url_or_id:
            return {"code": 1, "msg": "请输入歌单链接或ID"}

        # 从 URL 中提取 ID
        pl_id = playlist_url_or_id
        if "playlist?id=" in playlist_url_or_id:
            import re as _re
            m = _re.search(r"id=(\d+)", playlist_url_or_id)
            if m:
                pl_id = m.group(1)
        elif playlist_url_or_id.isdigit():
            pl_id = playlist_url_or_id

        # 验证歌单
        if source == "netease":
            cookie = config.get("netease", {}).get("cookie", "")
            tracks = await netease_get_playlist_tracks(pl_id, cookie=cookie)
            if not tracks:
                return {"code": 1, "msg": "验证失败，请检查歌单ID是否正确，或Cookie是否有效"}

            # 获取歌单名称（从第一个 track 的 album 信息推断，或直接用 ID）
            pl_name = body.get("name", f"网易云歌单-{pl_id}")
            # 尝试获取歌单名称
            from app.search.netease import _netease_request
            detail = await _netease_request("/playlist/detail", params={"id": pl_id}, cookie=cookie)
            if detail.get("code") == 200:
                pl_name = detail.get("playlist", {}).get("name", pl_name)

            playlist_info = {
                "source": source,
                "id": pl_id,
                "name": pl_name,
                "enabled": True,
                "track_count": len(tracks),
            }
        else:
            return {"code": 1, "msg": "暂不支持该音源的歌单"}

        # 保存到配置
        playlists = config.get("playlist_sync", [])
        # 检查重复
        for pl in playlists:
            if pl.get("source") == source and pl.get("id") == pl_id:
                return {"code": 1, "msg": "该歌单已在监听列表中"}

        playlists.append(playlist_info)
        config.set("playlist_sync", playlists)

        logger.info(f"[PlaylistSync] 添加歌单: {pl_name} ({source}/{pl_id})")
        return {"code": 0, "data": playlist_info}
    except Exception as e:
        logger.exception(f"[PlaylistSync] 添加歌单异常: {e}")
        return {"code": 1, "msg": f"添加歌单失败: {e}"}


@router.delete("/api/playlist-sync/{source}/{pl_id}")
async def api_playlist_sync_remove(source: str, pl_id: str) -> dict:
    """移除歌单监听（按 source + 歌单 ID 定位）"""
    playlists = config.get("playlist_sync", [])
    idx = _find_playlist_sync_index(source, pl_id)
    if idx < 0:
        return {"code": 1, "msg": "歌单不存在"}
    removed = playlists.pop(idx)
    config.set("playlist_sync", playlists)
    logger.info(f"[PlaylistSync] 移除歌单: {removed.get('name', '')}")
    return {"code": 0, "msg": "已移除"}


@router.post("/api/playlist-sync/{source}/{pl_id}/refresh")
async def api_playlist_sync_refresh(source: str, pl_id: str) -> dict:
    """立即刷新指定歌单（按 source + 歌单 ID 定位，触发同步）"""
    idx = _find_playlist_sync_index(source, pl_id)
    if idx < 0:
        return {"code": 1, "msg": "歌单不存在"}
    playlists = config.get("playlist_sync", [])
    pl = playlists[idx]
    pl_name = pl.get("name", "")

    if source == "netease":
        cookie = config.get("netease", {}).get("cookie", "")
        tracks = await netease_get_playlist_tracks(pl_id, cookie=cookie)
    else:
        return {"code": 1, "msg": "暂不支持该音源"}

    synced = await get_synced_ids(source, pl_id)
    new_tracks = [t for t in tracks if t.id not in synced]

    count = 0
    failed = 0
    flac_priority = config.get("download", {}).get("flac_priority", True)
    fmt = "flac" if flac_priority else "mp3"

    for track in new_tracks:
        task_id = f"{source}_sync_{pl_id}_{track.id}"
        try:
            await add_task(
                task_id=task_id,
                source=source,
                music_id=track.id.replace(f"{source}_", ""),
                title=track.title,
                artist=track.artist,
                album=track.album,
                cover_url=track.cover or "",
                format_type=fmt,
            )
            await record_sync(source, pl_id, track.id)
            count += 1
        except Exception as e:
            failed += 1
            logger.warning(f"[PlaylistSync] 单曲入队失败: {track.id} err={e}")

    # P2-7: 记录最近一次同步时间，供前端展示同步时间线
    pl["last_sync_at"] = time.time()
    pl["last_sync_new"] = count
    config.set("playlist_sync", playlists)

    logger.info(f"[PlaylistSync] 手动同步歌单 [{pl_name}]: 新增 {count} 首待下载")
    return {
        "code": 0,
        "data": {
            "total_tracks": len(tracks),
            "new_tracks": count,
            "synced_tracks": len(synced),
            "failed_tracks": failed,
            "last_sync_at": pl["last_sync_at"],
        },
    }
