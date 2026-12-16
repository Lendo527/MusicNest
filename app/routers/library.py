"""音乐库（扫描 / 列表 / 收藏 / 封面 / 转码 / 元数据）（P2-10 从 app/main.py 拆分，逻辑未改动）。"""

from fastapi import APIRouter, Request
from pathlib import Path
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
import asyncio
import contextlib
import hashlib
import httpx
import os
import re
import time
from typing import Optional

import app.core as core
from app.core import (
    KUWO_HEADERS,
    TRANSCODE_CACHE_DIR,
    _ALLOWED_AUDIO_EXTS,
    _alarm_tasks,
    _apply_metadata_sync,
    _batch_remove_files,
    _cleanup_cover_cache,
    _cleanup_dir_after_index_delete,
    _create_background_task,
    _default_cover_response,
    _delete_song_by_filepath,
    _ensure_transcode_cached,
    _fix_play_state_after_delete,
    _get_proxy_client,
    _is_allowed_proxy_host,
    _is_safe_path,
    _is_token_invalid_cached,
    _online_urls,
    _serve_cover_from_dir,
    _songs_with_index,
    _transcode_status,
    config,
    get_favorite_filepaths,
    get_history_counts,
    get_history_entries,
    logger,
    play_state,
    scanner,
    search_by_keyword,
    toggle_favorite,
)


router = APIRouter()


# ===== R6-09: 在线 FLAC 试听 = "前 30 秒转 128K MP3" =====
# 旧实现只透传前 3MB：2000kbps 的 FLAC 约 12 秒就"播完"，浏览器会当整首结束。
# 这里按 URL 缓存转码结果，返回长度自洽的 audio/mpeg；MP3 源行为不变。
PREVIEW_CACHE_DIR = Path(os.environ.get("DB_PATH", "/data/musicnest.db")).parent / "musicnest_preview"
_PREVIEW_SOURCE_MAX = 12 * 1024 * 1024  # FLAC 前 12MB 足够覆盖 30 秒（含高码率）
_PREVIEW_SECONDS = 30
_preview_locks: dict[str, asyncio.Lock] = {}


def _preview_cache_path(url: str) -> Path:
    key = hashlib.md5(url.encode("utf-8")).hexdigest()[:16]
    return PREVIEW_CACHE_DIR / f"{key}_30s.mp3"


def _looks_like_flac(url: str, content_type: str = "") -> bool:
    if "flac" in (content_type or "").lower():
        return True
    return url.split("?", 1)[0].lower().endswith(".flac")


def _cleanup_preview_cache(max_age_days: int = 7) -> None:
    """回收过期的试听转码缓存（失败忽略，不影响播放）"""
    try:
        cutoff = time.time() - max_age_days * 86400
        for f in PREVIEW_CACHE_DIR.glob("*_30s.mp3"):
            try:
                if f.stat().st_mtime < cutoff:
                    f.unlink()
            except OSError:
                pass
    except Exception:
        pass


async def _transcode_preview_mp3(url: str, resp) -> Optional[Path]:
    """把已打开的 FLAC 响应流截取前 12MB，转成 30 秒 128K MP3 并按 URL 缓存

    返回缓存文件路径；失败返回 None（调用方回退到截断代理）。
    """
    target = _preview_cache_path(url)
    if target.is_file():
        with contextlib.suppress(OSError):
            os.utime(target, None)
        await resp.aclose()
        return target

    lock = _preview_locks.setdefault(target.name, asyncio.Lock())
    async with lock:
        if target.is_file():
            await resp.aclose()
            return target
        PREVIEW_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        src = target.with_name(target.name + ".part.src")
        out = target.with_name(target.name + ".part")
        try:
            written = 0
            with open(src, "wb") as fh:
                async for chunk in resp.aiter_bytes():
                    fh.write(chunk)
                    written += len(chunk)
                    if written >= _PREVIEW_SOURCE_MAX:
                        break
        except Exception as e:
            logger.warning(f"[Preview] 读取 FLAC 源失败: {e}")
            with contextlib.suppress(FileNotFoundError):
                src.unlink()
            await resp.aclose()
            return None
        finally:
            await resp.aclose()

        if not src.is_file() or src.stat().st_size == 0:
            with contextlib.suppress(FileNotFoundError):
                src.unlink()
            return None

        try:
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-i", str(src), "-t", str(_PREVIEW_SECONDS), "-vn",
                "-codec:a", "libmp3lame", "-b:a", "128k", "-f", "mp3", str(out),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError:
            logger.warning("[Preview] 未安装 ffmpeg，无法转码 FLAC 试听")
            with contextlib.suppress(FileNotFoundError):
                src.unlink()
            return None
        stderr = b""
        try:
            _, stderr = await proc.communicate()
        finally:
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()
        with contextlib.suppress(FileNotFoundError):
            src.unlink()
        if proc.returncode != 0 or not out.is_file() or out.stat().st_size == 0:
            logger.warning(
                "[Preview] FLAC 30s 转码失败: code=%s stderr=%s",
                proc.returncode, (stderr or b"")[-500:].decode("utf-8", errors="replace"),
            )
            with contextlib.suppress(FileNotFoundError):
                out.unlink()
            return None
        os.replace(out, target)  # 原子替换：存在即完整
        logger.info(f"[Preview] FLAC 30s 试听已转码: {target.name} size={target.stat().st_size}")
        _cleanup_preview_cache()
        return target


@router.post("/api/search")
async def api_search(body: dict) -> dict:
    """搜索歌曲"""
    keyword = body.get("keyword", "")
    if not keyword:
        return {"code": 400, "msg": "缺少keyword", "data": None}

    local_results = await asyncio.to_thread(scanner.search, keyword)
    if local_results:
        return {
            "code": 0,
            "msg": "success",
            "data": {
                "source": "local",
                "results": local_results[:10],
            },
        }

    # F1: 启用聚合搜索时用多音源，否则单源
    if config.get("aggregate_search_enabled", True):
        from app.search.aggregate import aggregate_search_by_keyword
        return await aggregate_search_by_keyword(keyword)
    return await search_by_keyword(keyword)


@router.post("/api/music/scan")
async def api_music_scan() -> dict:
    """手动扫描 NAS 音乐库（P1-10: 后台任务，立即返回，前端轮询进度）

    R4-09: 改为 POST（GET 不再触发有副作用的扫描）；并发扫描排队时 running 保持 True。
    """
    if not scanner.begin_scan_progress():
        return {"code": 0, "data": {"started": False, "running": True,
                                    "msg": "已有扫描在进行中",
                                    "progress": scanner.get_scan_progress()}}

    async def _do_scan():
        try:
            songs = await scanner.scan(reserved=True)
            stats = scanner.get_stats()
            logger.info(f"音乐库扫描完成: {stats['total_songs']} 首歌曲 (本次索引 {len(songs)})")
        except Exception as e:
            logger.error(f"音乐库扫描失败: {e}", exc_info=True)

    _create_background_task(_do_scan(), "manual_scan")
    return {"code": 0, "data": {"started": True, "running": True,
                                "progress": scanner.get_scan_progress()}}


@router.get("/api/music/scan")
async def api_music_scan_get() -> dict:
    """R4-09: GET 只读返回当前扫描状态，不再触发扫描（避免预取/爬虫误触发）"""
    return {"code": 0, "data": {"started": False, "running": scanner.is_scan_running(),
                                "msg": "请使用 POST /api/music/scan 触发扫描",
                                "progress": scanner.get_scan_progress()}}


@router.post("/api/music/scan/cancel")
async def api_music_scan_cancel() -> dict:
    """R4-09: 取消正在进行的扫描（协作式，保留原索引）"""
    ok = scanner.cancel_scan()
    return {"code": 0, "data": {"cancelled": ok, "progress": scanner.get_scan_progress()}}


@router.get("/api/music/scan/progress")
async def api_music_scan_progress() -> dict:
    """P1-10: 扫描进度与差异摘要（已处理/总数/当前文件/新增/移除/失败）"""
    return {"code": 0, "data": scanner.get_scan_progress()}


@router.get("/api/music/stats")
async def api_music_stats() -> dict:
    """音乐库统计"""
    stats = scanner.get_stats()
    return {"code": 0, "data": stats}


@router.get("/api/stats/dashboard")
async def api_stats_dashboard() -> dict:
    """综合统计仪表板

    返回音乐库、下载队列、播放状态、系统运行状态等综合信息。
    """
    import shutil
    import time as _time

    # 音乐库统计
    library_stats = scanner.get_stats()

    # 下载队列统计
    download_stats = {"waiting": 0, "loading": 0, "done": 0, "error": 0}
    try:
        from app.download.tracker import get_tasks
        all_tasks = await get_tasks(limit=10000)
        for t in all_tasks:
            status = t.status if hasattr(t, "status") else "unknown"
            if status in download_stats:
                download_stats[status] += 1
    except Exception as e:
        logger.debug(f"[Stats] 下载统计失败: {e}")

    # 播放状态
    play_info = {
        "is_playing": play_state.is_playing,
        "current_song": play_state.current_song(),
        "device_id": play_state.device_id,
        "playlist_size": len(play_state.playlist),
        "mode": play_state.mode.value if hasattr(play_state.mode, "value") else str(play_state.mode),
    }

    # 定时器状态
    timer_info = {
        "active": core._sleep_timer_task is not None and not core._sleep_timer_task.done(),
        "remaining_seconds": core._sleep_timer_remaining,
        "mode": core._sleep_timer_mode,
    }

    # 系统状态
    system_info = {
        "uptime_seconds": int(_time.time() - core._app_start_time) if core._app_start_time else 0,
        "disk_free_gb": 0,
        "miot_configured": config.is_miot_configured(),
        "miot_token_valid": not _is_token_invalid_cached(),
    }
    try:
        # NAS 挂载上的 disk_usage 是同步系统调用，放入线程避免阻塞事件循环
        # N-9: 统计 config.music_path 所在盘（此前写死 /music，自定义路径下数值不准）
        # R6-B8: 多根目录时取第一个可用根所在盘
        _music_roots = config.music_roots() or [config.get("music_path", "/music") or "/music"]
        for _music_root in _music_roots:
            try:
                disk = await asyncio.to_thread(shutil.disk_usage, _music_root)
            except Exception:
                continue
            system_info["disk_free_gb"] = round(disk.free / (1024 ** 3), 2)
            system_info["disk_total_gb"] = round(disk.total / (1024 ** 3), 2)
            break
    except Exception:
        pass

    # 闹钟数量
    alarm_count = len(_alarm_tasks)

    return {
        "code": 0,
        "data": {
            "library": library_stats,
            "downloads": download_stats,
            "player": play_info,
            "timer": timer_info,
            "system": system_info,
            "alarms_active": alarm_count,
        }
    }


@router.get("/api/music/songs")
async def api_music_songs(limit: int = 500, offset: int = 0) -> dict:
    """获取歌曲列表（服务端分页）

    H-5: 上限从 1000 放宽到 20000，并在响应中回传 limit/offset/returned/truncated，
    前端可据此判断是否还有未加载的歌曲；L-5: offset 为负时归零而不是返回空列表。
    """
    limit = min(max(limit, 1), 20000)
    offset = max(offset, 0)
    songs = scanner.get_songs(limit=limit, offset=offset)
    stats = scanner.get_stats()
    total = stats["total_songs"]
    return {
        "code": 0,
        "data": {
            "songs": songs,
            "total": total,
            "limit": limit,
            "offset": offset,
            "returned": len(songs),
            "truncated": offset + len(songs) < total,
        },
    }


@router.get("/api/music/favorites/ids")
async def api_music_favorites_ids() -> dict:
    """P1-7: 仅返回收藏文件路径，供列表页标记爱心（比返回完整歌曲轻量）"""
    paths = await get_favorite_filepaths()
    return {"code": 0, "data": {"paths": paths}}


@router.get("/api/music/favorites")
async def api_music_favorites() -> dict:
    """获取收藏列表"""
    paths = await get_favorite_filepaths()
    songs = await asyncio.to_thread(_songs_with_index, paths)
    return {"code": 0, "data": {"songs": songs, "total": len(songs)}}


@router.post("/api/music/favorite")
async def api_music_favorite(body: dict) -> dict:
    """切换歌曲收藏状态 {filepath, favorite?}"""
    filepath = body.get("filepath", "")
    if not filepath or not isinstance(filepath, str):
        return {"code": 1, "msg": "缺少 filepath"}
    if not _is_safe_path(filepath):
        return {"code": 1, "msg": "非法路径"}
    new_state = await toggle_favorite(filepath)
    return {"code": 0, "data": {"favorite": new_state}}


async def _apply_favorites(songs: list[dict]) -> list[dict]:
    """R3-08: 统一给歌曲列表打收藏标记，保证 全部/收藏/历史/最近/待整理 五个视图一致"""
    try:
        fav_paths = set(await get_favorite_filepaths())
    except Exception:
        fav_paths = set()
    for s in songs:
        s["favorite"] = s.get("filepath", "") in fav_paths
    return songs


@router.get("/api/music/history")
async def api_music_history(limit: int = 100, device_id: str = "", dedupe: bool = True) -> dict:
    """R3-08/B2: 最近播放（默认按 filepath 去重、最新在前）

    B2: 每条附带 played_at/device_id/source，支持按设备筛选与时间线展示；
    dedupe=false 时返回完整播放流水（同一首可多次出现）。
    """
    limit = min(max(limit, 1), 500)
    device_id = (device_id or "").strip()
    fetch_n = limit * 10 if dedupe else limit
    entries = await get_history_entries(fetch_n, device_id=device_id)

    paths: list[str] = []
    meta: dict[str, dict] = {}
    seen = set()
    for e in entries:
        fp = e.get("filepath") or ""
        if not fp or (dedupe and fp in seen):
            continue
        seen.add(fp)
        paths.append(fp)
        meta[fp] = e
        if len(paths) >= limit:
            break

    songs = await asyncio.to_thread(_songs_with_index, paths)
    for s in songs:
        e = meta.get(s.get("filepath", ""), {})
        s["played_at"] = e.get("played_at")
        s["device_id"] = e.get("device_id") or ""
        s["source"] = e.get("source") or ""
    await _apply_favorites(songs)
    return {"code": 0, "data": {"songs": songs, "total": len(songs)}}


@router.get("/api/music/history/top")
async def api_music_history_top(days: int = 30, limit: int = 20, device_id: str = "") -> dict:
    """B2: 播放榜单（默认近 30 天 Top 20，可按设备过滤）"""
    days = min(max(days, 1), 365)
    limit = min(max(limit, 1), 100)
    counts = await get_history_counts(days=days, device_id=(device_id or "").strip())
    ordered = sorted(counts.items(), key=lambda kv: kv[1], reverse=True)[:limit]
    songs = await asyncio.to_thread(_songs_with_index, [fp for fp, _ in ordered])
    count_map = dict(ordered)
    data = []
    for s in songs:
        s["play_count"] = count_map.get(s.get("filepath", ""), 0)
        data.append(s)
    # 保持按次数排序（_songs_with_index 只保证存在性）
    data.sort(key=lambda s: s.get("play_count", 0), reverse=True)
    await _apply_favorites(data)
    return {"code": 0, "data": {"songs": data, "days": days, "total": len(data)}}


@router.get("/api/music/suspects")
async def api_music_suspects(limit: int = 200) -> dict:
    """P2-3: 列出疑似脏 tag（缺歌手/缺专辑/乱码），供用户逐条修正

    判定规则保守：仅标记明显异常的条目，避免把正常中文当乱码。
    """
    limit = min(max(limit, 1), 2000)
    snapshot = await asyncio.to_thread(scanner.iter_songs)
    suspects = []
    for idx, s in enumerate(snapshot):
        artist = str(s.get("artist") or "")
        album = str(s.get("album") or "")
        title = str(s.get("title") or "")
        reasons = []
        if not artist or artist in ("未知歌手", "Unknown Artist"):
            reasons.append("缺歌手")
        if not album or album in ("未知专辑", "Unknown Album"):
            reasons.append("缺专辑")
        if "\ufffd" in (artist + album + title):
            reasons.append("乱码")
        if reasons:
            item = dict(s)
            item["_idx"] = idx
            item["suspect_reason"] = "、".join(reasons)
            suspects.append(item)
            if len(suspects) >= limit:
                break
    await _apply_favorites(suspects)
    return {"code": 0, "data": {"songs": suspects, "total": len(suspects)}}


# ===== R6-B5: 专辑/歌手收藏 =====

@router.get("/api/music/favorites/entities")
async def api_music_favorite_entities(kind: str = "") -> dict:
    """获取专辑/歌手收藏（kind=album|artist，留空=全部）"""
    from app.download.tracker import get_favorite_entities
    if kind and kind not in ("album", "artist"):
        return {"code": 1, "msg": "kind 仅支持 album/artist"}
    items = await get_favorite_entities(kind)
    return {"code": 0, "data": {"items": items, "total": len(items)}}


@router.post("/api/music/favorite/entity")
async def api_music_favorite_entity(body: dict) -> dict:
    """切换专辑/歌手收藏 {kind, name}"""
    from app.download.tracker import toggle_favorite_entity
    kind = str(body.get("kind", "") or "")
    name = str(body.get("name", "") or "").strip()
    if kind not in ("album", "artist"):
        return {"code": 1, "msg": "kind 仅支持 album/artist"}
    if not name:
        return {"code": 1, "msg": "缺少 name"}
    try:
        state = await toggle_favorite_entity(kind, name)
    except ValueError as e:
        return {"code": 1, "msg": str(e)}
    return {"code": 0, "data": {"kind": kind, "name": name, "favorite": state}}


# ===== R6-B4: 重复歌曲检测（只给建议，不自动删除） =====

@router.get("/api/music/duplicates")
async def api_music_duplicates(limit: int = 200, duration_tolerance: int = 2) -> dict:
    """按 (title, artist, duration) 分组列出重复歌曲，并给出保留建议

    只读接口：不删除任何文件，也不写配置。建议保留"体积最大/无损优先"的一份，
    其余标记为建议删除，由用户在页面上逐条决定。
    """
    limit = min(max(limit, 1), 2000)
    tolerance = min(max(duration_tolerance, 0), 10)
    snapshot = await asyncio.to_thread(scanner.iter_songs)

    def _norm(text: str) -> str:
        return re.sub(r"[\s\-_·.,，。'’\"“”()（）\[\]【】]", "", str(text or "").lower())

    buckets: dict[tuple, list[dict]] = {}
    order: list[tuple] = []
    for idx, s in enumerate(snapshot):
        title = _norm(s.get("title"))
        artist = _norm(s.get("artist"))
        if not title:
            continue
        key = (title, artist)
        item = dict(s)
        item["_idx"] = idx
        if key not in buckets:
            buckets[key] = []
            order.append(key)
        buckets[key].append(item)

    def _quality(item: dict) -> tuple:
        fmt = str(item.get("format") or "").upper()
        lossless = fmt in ("FLAC", "APE", "WAV", "AIFF", "ALAC")
        return (lossless, int(item.get("size") or 0))

    groups = []
    duplicate_songs = 0
    for key in order:
        items = sorted(buckets[key], key=lambda x: int(x.get("duration") or 0))
        # 时长聚类：同 (title,artist) 下时长差在容差内的分到同一组
        clusters: list[list[dict]] = []
        for item in items:
            duration = int(item.get("duration") or 0)
            if clusters and abs(duration - int(clusters[-1][0].get("duration") or 0)) <= tolerance:
                clusters[-1].append(item)
            else:
                clusters.append([item])
        for cluster in clusters:
            if len(cluster) < 2:
                continue
            cluster.sort(key=_quality, reverse=True)
            keep = cluster[0]
            groups.append({
                "title": keep.get("title") or "",
                "artist": keep.get("artist") or "",
                "duration": int(keep.get("duration") or 0),
                "count": len(cluster),
                "items": [{
                    **{k: it.get(k) for k in (
                        "title", "artist", "album", "duration", "format",
                        "filepath", "size", "mtime", "_idx",
                    )},
                    "suggest_keep": it is keep,
                } for it in cluster],
            })
            duplicate_songs += len(cluster) - 1
            if len(groups) >= limit:
                break
        if len(groups) >= limit:
            break

    await _apply_favorites([it for g in groups for it in g["items"]])
    return {
        "code": 0,
        "data": {
            "groups": groups,
            "group_count": len(groups),
            "duplicate_songs": duplicate_songs,
            "auto_delete": False,
            "note": "仅建议保留项，不会自动删除任何文件",
        },
    }


# ===== R6-B5: 智能歌单（规则实时计算，不落盘歌曲列表） =====

def _smart_playlist_public(pl: dict) -> dict:
    return {
        "id": pl.get("id", ""),
        "name": pl.get("name", ""),
        "rules": pl.get("rules", {}),
        "created_at": pl.get("created_at", ""),
        "updated_at": pl.get("updated_at", ""),
    }


@router.get("/api/smart-playlists")
async def api_smart_playlists() -> dict:
    """列出智能歌单规则"""
    return {"code": 0, "data": [_smart_playlist_public(p) for p in config.get("smart_playlists", [])]}


@router.post("/api/smart-playlists")
async def api_smart_playlist_save(body: dict) -> dict:
    """创建/更新智能歌单 {id?, name, rules}"""
    import uuid as _uuid
    from datetime import datetime as _dt
    from app.music.smart_playlist import normalize_rules

    if not isinstance(body, dict):
        return {"code": 1, "msg": "请求体必须是 JSON 对象"}
    name = str(body.get("name", "") or "").strip()
    if not name:
        return {"code": 1, "msg": "歌单名称不能为空"}
    if len(name) > 40:
        return {"code": 1, "msg": "歌单名称最多 40 个字符"}
    rules, err = normalize_rules(body.get("rules"))
    if err:
        return {"code": 1, "msg": err}
    playlists = config.get("smart_playlists", []) or []
    now = _dt.now().isoformat()
    pl_id = str(body.get("id", "") or "").strip()
    if pl_id:
        for pl in playlists:
            if pl.get("id") == pl_id:
                pl["name"] = name
                pl["rules"] = rules
                pl["updated_at"] = now
                config.set("smart_playlists", playlists)
                return {"code": 0, "data": _smart_playlist_public(pl)}
        return {"code": 1, "msg": "智能歌单不存在"}
    for pl in playlists:
        if pl.get("name") == name:
            return {"code": 1, "msg": "同名智能歌单已存在"}
    pl = {
        "id": str(_uuid.uuid4())[:8], "name": name, "rules": rules,
        "created_at": now, "updated_at": now,
    }
    playlists.append(pl)
    config.set("smart_playlists", playlists)
    logger.info(f"[SmartPlaylist] 创建: {pl['id']} {name}")
    return {"code": 0, "data": _smart_playlist_public(pl)}


@router.post("/api/smart-playlists/{pl_id}/delete")
async def api_smart_playlist_delete(pl_id: str) -> dict:
    """删除智能歌单"""
    playlists = config.get("smart_playlists", []) or []
    remain = [p for p in playlists if p.get("id") != pl_id]
    if len(remain) == len(playlists):
        return {"code": 1, "msg": "智能歌单不存在"}
    config.set("smart_playlists", remain)
    return {"code": 0, "msg": "已删除"}


async def _smart_playlist_songs(rules: dict) -> list[dict]:
    """按规则实时取歌（含收藏/历史条件时读 DB）"""
    from app.music.smart_playlist import build_songs
    from app.download.tracker import get_favorite_entity_names, get_favorite_filepaths

    snapshot = await asyncio.to_thread(scanner.iter_songs)
    favorite_paths = await get_favorite_filepaths() if rules.get("favorite_only") else []
    favorite_albums = await get_favorite_entity_names("album") if rules.get("favorite_albums") else []
    favorite_artists = await get_favorite_entity_names("artist") if rules.get("favorite_artists") else []
    history_paths = []
    if rules.get("played_within_days"):
        entries = await get_history_entries(2000)
        cutoff = time.time() - int(rules["played_within_days"]) * 86400
        history_paths = [e.get("filepath") for e in entries if float(e.get("played_at") or 0) >= cutoff]
    return build_songs(
        rules, snapshot,
        favorite_paths=favorite_paths,
        favorite_albums=favorite_albums,
        favorite_artists=favorite_artists,
        history_paths=history_paths,
    )


@router.get("/api/smart-playlists/{pl_id}/songs")
async def api_smart_playlist_songs(pl_id: str) -> dict:
    """按规则实时计算智能歌单曲目"""
    playlists = config.get("smart_playlists", []) or []
    pl = next((p for p in playlists if p.get("id") == pl_id), None)
    if not pl:
        return {"code": 1, "msg": "智能歌单不存在"}
    songs = await _smart_playlist_songs(pl.get("rules", {}))
    # 补 _idx 便于前端复用歌曲行操作（找不到索引时保持 None）
    index_by_path = {s.get("filepath"): i for i, s in enumerate(await asyncio.to_thread(scanner.iter_songs))}
    for s in songs:
        s["_idx"] = index_by_path.get(s.get("filepath"), 0)
    await _apply_favorites(songs)
    return {
        "code": 0,
        "data": {"playlist": _smart_playlist_public(pl), "songs": songs, "total": len(songs)},
    }


@router.get("/api/music/recent")
async def api_music_recent(limit: int = 100) -> dict:
    """获取最近添加（按文件 mtime 倒序）"""
    limit = min(max(limit, 1), 1000)
    snapshot = await asyncio.to_thread(scanner.iter_songs)
    indexed = list(enumerate(snapshot))
    indexed.sort(key=lambda x: x[1].get("mtime", 0) or 0, reverse=True)
    songs = []
    for idx, s in indexed[:limit]:
        s = dict(s)
        s["_idx"] = idx
        songs.append(s)
    await _apply_favorites(songs)
    return {"code": 0, "data": {"songs": songs, "total": len(songs)}}


@router.get("/api/music/transcode/status/{song_index}")
async def api_music_transcode_status(song_index: int) -> JSONResponse:
    """查询指定歌曲的转码状态（供前端展示转码进度）"""
    songs = scanner.get_songs(limit=1, offset=song_index)
    if not songs:
        return JSONResponse({"code": 1, "msg": "歌曲不存在"}, status_code=404)
    filepath = songs[0].get("filepath", "")

    # 不需要转码的文件直接返回 not_required
    if filepath.lower().endswith('.mp3'):
        return JSONResponse({"code": 0, "data": {"status": "not_required"}})

    file_hash = hashlib.md5(filepath.encode()).hexdigest()[:16]
    tmp_path = TRANSCODE_CACHE_DIR / f"{file_hash}_v2.mp3"

    # 缓存文件存在 = 已完成（即使状态字典被清理过）
    if os.path.isfile(tmp_path):
        return JSONResponse({"code": 0, "data": {
            "status": "done",
            "size": os.path.getsize(tmp_path),
        }})

    # 查状态字典
    st = _transcode_status.get(file_hash)
    if st:
        return JSONResponse({"code": 0, "data": {
            "status": st["status"],
            "elapsed": (time.time() - st.get("started_at", 0)) if st["status"] == "transcoding" else 0,
        }})

    # 未开始
    return JSONResponse({"code": 0, "data": {"status": "not_started"}})


@router.get("/api/music/play/key/{song_key}")
async def api_music_play_by_key(song_key: str, request: Request) -> Response:
    """N-4: 按稳定 key（filepath 的 md5 前缀）播放，避免曲库下标漂移导致切歌错位

    必须先于 /api/music/play/{song_index} 注册，否则 "key" 会被当成 int 解析失败。
    """
    # N-9: O(1) 反查（扫描/增删时维护的 key→filepath 索引），不再每次请求遍历+md5 全库
    filepath = scanner.get_filepath_by_key(song_key)
    if not filepath:
        return JSONResponse({"code": 1, "msg": "歌曲不存在"}, status_code=404)
    return await _serve_song_file(filepath, request)


@router.get("/api/music/play/{song_index}")
async def api_music_play(song_index: int, request: Request) -> Response:
    """播放指定索引的歌曲（返回音频流）"""
    songs = scanner.get_songs(limit=1, offset=song_index)
    if not songs:
        return JSONResponse({"code": 1, "msg": "歌曲不存在"}, status_code=404)
    return await _serve_song_file(songs[0].get("filepath", ""), request)


async def _serve_song_file(filepath: str, request: Request) -> Response:
    """按文件路径返回音频（可选转码），供索引/key 两种播放路由复用"""
    if not filepath or not os.path.isfile(filepath):
        return JSONResponse({"code": 1, "msg": "文件不存在"}, status_code=404)

    # MIME 类型自动检测
    _MIME_MAP = {'.mp3': 'audio/mpeg', '.flac': 'audio/flac', '.wav': 'audio/wav',
                 '.ogg': 'audio/ogg', '.m4a': 'audio/mp4', '.aac': 'audio/aac',
                 '.wma': 'audio/x-ms-wma'}
    ext = os.path.splitext(filepath)[1].lower()
    mime = _MIME_MAP.get(ext, 'audio/mpeg')

    # 根据请求参数决定是否转码 MP3（针对仅支持 MP3 的 音箱）
    transcode = request.query_params.get("transcode", "0") == "1"
    if transcode and not filepath.lower().endswith('.mp3'):
        # 预转码到缓存文件 + FileResponse 返回
        # 原因：L05C 音箱不支持无 Content-Length 的流式响应（5-7秒断开重连），
        # 边转边播会导致音箱反复重连，每次重连又启动新转码，恶性循环。
        # 必须用 FileResponse（带 Content-Length + Range 支持）。
        # 首次转码需5-8秒，但播放不会中断；后续缓存命中秒开。
        await _ensure_transcode_cached(filepath)
        file_hash = hashlib.md5(filepath.encode()).hexdigest()[:16]
        tmp_path = TRANSCODE_CACHE_DIR / f"{file_hash}_v2.mp3"

        if not os.path.isfile(tmp_path):
            # 转码失败（_ensure_transcode_cached 已记录日志）
            return JSONResponse({"code": 1, "msg": "转码失败"}, status_code=500)

        return FileResponse(str(tmp_path), media_type="audio/mpeg",
                            filename=os.path.basename(tmp_path))

    return FileResponse(filepath, media_type=mime, filename=os.path.basename(filepath))


@router.get("/api/music/proxy/{url_hash}")
async def api_music_proxy(url_hash: str) -> Response:
    """代理在线音频流（带上正确 header 拉取 KUWO），流式传输避免 OOM

    O9: _online_urls 现在存储 (url, timestamp) tuple，TTL 6 小时。
    """
    cached = _online_urls.get(url_hash)
    if not cached:
        return JSONResponse({"code": 1, "msg": "URL not found"}, status_code=404)
    # O9: TTL 校验 — 超过 6 小时的 URL 视为过期
    kuwo_url, created_ts = cached
    if time.time() - created_ts > 6 * 3600:
        _online_urls.pop(url_hash, None)
        return JSONResponse({"code": 1, "msg": "URL expired"}, status_code=410)
    # 更新访问时间，避免 LRU 驱逐正在播放的 URL
    _online_urls.move_to_end(url_hash)

    # SSRF 纵深防御：代理目标 URL 域名必须在已知音源 CDN 白名单内
    # （重定向由 _validate_proxy_request_hook 逐跳校验）
    if not _is_allowed_proxy_host(kuwo_url):
        logger.warning(f"[API] /api/music/proxy 拒绝非白名单域名: {kuwo_url[:100]}")
        return JSONResponse({"code": 1, "msg": "代理目标域名不在白名单"}, status_code=403)

    # 使用共享客户端复用连接池（不在请求结束时关闭）
    client = await _get_proxy_client()
    try:
        req = client.build_request("GET", kuwo_url, headers=KUWO_HEADERS)
        resp = await client.send(req, follow_redirects=True)
        if resp.status_code != 200:
            await resp.aclose()
            return JSONResponse({"code": 1, "msg": f"KUWO返回{resp.status_code}"}, status_code=502)

        media_type = resp.headers.get("content-type", "audio/mpeg")

        async def _stream_and_close():
            try:
                async for chunk in resp.aiter_bytes():
                    yield chunk
            finally:
                await resp.aclose()

        return StreamingResponse(_stream_and_close(), media_type=media_type)
    except Exception as e:
        logger.error(f"[API] /api/music/proxy 代理音频流失败: {e}", exc_info=True)
        if "resp" in locals() and resp is not None:
            try:
                await resp.aclose()
            except Exception:
                pass
        return JSONResponse({"code": 1, "msg": str(e)}, status_code=502)


@router.get("/api/music/preview")
async def api_music_preview(request: Request, url: str = "") -> Response:
    """P1-1: 在线歌曲试听（浏览器直接播放，不占用音箱）

    与 /api/music/proxy 相同的域名白名单 + 逐跳校验，支持 Range 以便拖动进度。
    """
    if not url or not _is_allowed_proxy_host(url):
        return JSONResponse({"code": 1, "msg": "试听 URL 不在白名单"}, status_code=403)
    headers = dict(KUWO_HEADERS)
    range_header = request.headers.get("range")
    # R6-09: FLAC 走"前 30 秒转 MP3"，从头拉取，不能带 Range（否则只拿到中段无法转码）
    url_is_flac = _looks_like_flac(url)
    range_from_zero = bool(range_header) and range_header.strip().startswith("bytes=0-")
    if range_header and not url_is_flac:
        headers["Range"] = range_header
    client = await _get_proxy_client()
    resp = None
    try:
        req = client.build_request("GET", url, headers=headers)
        resp = await client.send(req, stream=True)
        if resp.status_code not in (200, 206):
            await resp.aclose()
            return JSONResponse({"code": 1, "msg": f"音源返回{resp.status_code}"}, status_code=502)

        media_type = resp.headers.get("content-type", "audio/mpeg")
        # R6-09: FLAC（含 FLAC-only 曲目）先转 30 秒 128K MP3；失败再回退截断代理
        if _looks_like_flac(url, media_type) and (not range_header or range_from_zero):
            cached = await _transcode_preview_mp3(url, resp)
            if cached:
                return FileResponse(
                    str(cached), media_type="audio/mpeg",
                    headers={"Cache-Control": "private, max-age=3600"},
                )
            logger.info("[Preview] FLAC 转码不可用，回退截断代理: %s", url.split("?", 1)[0])
            req = client.build_request("GET", url, headers=dict(KUWO_HEADERS))
            resp = await client.send(req, stream=True)
            if resp.status_code not in (200, 206):
                await resp.aclose()
                return JSONResponse({"code": 1, "msg": f"音源返回{resp.status_code}"}, status_code=502)
            media_type = resp.headers.get("content-type", "audio/flac")
        # R5-15: 只透传与"实际发送字节"自洽的头。
        # 旧实现把源站 content-range（整首 55MB）原样透传、content-length 却改成 3MB，
        # 浏览器会按 55MB 等待/seek，FLAC 试听必然中断。
        max_bytes = 3 * 1024 * 1024
        passthrough = {}
        if "accept-ranges" in resp.headers:
            passthrough["accept-ranges"] = resp.headers["accept-ranges"]
        content_range = resp.headers.get("content-range", "")
        try:
            total_len = int(resp.headers.get("content-length") or 0)
        except ValueError:
            total_len = 0
        if resp.status_code == 206 and content_range.startswith("bytes "):
            # bytes start-end/total
            try:
                rng, _, total_s = content_range[6:].partition("/")
                start_s, _, end_s = rng.partition("-")
                start = int(start_s)
                end = int(end_s)
                total = int(total_s) if total_s not in ("", "*") else (end + 1)
            except (TypeError, ValueError):
                start, end, total = 0, max(0, total_len - 1), total_len
            send_len = max(0, min(end - start + 1, max_bytes))
            if send_len <= 0:
                await resp.aclose()
                return JSONResponse({"code": 1, "msg": "音源返回空内容"}, status_code=502)
            passthrough["content-length"] = str(send_len)
            passthrough["content-range"] = f"bytes {start}-{start + send_len - 1}/{total}"
        else:
            # 200 全量响应：截断后不再带 content-range，content-length 与实际发送一致
            if total_len > 0:
                passthrough["content-length"] = str(min(total_len, max_bytes))

        async def _stream_and_close():
            sent = 0
            try:
                async for chunk in resp.aiter_bytes():
                    if sent + len(chunk) >= max_bytes:
                        yield chunk[:max_bytes - sent]
                        break
                    sent += len(chunk)
                    yield chunk
            finally:
                await resp.aclose()

        return StreamingResponse(
            _stream_and_close(), status_code=resp.status_code,
            media_type=media_type, headers=passthrough,
        )
    except Exception as e:
        if resp is not None:
            try:
                await resp.aclose()
            except Exception:
                pass
        logger.error(f"[API] /api/music/preview 试听失败: {e}", exc_info=True)
        return JSONResponse({"code": 1, "msg": str(e)}, status_code=502)


@router.get("/api/music/preview/resolve")
async def api_music_preview_resolve(source: str = "", music_id: str = "", quality: str = "128k") -> dict:
    """P1-1/R4-08: 解析在线歌曲的试听地址

    默认按 128K MP3 解析（30 秒试听约 0.5MB），不再默认拉 FLAC（单曲可达 55MB）。
    传 quality=flac/320k/192k/128k 可覆盖；FLAC-only 曲目自动回退到可用格式。
    """
    if not source or not music_id:
        return {"code": 1, "msg": "缺少 source 或 music_id"}
    # R5-12(优化): 统一 ID 契约——接受 "228908" 与 "kuwo_228908" 两种写法
    pure_id = str(music_id).strip()
    for prefix in (f"{source}_", "kuwo_", "netease_", "MUSIC_"):
        if pure_id.startswith(prefix):
            pure_id = pure_id[len(prefix):]
    if not pure_id or not re.fullmatch(r"[A-Za-z0-9_-]+", pure_id):
        return {"code": 1, "msg": "music_id 非法（仅支持字母数字/下划线/短横线，可带音源前缀）"}
    quality = (quality or "128k").lower()
    try:
        if source == "kuwo":
            from app.search.kuwo import _get_music_formats
            formats = await _get_music_formats(pure_id)
            if not formats:
                return {"code": 1, "msg": "未获取到试听地址"}
            # R4-08: 优先匹配请求音质，其次 mp3（省流量），最后才用 flac
            want_br = {"128k": 128, "192k": 192, "320k": 320, "flac": 2000}.get(quality, 128)
            pick = None
            for fmt in formats:
                if quality == "flac" and fmt.type == "flac" and fmt.url:
                    pick = fmt
                    break
                if fmt.type == "mp3" and abs((fmt.bitrate or 0) - want_br) <= 32 and fmt.url:
                    pick = fmt
                    break
            if pick is None:
                mp3s = [f for f in formats if f.type == "mp3" and f.url]
                if mp3s:
                    pick = sorted(mp3s, key=lambda f: abs((f.bitrate or 0) - want_br))[0]
            if pick is None:
                pick = next((f for f in formats if f.url), None)
            if pick is None:
                return {"code": 1, "msg": "未获取到试听地址"}
            return {"code": 0, "data": {"url": pick.url, "format": pick.type, "bitrate": pick.bitrate}}
        elif source == "netease":
            from app.search.netease import get_download_url
            cookie = (config.get("netease", {}) or {}).get("cookie", "")
            br = 320000 if quality in ("320k", "flac") else (192000 if quality == "192k" else 128000)
            url = await get_download_url(pure_id, br=br, cookie=cookie)
            if url:
                return {"code": 0, "data": {"url": url, "format": "mp3", "bitrate": br // 1000}}
            return {"code": 1, "msg": "未获取到试听地址（可能需要配置 Cookie）"}
        # R6-A3: 插件音源走 Provider.get_download_url（内置 kuwo/netease 保留各自的多格式挑选）
        from app.search import get_provider
        provider = get_provider(source)
        if provider is None:
            return {"code": 1, "msg": f"不支持的音源: {source}"}
        url = await provider.get_download_url(pure_id, quality=quality)
        if url:
            return {"code": 0, "data": {"url": url, "format": "mp3" if quality != "flac" else "flac"}}
        return {"code": 1, "msg": "未获取到试听地址（该音源可能不支持试听）"}
    except Exception as e:
        logger.warning(f"[Preview] 解析试听地址失败: {e}")
        return {"code": 1, "msg": f"解析失败: {e}"}


@router.get("/api/music/cover/{song_index}")
async def api_music_cover(song_index: int) -> Response:
    """获取歌曲封面图片（无封面时返回默认黑胶唱片图）"""
    songs = scanner.get_songs(limit=1, offset=song_index)
    if not songs:
        return Response(status_code=404)
    filepath = songs[0].get("filepath", "")
    if not filepath or not os.path.isfile(filepath):
        return Response(status_code=404)

    cache_dir = core._COVER_CACHE_DIR
    cache_dir.mkdir(parents=True, exist_ok=True)
    # 缓存大小控制：超过上限时清理最老的封面（避免大曲库场景下无限增长）
    # 节流 + 放入线程：glob+stat 遍历数千缓存文件是同步 IO，
    # 封面是高频接口，每次请求都同步执行会阻塞事件循环
    now = time.time()
    if now - core._last_cover_cleanup_at > 60.0:
        core._last_cover_cleanup_at = now
        await asyncio.to_thread(_cleanup_cover_cache, cache_dir)
    # Q-4: 用"源文件 mtime+size"作为缓存有效性签名（存 sidecar .meta）：
    # 同一路径重下 / 元数据编辑嵌入封面后签名变化 → 旧缓存与 .nocover 立即失效。
    try:
        src_stat = os.stat(filepath)
        # R5-07: 签名带缓存版本前缀，旧版本写入的 .meta 一律视为失效
        src_sig = f"{core._COVER_CACHE_VERSION}:{int(src_stat.st_mtime)}:{src_stat.st_size}"
    except OSError:
        return Response(status_code=404)
    cache_key = core._cover_cache_key(filepath)
    cache_path = cache_dir / f"{cache_key}.jpg"
    nocover_path = cache_dir / f"{cache_key}.nocover"
    meta_path = cache_dir / f"{cache_key}.meta"

    def _cached_is_fresh() -> bool:
        try:
            return meta_path.read_text(encoding="utf-8").strip() == src_sig
        except OSError:
            return False

    if cache_path.exists():
        if _cached_is_fresh():
            return FileResponse(
                str(cache_path), media_type="image/jpeg",
                # Q-4: 不再让浏览器缓存一天，否则补齐/替换封面后仍显示旧图
                headers={"Cache-Control": "no-cache"},
            )
        # 源文件已变化：删除旧缓存与旧标记，重新提取
        for suffix in (".jpg", ".nocover", ".meta"):
            with contextlib.suppress(OSError):
                (cache_dir / f"{cache_key}{suffix}").unlink(missing_ok=True)

    if nocover_path.exists():
        # R3-05: 已知无封面 → 直接返回默认图，不再为每个请求跑一次 ffmpeg
        if _cached_is_fresh():
            return _default_cover_response()
        with contextlib.suppress(OSError):
            nocover_path.unlink(missing_ok=True)
            meta_path.unlink(missing_ok=True)
    # 提取到唯一临时文件后原子替换：多个请求并发提取同一封面时，
    # 直接 -y 写最终路径会出现一个请求读到另一 ffmpeg 写了一半的图片。
    # R5-01: 临时文件必须保留 .jpg 扩展名并显式指定 muxer——ffmpeg 靠输出
    # 扩展名推断容器，`.part` 后缀无法推断导致所有封面提取必然失败。
    tmp_cover = cache_dir / f"{cache_key}.{os.getpid()}.{int(time.time() * 1000)}.jpg.part"
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-i", filepath, "-an", "-vcodec", "mjpeg",
             "-vframes", "1", "-f", "image2", "-y", str(tmp_cover),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            await asyncio.wait_for(proc.wait(), timeout=10)
        except asyncio.TimeoutError:
            # 超时必须 kill 子进程，否则 ffmpeg 成为孤儿进程占用资源
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()
            logger.warning(f"[Cover] ffmpeg 提取封面超时: {filepath}")
            with contextlib.suppress(OSError):
                tmp_cover.unlink(missing_ok=True)
            return _default_cover_response()
        if proc.returncode != 0 or not tmp_cover.exists():
            # 无封面 → 打标记并返回默认黑胶唱片图（后续请求不再重跑 ffmpeg）
            with contextlib.suppress(OSError):
                tmp_cover.unlink(missing_ok=True)
            with contextlib.suppress(OSError):
                nocover_path.touch()
                meta_path.write_text(src_sig, encoding="utf-8")
            return _default_cover_response()
        os.replace(tmp_cover, cache_path)
        with contextlib.suppress(OSError):
            meta_path.write_text(src_sig, encoding="utf-8")
    except Exception:
        with contextlib.suppress(OSError):
            tmp_cover.unlink(missing_ok=True)
        return _default_cover_response()

    return FileResponse(
        str(cache_path), media_type="image/jpeg",
        headers={"Cache-Control": "no-cache"},
    )


@router.get("/api/music/artist_cover")
async def api_music_artist_cover(artist: str = "") -> Response:
    """获取歌手封面图片（优先 artist.jpg/png，其次 cover.jpg/png）"""
    if not artist:
        return _default_cover_response()
    # R6-B8: 多根目录时逐个根查找，路径校验仍按根白名单
    for music_path in config.music_roots():
        artist_dir = Path(music_path) / artist
        # 安全校验：防止 artist 参数包含 ../ 造成路径遍历
        if not _is_safe_path(str(artist_dir)):
            continue
        if not artist_dir.exists() or not artist_dir.is_dir():
            continue
        # 优先查找 artist.jpg（与扫描器逻辑一致），其次 cover.jpg
        for prefix in ("artist", "cover"):
            for ext in (".jpg", ".jpeg", ".png", ".webp"):
                cover_path = artist_dir / f"{prefix}{ext}"
                if cover_path.exists():
                    media_type_map = {".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                                      ".png": "image/png", ".webp": "image/webp"}
                    return FileResponse(str(cover_path), media_type=media_type_map.get(ext, "image/jpeg"))
    return _default_cover_response()


@router.get("/api/music/album_cover")
async def api_music_album_cover(artist: str = "", album: str = "") -> Response:
    """获取专辑封面图片（专辑目录下的 cover.jpg/png）"""
    if not artist or not album:
        return _default_cover_response()
    # R6-B8: 多根目录时逐个根查找
    for music_path in config.music_roots():
        album_dir = Path(music_path) / artist / album
        # 安全校验：防止 artist/album 参数包含 ../ 造成路径遍历
        if not _is_safe_path(str(album_dir)):
            continue
        if not album_dir.exists() or not album_dir.is_dir():
            continue
        return _serve_cover_from_dir(album_dir)
    return _default_cover_response()


@router.get("/api/music/artists")
async def api_music_artists() -> dict:
    """获取歌手列表（名、歌曲数、封面路径）"""
    artists: dict[str, dict] = {}
    for s in scanner.iter_songs():
        name = s.get("artist", "未知歌手") or "未知歌手"
        if name not in artists:
            artists[name] = {"name": name, "song_count": 0, "cover": None}
        artists[name]["song_count"] += 1
        if not artists[name]["cover"]:
            # 尝试从本地取歌手图
            ap = s.get("artist_path", "")
            if ap:
                for ext in [".jpg", ".jpeg", ".png", ".webp"]:
                    p = os.path.join(ap, f"artist{ext}")
                    if os.path.isfile(p):
                        artists[name]["cover"] = p
                        break
    return {"code": 0, "data": sorted(artists.values(), key=lambda x: x["name"].lower())}


@router.get("/api/music/albums")
async def api_music_albums() -> dict:
    """获取专辑列表（名、歌手、歌曲数、封面路径）"""
    albums: dict[str, dict] = {}
    for s in scanner.iter_songs():
        album_name = s.get("album", "未知专辑") or "未知专辑"
        artist = s.get("artist", "") or ""
        key = (album_name, artist)
        if key not in albums:
            albums[key] = {"name": album_name, "artist": artist, "song_count": 0, "cover": None}
        albums[key]["song_count"] += 1
        if not albums[key]["cover"]:
            ap = s.get("album_path", "")
            if ap:
                for ext in [".jpg", ".jpeg", ".png", ".webp"]:
                    p = os.path.join(ap, f"cover{ext}")
                    if os.path.isfile(p):
                        albums[key]["cover"] = p
                        break
    return {"code": 0, "data": sorted(albums.values(), key=lambda x: (x["artist"].lower(), x["name"].lower()))}


@router.post("/api/music/metadata")
async def api_music_metadata(body: dict) -> dict:
    """P2-3: 手动修正歌曲元数据，可选从在线源补齐封面"""
    filepath = str(body.get("filepath", "") or "")
    if not filepath or not _is_safe_path(filepath):
        return {"code": 1, "msg": "非法文件路径"}
    src = Path(filepath)
    if not src.is_file() or src.suffix.lower() not in _ALLOWED_AUDIO_EXTS:
        return {"code": 1, "msg": "文件不存在或不是支持的音频格式"}

    title = str(body.get("title", "") or "").strip()
    artist = str(body.get("artist", "") or "").strip()
    album = str(body.get("album", "") or "").strip()
    if not (title or artist or album):
        return {"code": 1, "msg": "标题/歌手/专辑至少填写一项"}
    if any(len(x) > 200 for x in (title, artist, album)):
        return {"code": 1, "msg": "标签长度不能超过 200 字符"}

    metadata = {"title": title, "artist": artist, "album": album}

    # 封面补齐：从酷我搜索取封面并嵌入（可选）
    cover_tmp = ""
    if body.get("fetch_cover"):
        try:
            from app.search.kuwo import search as kuwo_search
            kw = f"{artist} {title}".strip()
            results = await kuwo_search(kw, limit=1, search_type="song", skip_formats=True)
            cover_url = results[0].cover if results else ""
            if cover_url and _is_allowed_proxy_host(cover_url):
                client = await _get_proxy_client()
                resp = await client.get(cover_url, timeout=httpx.Timeout(10.0))
                if resp.status_code == 200 and resp.content:
                    tmp_dir = Path("/data/tmp_covers")
                    tmp_dir.mkdir(parents=True, exist_ok=True)
                    cover_tmp = str(tmp_dir / f"{src.stem[:40]}.jpg")
                    with open(cover_tmp, "wb") as f:
                        f.write(resp.content)
        except Exception as e:
            logger.warning(f"[Metadata] 在线封面获取失败（继续只改标签）: {e}")
            cover_tmp = ""

    ok = await asyncio.to_thread(_apply_metadata_sync, str(src), metadata, cover_tmp)
    if cover_tmp:
        with contextlib.suppress(OSError):
            os.remove(cover_tmp)
    if not ok:
        return {"code": 1, "msg": "写入标签失败（文件可能损坏或被占用）"}

    # Q-4: 标签/内嵌封面已重写，立即失效该路径的封面缓存（含 .nocover）
    core._invalidate_cover_cache(str(src))

    # 重新扫描以刷新索引与展示
    await scanner.scan()
    song = scanner.get_song_by_filepath(str(src))
    return {"code": 0, "msg": "已保存", "data": {"song": song} if song else {}}


@router.delete("/api/music/song")
async def api_music_song_delete(request: Request) -> dict:
    """删除单首歌曲（按 filepath 定位，删文件+歌词），如果歌手目录无音频则删歌手目录"""
    # M-5: body 非 JSON 时给出明确错误而不是 500
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"code": 1, "msg": "请求体必须是 JSON"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"code": 1, "msg": "请求体必须是 JSON 对象"}, status_code=400)
    filepath = body.get("filepath", "")
    # 兼容旧接口：如果没传 filepath 但传了 index，按 index 查找 filepath
    if not filepath and "index" in body:
        idx_legacy = body["index"]
        # N-6: 非整数 index（null/"abc"/bool）直接拒绝，不能落进比较/下标运算导致 500
        if type(idx_legacy) is not int:
            return JSONResponse({"code": 1, "msg": "index 必须是整数"}, status_code=400)
        songs = scanner.get_songs(limit=5000)
        if 0 <= idx_legacy < len(songs):
            filepath = songs[idx_legacy].get("filepath", "")
    return await _delete_song_by_filepath(filepath)


@router.post("/api/music/song/{index}/delete")
async def api_music_song_delete_by_index(index: int) -> dict:
    """[旧接口] 按 index 删除，内部转调 filepath 删除逻辑"""
    songs = scanner.get_songs(limit=5000)
    if index < 0 or index >= len(songs):
        return {"code": 1, "msg": "歌曲索引越界"}
    filepath = songs[index].get("filepath", "")
    if not filepath:
        return {"code": 1, "msg": "歌曲不存在"}
    return await _delete_song_by_filepath(filepath)


@router.post("/api/music/artist/{artist_name}/delete")
async def api_music_artist_delete(artist_name: str) -> dict:
    """删除整个歌手文件夹下的已入索引歌曲（M-9: 不 rmtree 未索引文件）"""
    from urllib.parse import unquote
    name = unquote(artist_name)
    # 校验路径安全性（R6-B8: 逐个音乐根尝试，全部越界才拒绝）
    artist_candidates = [os.path.join(root, name) for root in config.music_roots()]
    if not artist_candidates or not any(_is_safe_path(p) for p in artist_candidates):
        return {"code": 1, "msg": "路径不在音乐库范围内，已拒绝删除"}
    songs = scanner.iter_songs()
    # 大歌手目录数百文件的逐个 os.remove 是同步 IO，放入线程避免阻塞事件循环秒级
    files_to_delete = [
        s.get("filepath", "") for s in songs
        if s.get("artist") == name and s.get("filepath")
    ]
    deleted = await asyncio.to_thread(_batch_remove_files, files_to_delete)
    # 清理空目录与附属文件（保留未入索引的新文件，避免误删）
    for s in songs:
        ap = s.get("artist_path", "")
        if ap and s.get("artist") == name and os.path.isdir(ap):
            if _is_safe_path(ap):
                await asyncio.to_thread(_cleanup_dir_after_index_delete, ap)
            else:
                logger.error(f"[API] unsafe artist path: {ap}")
            break
    if deleted > 0:
        await asyncio.to_thread(scanner.remove_artist, name)
        await _fix_play_state_after_delete()  # 检查当前播放是否被删
    return {"code": 0, "msg": f"已删除 {deleted} 首歌曲"}


@router.post("/api/music/album/{album_name}/{artist_name}/delete")
async def api_music_album_delete(album_name: str, artist_name: str) -> dict:
    """删除整个专辑文件夹下的已入索引歌曲（M-9: 不 rmtree 未索引文件）"""
    from urllib.parse import unquote
    aname = unquote(album_name)
    artname = unquote(artist_name)
    # 校验路径安全性（R6-B8: 逐个音乐根尝试，全部越界才拒绝）
    album_candidates = [os.path.join(root, artname, aname) for root in config.music_roots()]
    if not album_candidates or not any(_is_safe_path(p) for p in album_candidates):
        return {"code": 1, "msg": "路径不在音乐库范围内，已拒绝删除"}
    album_dir = ""
    songs = scanner.iter_songs()
    files_to_delete = []
    for s in songs:
        if s.get("album") == aname and s.get("artist") == artname:
            fp = s.get("filepath", "")
            ap = s.get("album_path", "")
            if ap and not album_dir:
                album_dir = ap
            if fp:
                files_to_delete.append(fp)
    # 逐个 os.remove 是同步 IO，放入线程避免阻塞事件循环
    deleted = await asyncio.to_thread(_batch_remove_files, files_to_delete)
    if album_dir and os.path.isdir(album_dir):
        if _is_safe_path(album_dir):
            await asyncio.to_thread(_cleanup_dir_after_index_delete, album_dir)
        else:
            logger.error(f"[API] unsafe album path: {album_dir}")
    # 检查歌手目录是否还有音频（仅清理附属文件与空目录，不整目录删除）
    artist_path = ""
    for s in songs:
        if s.get("artist") == artname:
            artist_path = s.get("artist_path", "")
            break
    if artist_path and os.path.isdir(artist_path):
        if _is_safe_path(artist_path):
            await asyncio.to_thread(_cleanup_dir_after_index_delete, artist_path)
        else:
            logger.error(f"[API] unsafe artist path: {artist_path}")
    if deleted > 0:
        await asyncio.to_thread(scanner.remove_album, aname, artname)
        await _fix_play_state_after_delete()  # 检查当前播放是否被删
    return {"code": 0, "msg": f"已删除 {deleted} 首歌曲"}
