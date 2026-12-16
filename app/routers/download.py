"""下载队列 / 歌单监听 / 双源在线搜索（P2-10 从 app/main.py 拆分，逻辑未改动）。"""

from fastapi import APIRouter
import asyncio
import re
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
    logger,
    netease_get_playlist_tracks,
    record_sync,
    retry_all_failed,
    update_task_status,
)
from app.search.base import ProviderUnavailable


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


# R4-01: 关键词级搜索缓存（5 分钟），避免同一关键词重复等待网关超时
_SEARCH_CACHE: dict[tuple, tuple[float, list, str]] = {}
_SEARCH_CACHE_TTL = 300.0
_SEARCH_BUDGET_SEC = 8.0


def _config_fingerprint(name: str) -> str:
    """R5-08/R5-10: 缓存键带上音源配置指纹

    配好 Cookie / 启停音源后必须立刻生效，不能继续命中旧的空结果。
    """
    try:
        if name == "netease":
            cfg = config.get("netease", {}) or {}
            cookie = str(cfg.get("cookie", "") or "")
            return f"{'1' if cfg.get('enabled', True) else '0'}:{len(cookie)}:{hash(cookie) & 0xffff}"
        return ""
    except Exception:
        return ""


def _search_cache_get(key: tuple):
    item = _SEARCH_CACHE.get(key)
    if not item:
        return None
    ts, results, err = item
    if time.time() - ts > _SEARCH_CACHE_TTL:
        _SEARCH_CACHE.pop(key, None)
        return None
    return results, err


def _search_cache_put(key: tuple, results: list) -> None:
    """R5-08: 只缓存成功结果。失败/超时缓存会让网关恢复后仍返回旧错误。"""
    if len(_SEARCH_CACHE) > 200:
        # 简单 LRU：删掉最旧的一批
        for k in sorted(_SEARCH_CACHE, key=lambda x: _SEARCH_CACHE[x][0])[:50]:
            _SEARCH_CACHE.pop(k, None)
    _SEARCH_CACHE[key] = (time.time(), results, "")


def clear_search_cache() -> None:
    """配置变更（Cookie/音源启停）后清空搜索缓存"""
    _SEARCH_CACHE.clear()


def _sanitize_reason_detail(detail: str, limit: int = 40) -> str:
    """R6-07(优化): 失败原因只保留可读短文本（去掉 URL/换行，避免把内部地址抛到前端）"""
    text = re.sub(r"https?://\S+", "网关地址", str(detail or ""))
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > limit:
        text = text[:limit] + "…"
    return text


def _search_error_reason(name: str, detail: str = "") -> str:
    """R4-01/R5-02(优化): 把音源失败翻译成可操作原因（区分"音源坏了"与"没这首歌"）"""
    detail = _sanitize_reason_detail(detail)
    if name == "netease":
        cookie = (config.get("netease", {}) or {}).get("cookie", "")
        try:
            from app.search.netease import get_gateway_status
            gateways = get_gateway_status()
        except Exception:
            gateways = []
        all_failed = bool(gateways) and not any(g.get("healthy") for g in gateways)
        parts = []
        if not cookie:
            parts.append("未配置网易云 Cookie（多数歌曲需要 Cookie）")
        if all_failed:
            parts.append("网易云网关全部不可用（可在设置页检查 Cookie 或改用酷我）")
        if not parts:
            parts.append("网易云网关响应超时或请求失败")
        if detail:
            parts.append(detail)
        return "；".join(parts)
    if name == "kuwo":
        return "酷我接口请求超时或不可用" + (f"（{detail}）" if detail else "")
    return f"{name} 搜索失败" + (f"（{detail}）" if detail else "")


def _provider_enabled(name: str) -> bool:
    """R6-08(优化): 音源启停开关真正生效（网易云有 enabled 配置，酷我/插件默认启用）"""
    try:
        if name == "netease":
            return bool((config.get("netease", {}) or {}).get("enabled", True))
    except Exception:
        return True
    return True


@router.get("/api/search/online")
async def api_search_online(keyword: str = "", search_type: str = "song", source: str = "all",
                            limit: int = 20, offset: int = 0) -> dict:
    """在线音乐搜索（酷我 + 网易云）
    search_type: song(歌曲), artist(歌手), album(专辑)

    R4-01: 走 Provider 注册中心 + 单源并发竞速 + 8s 总预算 + 5 分钟关键词缓存，
    返回 `errors` 说明每个失败音源的具体原因，不再让单源超时阻塞整体响应。
    R6-B3: 支持 offset/limit 分页（单页上限 50，可翻到单源前 100 条），返回 has_more。
    """
    # N-17: docstring 必须在函数首行，limit 归一化放在其之后，/docs 才有接口说明
    limit = min(max(limit, 1), 50)
    offset = max(offset, 0)
    if not keyword:
        return {"code": 1, "msg": "缺少 keyword", "data": [], "offset": offset, "has_more": False}

    # A1: 一律走 Provider 注册中心（新增音源只需注册/放插件目录）
    # R6-A5: 插件加载已收敛到注册中心入口，端点不再各自 load_all()
    from app.search import get_all_providers
    providers = get_all_providers()

    # 兼容前端历史参数：source=all/kuwo/netease，也可能是插件名
    # R6-08: 聚合搜索跳过已停用音源；显式指定停用音源时给出明确原因
    if source in ("", "all"):
        targets = [n for n in providers.keys() if _provider_enabled(n)]
        if not targets:
            return {
                "code": 1,
                "msg": "所有在线音源均已停用（请在设置页启用网易云，或使用酷我）",
                "data": [],
                "errors": [{"source": "", "reason": "所有在线音源均已停用", "level": "error"}],
                "offset": offset,
                "has_more": False,
            }
    else:
        targets = [source]
    unknown = [s for s in targets if s not in providers]
    if unknown and source not in ("", "all"):
        return {
            "code": 1,
            "msg": f"不支持的音源: {source}（可用: {', '.join(providers.keys())}）",
            "data": [],
        }
    if source not in ("", "all") and not _provider_enabled(source):
        return {
            "code": 1,
            "msg": f"音源 {source} 已在设置中停用",
            "data": [],
            "errors": [{"source": source, "reason": f"{source} 已停用（设置页可重新启用）", "level": "error"}],
        }
    cookie = (config.get("netease", {}) or {}).get("cookie", "")
    # R6-B3: 分页靠"多取一条再切片"，Provider 接口本身无需支持 offset
    fetch_limit = min(offset + limit + 1, 100)

    async def _run(name: str) -> tuple[str, list, str, bool]:
        # R5-08/R5-10: 缓存键带音源配置指纹；失败结果不进缓存
        key = (name, keyword, search_type, fetch_limit, _config_fingerprint(name))
        cached = _search_cache_get(key)
        if cached is not None:
            full = cached[0]
            return name, full[offset:offset + limit], cached[1], len(full) > offset + limit
        provider = providers.get(name)
        if provider is None:
            return name, [], f"未知音源: {name}", False
        try:
            results = await asyncio.wait_for(
                provider.search(
                    keyword, limit=fetch_limit, search_type=search_type,
                    skip_formats=True, cookie=cookie,
                ),
                timeout=_SEARCH_BUDGET_SEC,
            )
            data = [r.to_dict() for r in results]
            _search_cache_put(key, data)
            return name, data[offset:offset + limit], "", len(data) > offset + limit
        except asyncio.TimeoutError:
            err = f"{name} 搜索超时（>{int(_SEARCH_BUDGET_SEC)}s）"
            return name, [], err, False
        except ProviderUnavailable as e:
            # R5-02(优化): 音源不可用 → 给出"为什么失败"，而不是"未找到"
            logger.warning(f"[Search] {name} 不可用: {e.reason}")
            return name, [], _search_error_reason(name, e.reason), False
        except Exception as e:
            err = f"{name} 搜索失败: {_sanitize_reason_detail(e)}"
            logger.warning(f"[Search] {name} 搜索异常: {e}")
            return name, [], err, False

    # R4-01: 硬预算——即使某个 Provider 内部超时实现有误，整体也在 8s 内返回已完成的源
    tasks = {asyncio.create_task(_run(n)): n for n in targets}
    results_lists: list = []
    done, pending = await asyncio.wait(tasks.keys(), timeout=_SEARCH_BUDGET_SEC)
    for task in done:
        try:
            results_lists.append(task.result())
        except Exception as e:
            results_lists.append(e)
    for task in pending:
        task.cancel()
        name = tasks[task]
        results_lists.append((name, [], f"{name} 搜索超时（>{int(_SEARCH_BUDGET_SEC)}s）", False))

    all_results: list = []
    errors: list = []
    has_more = False
    for item in results_lists:
        if isinstance(item, Exception):
            errors.append({"source": "", "reason": str(item), "level": "error"})
            continue
        name, data, err, more = item
        all_results.extend(data)
        has_more = has_more or more
        if err:
            errors.append({"source": name, "reason": err or _search_error_reason(name), "level": "error"})
        elif not data and not more:
            errors.append({"source": name, "reason": f"{name} 未找到匹配结果", "level": "info"})

    return {
        "code": 0, "data": all_results, "errors": errors,
        "limit": limit, "offset": offset, "has_more": has_more,
    }


@router.get("/api/search/providers")
async def api_search_providers() -> dict:
    """A2/R6-A9: 音源能力表 + 展示元数据（label/color/kind），前端音质下拉/徽标据此渲染"""
    from app.search import BUILTIN_PROVIDER_NAMES, get_all_providers
    out = []
    for name, provider in get_all_providers().items():
        caps = getattr(provider, "capabilities", {}) or {}
        out.append({
            "name": name, **caps,
            "label": getattr(provider, "label", name),
            "color": getattr(provider, "color", "secondary"),
            "kind": "builtin" if name in BUILTIN_PROVIDER_NAMES else "plugin",
            "enabled": _provider_enabled(name),
        })
    return {"code": 0, "data": out}


def _plugin_source_enabled(source: str, configured: list) -> bool:
    """R6-A9: 插件文件是否启用（配置为空=全部启用，与 load_all 语义一致）"""
    return not configured or source in configured


@router.get("/api/search/plugins")
async def api_search_plugins() -> dict:
    """R6-A9: 音源运维面——插件发现/启停状态/健康（设置页音源启停 UI 使用）

    `search_sources` 为空表示自动启用插件目录下全部插件；保存时用内置音源名
    （kuwo/netease）表示"只保留内置音源"，与 load_all 的内置名豁免语义一致。
    """
    from app.search import BUILTIN_PROVIDER_NAMES, get_all_providers
    from app.search.plugin_manager import plugin_manager

    configured = config.get("search_sources", []) or []
    available = plugin_manager.discover()
    providers = []
    for name, provider in get_all_providers().items():
        source = plugin_manager.get_provider_source(name)
        is_builtin = name in BUILTIN_PROVIDER_NAMES
        try:
            health = await provider.health()
        except Exception as e:
            health = {"state": "unknown", "reason": _sanitize_reason_detail(e)}
        providers.append({
            "name": name,
            "label": getattr(provider, "label", name),
            "color": getattr(provider, "color", "secondary"),
            "kind": "builtin" if is_builtin else "plugin",
            "source": source,
            "enabled": _provider_enabled(name) if is_builtin else _plugin_source_enabled(source, configured),
            "health": health,
        })
    return {
        "code": 0,
        "data": {
            "providers": providers,
            "available_plugins": available,
            "enabled_plugins": [n for n in available if _plugin_source_enabled(n, configured)],
            "search_sources": configured,
        },
    }


@router.get("/api/artist/{source}/{artist_id}")
async def api_artist_detail(source: str, artist_id: str) -> dict:
    """获取歌手详情（基本信息 + 热门歌曲 + 专辑列表）"""
    try:
        # A1: 走 Provider 注册中心（插件音源同样可用）
        from app.search import get_all_providers
        provider = get_all_providers().get(source)
        if provider is None:
            return {"code": 1, "msg": f"不支持的音源: {source}"}
        data = await provider.get_artist_detail(artist_id)
        return {"code": 0, "data": data}
    except Exception as e:
        logger.error(f"[Artist] 获取歌手详情失败: {e}", exc_info=True)
        return {"code": 1, "msg": str(e)}


@router.get("/api/album/{source}/{album_id}")
async def api_album_detail(source: str, album_id: str) -> dict:
    """获取专辑详情（基本信息 + 曲目列表）"""
    try:
        # A1: 走 Provider 注册中心
        from app.search import get_all_providers
        provider = get_all_providers().get(source)
        if provider is None:
            return {"code": 1, "msg": f"不支持的音源: {source}"}
        data = await provider.get_album_detail(album_id)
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
    # R5-12(优化): 下载接口同样接受 "kuwo_228908" 与 "228908" 两种 ID 写法
    music_id = str(music_id).strip()
    for prefix in (f"{source}_", "kuwo_", "netease_", "MUSIC_"):
        if music_id.startswith(prefix):
            music_id = music_id[len(prefix):]
    if not music_id:
        return {"code": 1, "msg": "music_id 非法"}

    task_id = f"dl_{uuid.uuid4().hex[:12]}"
    await add_task(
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
        # R6-A3: 插件音源整张专辑走 Provider.get_album_detail（能力表 album 默认 True）
        from app.search import get_provider
        provider = get_provider(source)
        if provider is None:
            return {"code": 1, "msg": f"不支持的音源: {source}"}
        detail = await provider.get_album_detail(album_id)
        tracks = detail.get("tracks", []) if isinstance(detail, dict) else []
        if not album_name and isinstance(detail, dict):
            album_name = detail.get("name", "")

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


async def _provider_playlist_tracks(source: str, pl_id: str) -> tuple[list, str]:
    """R6-A3: 统一歌单曲目入口（内置网易云保持原实现，插件音源走 Provider 扩展接口）

    返回 (tracks, error_msg)；error_msg 非空表示该音源不可用。
    """
    if source == "netease":
        cookie = (config.get("netease", {}) or {}).get("cookie", "")
        return await netease_get_playlist_tracks(pl_id, cookie=cookie), ""
    from app.search import get_provider
    provider = get_provider(source)
    if provider is None:
        return [], f"未注册的音源: {source}"
    caps = getattr(provider, "capabilities", {}) or {}
    if not caps.get("playlist"):
        return [], f"音源 {source} 不支持歌单同步"
    return await provider.playlist_tracks(pl_id, cookie=""), ""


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
            # R6-A3: 插件音源歌单走 Provider.playlist_tracks（能力表门控）
            tracks, err = await _provider_playlist_tracks(source, pl_id)
            if err:
                return {"code": 1, "msg": err}
            if not tracks:
                return {"code": 1, "msg": "验证失败，请检查歌单ID是否正确"}
            playlist_info = {
                "source": source,
                "id": pl_id,
                "name": body.get("name", f"{source}歌单-{pl_id}"),
                "enabled": True,
                "track_count": len(tracks),
            }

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

    tracks, err = await _provider_playlist_tracks(source, pl_id)
    if err:
        return {"code": 1, "msg": err}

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
