"""配置 / 设备授权 / 日志 / 健康度 / Cookie 校验（P2-10 从 app/main.py 拆分，逻辑未改动）。"""

from fastapi import APIRouter
from fastapi import HTTPException, Response
from fastapi.responses import FileResponse, StreamingResponse
from pathlib import Path
import asyncio
import base64
import copy
import httpx
import io
import json
import os
import re
import time
import yaml
import zipfile

from starlette.background import BackgroundTask

import app.core as core
from app.config import (
    CONFIG_IGNORED_KEYS as _CONFIG_IGNORED_KEYS,
    CONFIG_WRITE_BLOCKED_KEYS as _CONFIG_WRITE_BLOCKED_KEYS,
    DEFAULT_CONFIG,
)
from app.core import (
    _COOKIE_SENTINEL,
    _DEBUG_LOG_PATH,
    __version__,
    _check_miot,
    _create_background_task,
    _detect_lan_server_host,
    _ensure_server_host,
    _generate_device_id,
    _get_device_list,
    _init_miot_client,
    _is_token_invalid_cached,
    _merge_config_updates,
    _miot_init_lock,
    _redact_config,
    _redact_log_text,
    _restart_monitor_if_running,
    _setup_debug_logging,
    _start_monitor,
    _validate_config_updates,
    _validate_music_path,
    _validate_music_paths,
    config,
    logger,
    miauth,
    netease_verify_cookie,
    scanner,
    voice_engine,
)


router = APIRouter()

# R4-11: 设备最近一次在线时间（进程内记录；设备列表本身不返回可靠在线时间）
_device_last_seen: dict[str, float] = {}


def _apply_music_roots_updates(updates: dict) -> None:
    """R6-B8: 统一处理 music_path 与 music_paths 的相互约束

    * 只传 music_paths：逐项白名单校验；非空时 music_path 同步为第一项；
    * 只传 music_path：等价于单根，music_paths 重置为 [music_path]；
    * 两者都传：music_paths 优先，music_path 以 music_paths[0] 为准。
    """
    if "music_paths" in updates:
        roots = _validate_music_paths(updates.get("music_paths"))
        updates["music_paths"] = roots
        if roots:
            updates["music_path"] = roots[0]
        elif "music_path" in updates:
            updates["music_path"] = _validate_music_path(updates["music_path"])
        return
    if "music_path" in updates:
        mp = _validate_music_path(updates["music_path"])
        updates["music_path"] = mp
        updates["music_paths"] = [mp]


def _filter_imported_music_roots(updates: dict, warnings: list[str]) -> None:
    """R6-B8: 恢复备份时逐项过滤本机不存在的根，保留 music_path 兼容语义"""
    if "music_paths" not in updates:
        return
    raw = updates.get("music_paths")
    roots: list[str] = []
    dropped = 0
    for item in raw if isinstance(raw, list) else []:
        try:
            roots.extend(_validate_music_paths([item]))
        except HTTPException:
            dropped += 1
    updates["music_paths"] = roots
    if roots:
        updates["music_path"] = roots[0]
        if dropped:
            warnings.append(f"备份中的 {dropped} 个音乐根目录在本机不可用，已跳过")
        return
    updates.pop("music_paths", None)
    if "music_path" in updates:
        try:
            updates["music_path"] = _validate_music_path(updates["music_path"])
        except HTTPException:
            updates.pop("music_path", None)
            warnings.append("备份中的 music_path 在本机不可用，已保留当前设置")
    if dropped:
        warnings.append("备份中的音乐根目录在本机均不可用，已保留当前设置")


@router.get("/api/status")
async def api_status() -> dict:
    """服务状态"""
    from app.mqtt import get_status as _mqtt_status
    mqtt_status = _mqtt_status()
    return {
        "status": "running",
        "miot_configured": config.is_miot_configured(),
        "monitor_running": core.monitor.is_running if core.monitor else False,
        "voice_engine_enabled": voice_engine.enabled,
        "voice_commands_count": len(voice_engine.commands),
        "version": __version__,
        # R6-C6: MQTT 可选集成状态（未安装/未启用时均为安全默认值）
        "mqtt_enabled": mqtt_status["enabled"],
        "mqtt_available": mqtt_status["available"],
        "mqtt_connected": mqtt_status["connected"],
        # R6-B9: 多房间同步（默认关闭）
        "multiroom_enabled": bool(config.get("multiroom_enabled", False)),
    }


@router.get("/api/events")
async def api_events(limit: int = 50, type: str = "", since: float = 0) -> dict:
    """A9: 最近事件表（拦截/下载/播放/异常），用于控制台排查与自动化联调

    R5-A8: 支持 type（事件类型）与 since（unix 秒）过滤，便于 HA/脚本增量拉取。
    """
    from app.events import get_recent
    limit = max(1, min(int(limit or 50), 200))
    return {"code": 0, "data": get_recent(limit, event_type=(type or ""), since=since or 0)}


@router.get("/api/events/status")
async def api_events_status() -> dict:
    """R6-C3: Webhook 投递可观测性（队列积压/最近投递/最近错误/丢弃数/订阅者数）"""
    from app.events import get_status
    return {"code": 0, "data": get_status()}


@router.post("/api/events/test")
async def api_events_test() -> dict:
    """R5-A8/C2: 主动发送一条测试事件，验证 webhook 配置与签名"""
    from app.events import send_test_event
    result = await send_test_event()
    return {"code": 0 if result.get("ok") else 1, "data": result,
            "msg": "" if result.get("ok") else result.get("reason", "发送失败")}


@router.get("/api/events/stream")
async def api_events_stream():
    """R5-C3: SSE 实时事件流（前端 toast / HA 免轮询）

    订阅者只持有有界队列；客户端断开时清理，避免订阅者泄漏。
    失败/不支持 SSE 的客户端可继续用 /api/events 轮询。
    """
    from app.events import subscribe, unsubscribe, get_recent

    queue = subscribe()

    async def _gen():
        try:
            # R6-10: 立即发一条注释帧，避免反向代理/HA 传感器把"首事件前无字节"判为空响应
            yield ": connected\n\n"
            # 先补发最近 20 条，避免订阅后看不到刚发生的事件
            for item in get_recent(20):
                yield f"data: {json.dumps(item, ensure_ascii=False)}\n\n"
            while True:
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=10)
                except asyncio.TimeoutError:
                    yield ": keep-alive\n\n"
                    continue
                yield f"data: {json.dumps(item, ensure_ascii=False)}\n\n"
        finally:
            unsubscribe(queue)

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/api/sources/health")
async def api_sources_health() -> dict:
    """P2-6/R4-03: 外部依赖健康度（网易云网关 / Cookie / 酷我 / 小米账号）

    R4-03: healthy 只代表"最近 10 分钟实测成功"，并回传可用数/最近探测时间；
    全部失败时 summary 明确显示 0/N，不再出现"10/10 可用"的假绿灯。
    """
    from app.search.netease import get_gateway_status, get_last_verify_ok_at
    from app.search.kuwo import get_kuwo_status
    netease_cfg = config.get("netease", {}) or {}
    gateways = get_gateway_status()
    healthy_count = sum(1 for g in gateways if g.get("healthy"))
    stale_count = sum(1 for g in gateways if g.get("state") == "stale")
    failed_count = sum(1 for g in gateways if g.get("state") == "failed")
    # R6-03: 最近探测时间取 last_probe_at（仅未验证的网关只有它，取 last_ok/last_fail 会显示"未验证"）
    probe_times = [
        g.get("last_probe_at") or g.get("last_ok_at") or g.get("last_fail_at") for g in gateways
    ]
    probe_times = [t for t in probe_times if t]
    # R6-A9: 插件/内置音源统一健康位（Provider.health 默认 unknown）
    from app.search import BUILTIN_PROVIDER_NAMES, get_all_providers
    from app.search.plugin_manager import plugin_manager
    configured_sources = config.get("search_sources", []) or []
    providers_health = {}
    try:
        providers = get_all_providers()
    except Exception as e:
        logger.debug(f"[Health] 音源列表获取失败（忽略）: {e}")
        providers = {}
    for name, provider in providers.items():
        try:
            health = await provider.health()
        except Exception as e:
            health = {"state": "unknown", "reason": str(e)}
        is_builtin = name in BUILTIN_PROVIDER_NAMES
        source = plugin_manager.get_provider_source(name)
        providers_health[name] = {
            "label": getattr(provider, "label", name),
            "color": getattr(provider, "color", "secondary"),
            "kind": "builtin" if is_builtin else "plugin",
            "source": source,
            "enabled": (
                bool(netease_cfg.get("enabled", True)) if name == "netease"
                else (True if is_builtin else (not configured_sources or source in configured_sources))
            ),
            "health": health,
        }
    return {
        "code": 0,
        "data": {
            "netease": {
                "enabled": bool(netease_cfg.get("enabled", True)),
                "cookie_set": bool(netease_cfg.get("cookie")),
                "last_verify_ok_at": get_last_verify_ok_at() or None,
                "available": healthy_count,
                "stale": stale_count,
                "failed": failed_count,
                "total": len(gateways),
                "last_probe_at": max(probe_times) if probe_times else None,
                "gateways": gateways,
            },
            "miot": {
                "configured": config.is_miot_configured(),
                "token_invalid": _is_token_invalid_cached(),
            },
            "kuwo": get_kuwo_status(),
            "providers": providers_health,
        },
    }


@router.get("/api/config/export")
async def api_config_export() -> Response:
    """导出配置（凭据脱敏）"""
    redacted = _redact_config(config.get_all())
    redacted.pop("netease_cookie_set", None)
    redacted.pop("webhook_secret_set", None)
    body = yaml.safe_dump(redacted, allow_unicode=True, default_flow_style=False)
    return Response(
        content=body, media_type="application/x-yaml",
        headers={"Content-Disposition": "attachment; filename=musicnest-config.yaml"},
    )


@router.post("/api/config/import")
async def api_config_import(body: dict) -> dict:
    """导入配置（仅接受 YAML 文本，走与 /api/config 相同的校验）"""
    raw = body.get("yaml", "") if isinstance(body, dict) else ""
    if not isinstance(raw, str) or not raw.strip():
        raise HTTPException(status_code=400, detail="缺少 yaml 内容")
    try:
        loaded = yaml.safe_load(raw) or {}
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"YAML 解析失败: {e}")
    if not isinstance(loaded, dict):
        raise HTTPException(status_code=400, detail="配置必须是 YAML 对象")
    updates = {}
    for key, value in loaded.items():
        if key in _CONFIG_WRITE_BLOCKED_KEYS or key in _CONFIG_IGNORED_KEYS or key == "netease_cookie_set":
            continue
        if key == "webhook_secret" and (
            not str(value or "").strip() or str(value).strip() == _COOKIE_SENTINEL
        ):
            # R6-02: 导出的脱敏文件里 webhook_secret 为空 → 不覆盖现有密钥
            continue
        if key == "mqtt_password" and (
            not str(value or "").strip() or str(value).strip() == _COOKIE_SENTINEL
        ):
            # R6-C6: 导出的脱敏文件里 mqtt_password 为空 → 不覆盖现有密码
            continue
        if key not in DEFAULT_CONFIG:
            continue
        updates[key] = value
    if isinstance(updates.get("netease"), dict):
        # 导入的脱敏文件 cookie 为空 → 不覆盖现有 Cookie
        if not str(updates["netease"].get("cookie", "") or "").strip():
            updates["netease"].pop("cookie", None)
    _validate_config_updates(updates)
    _apply_music_roots_updates(updates)
    old_music_path = config.get("music_path", "/music")
    config.update(_merge_config_updates(config.get_all(), updates))
    # Q-8: 导入配置同样触发热更新（扫描/语音/监控/日志/轮询间隔）
    await _apply_config_side_effects(updates, old_music_path)
    return {"code": 0, "msg": "配置已导入", "data": _redact_config(config.get_all())}


# ===== R6-B6: 备份 / 恢复（配置 + DB + 歌单） =====

_BACKUP_FORMAT = "musicnest-backup"
_BACKUP_FORMAT_VERSION = 1
_BACKUP_MAX_BYTES = 200 * 1024 * 1024
_BACKUP_MEMBERS = {"manifest.json", "config.yaml", "musicnest.db"}


def _version_parts(text: str) -> list[int]:
    nums = [int(x) for x in re.findall(r"\d+", str(text or ""))][:3]
    return nums + [0] * (3 - len(nums))


def _backup_compatible(manifest: dict, schema_version: int) -> tuple[str, list[str]]:
    """版本兼容校验，返回 (错误, 警告)

    规则：格式版本必须一致；备份的主版本不能高于当前主版本；
    备份的 DB schema 不能高于当前 schema（旧库允许，恢复后自动迁移）。
    """
    warnings: list[str] = []
    try:
        fmt = int(manifest.get("format_version") or 0)
    except (TypeError, ValueError):
        return "备份 manifest.format_version 非法", warnings
    if fmt != _BACKUP_FORMAT_VERSION:
        return f"备份格式版本不支持: {fmt}（当前 {_BACKUP_FORMAT_VERSION}）", warnings
    backup_ver = _version_parts(str(manifest.get("app_version") or "0.0.0"))
    current_ver = _version_parts(__version__)
    if backup_ver[0] > current_ver[0]:
        return (f"备份来自更高主版本 {manifest.get('app_version')}"
                f"（当前 {__version__}），拒绝恢复"), warnings
    if backup_ver[:2] > current_ver[:2]:
        warnings.append(
            f"备份版本 {manifest.get('app_version')} 高于当前 {__version__}，"
            f"未知配置项会被忽略"
        )
    try:
        backup_schema = int(manifest.get("schema_version") or 0)
    except (TypeError, ValueError):
        return "备份 manifest.schema_version 非法", warnings
    if backup_schema > schema_version:
        return (f"备份数据库版本 v{backup_schema} 高于当前 v{schema_version}，拒绝恢复"), warnings
    return "", warnings


def _backup_manifest(schema_version: int, counts: dict) -> dict:
    return {
        "format": _BACKUP_FORMAT,
        "format_version": _BACKUP_FORMAT_VERSION,
        "app_version": __version__,
        "schema_version": int(schema_version),
        "created_at": time.time(),
        "counts": counts,
    }


@router.get("/api/backup/export")
async def api_backup_export() -> Response:
    """R6-B6: 导出备份 zip（manifest + 完整配置 + sqlite 在线备份）

    备份包含小米凭据与网易云 Cookie，请只保存在自己的 NAS/内网。
    """
    from app.download.tracker import backup_db, get_schema_version

    schema_version = await asyncio.to_thread(get_schema_version)
    counts = {
        "alarms": len(config.get("alarms", []) or []),
        "playlists": len(config.get("playlists", []) or []),
        "smart_playlists": len(config.get("smart_playlists", []) or []),
        "playlist_sync": len(config.get("playlist_sync", []) or []),
    }
    import tempfile
    fd, zip_path = tempfile.mkstemp(prefix="musicnest-backup-", suffix=".zip")
    os.close(fd)
    db_tmp = f"{zip_path}.db"
    try:
        await backup_db(db_tmp)
        manifest = _backup_manifest(schema_version, counts)
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
            zf.writestr(
                "config.yaml",
                yaml.safe_dump(config.get_all(), allow_unicode=True, default_flow_style=False),
            )
            zf.write(db_tmp, "musicnest.db")
    finally:
        if os.path.exists(db_tmp):
            try:
                os.remove(db_tmp)
            except OSError:
                pass
    filename = f"musicnest-backup-{time.strftime('%Y%m%d-%H%M%S')}.zip"
    logger.info(f"[Backup] 导出备份: {filename} schema=v{schema_version} {counts}")
    return FileResponse(
        zip_path,
        media_type="application/zip",
        filename=filename,
        background=BackgroundTask(lambda: os.path.exists(zip_path) and os.remove(zip_path)),
    )


@router.post("/api/backup/import")
async def api_backup_import(body: dict) -> dict:
    """R6-B6: 从备份 zip 恢复（恢复前校验 → 停写 → 覆盖前自动备份 → 迁移）

    body: {"data": "<base64 zip>"}；返回恢复摘要与告警。
    """
    from app.download.tracker import DB_PATH, get_schema_version, init_db, restore_db

    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")
    raw_data = str(body.get("data", "") or "")
    if not raw_data.strip():
        raise HTTPException(status_code=400, detail="缺少备份数据（data 为 base64 zip）")
    if len(raw_data) > _BACKUP_MAX_BYTES * 2:
        return {"code": 1, "msg": "备份文件过大（上限 200MB）"}
    try:
        raw = base64.b64decode(raw_data, validate=True)
    except Exception:
        return {"code": 1, "msg": "备份数据不是合法的 base64"}
    if len(raw) > _BACKUP_MAX_BYTES:
        return {"code": 1, "msg": "备份文件过大（上限 200MB）"}

    schema_version = await asyncio.to_thread(get_schema_version)
    warnings: list[str] = []
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            names = set(zf.namelist())
            extra = names - _BACKUP_MEMBERS
            if extra:
                return {"code": 1, "msg": f"备份包含非法文件: {', '.join(sorted(extra))[:120]}"}
            if "manifest.json" not in names:
                return {"code": 1, "msg": "备份缺少 manifest.json，拒绝恢复"}
            manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
            if manifest.get("format") != _BACKUP_FORMAT:
                return {"code": 1, "msg": "不是 MusicNest 备份文件"}
            err, warnings = _backup_compatible(manifest, schema_version)
            if err:
                return {"code": 1, "msg": err}
            updates: dict = {}
            if "config.yaml" in names:
                loaded = yaml.safe_load(zf.read("config.yaml").decode("utf-8")) or {}
                if not isinstance(loaded, dict):
                    return {"code": 1, "msg": "备份中的配置不是 YAML 对象"}
                for key, value in loaded.items():
                    if key not in DEFAULT_CONFIG:
                        continue
                    if key in _CONFIG_IGNORED_KEYS or key.endswith("_set"):
                        continue
                    default_val = DEFAULT_CONFIG[key]
                    # 版本兼容：旧/新版本多出来的子键丢弃，只保留当前 schema 认识的
                    if isinstance(default_val, dict) and isinstance(value, dict):
                        unknown_sub = sorted(set(value) - set(default_val))
                        if unknown_sub:
                            value = {k: v for k, v in value.items() if k in default_val}
                            warnings.append(
                                f"配置项 {key} 中不认识的子键已忽略: {', '.join(unknown_sub)}"
                            )
                    updates[key] = value
                try:
                    _validate_config_updates(updates)
                except HTTPException as e:
                    return {"code": 1, "msg": f"备份配置校验失败: {e.detail}"}
                if "music_paths" in updates or "music_path" in updates:
                    _filter_imported_music_roots(updates, warnings)
            db_bytes = zf.read("musicnest.db") if "musicnest.db" in names else b""
    except zipfile.BadZipFile:
        return {"code": 1, "msg": "备份文件已损坏（不是合法 zip）"}
    except Exception as e:
        return {"code": 1, "msg": f"备份解析失败: {str(e)[:120]}"}

    # 覆盖前自动备份（配置 + 当前 DB），出问题可人工回滚
    stamp = time.strftime("%Y%m%d-%H%M%S")
    db_path = Path(DB_PATH)
    pre_db = db_path.with_name(f"{db_path.name}.pre-restore-{stamp}.db")
    pre_cfg = Path(config._config_path).with_name(f"config.yaml.pre-restore-{stamp}")
    pre_paths: list[str] = []
    try:
        from app.download.tracker import backup_db
        await backup_db(str(pre_db))
        pre_paths.append(str(pre_db))
    except Exception as e:
        warnings.append(f"恢复前数据库备份失败: {str(e)[:80]}")
    try:
        pre_cfg.write_text(
            yaml.safe_dump(config.get_all(), allow_unicode=True, default_flow_style=False),
            encoding="utf-8",
        )
        pre_paths.append(str(pre_cfg))
    except Exception as e:
        warnings.append(f"恢复前配置备份失败: {str(e)[:80]}")

    # 停写：暂停下载派发，等正在处理的任务收尾后覆盖 DB
    from app.download.worker import set_paused
    set_paused(True)
    restored_db = False
    restored_schema = schema_version
    try:
        await asyncio.sleep(0.5)
        if db_bytes:
            tmp_db = str(db_path.with_name(f"{db_path.name}.restore-{stamp}.tmp"))
            try:
                Path(tmp_db).write_bytes(db_bytes)
                restored_schema = await restore_db(tmp_db)
                # 旧版本备份 → 立刻跑迁移到当前 schema
                await init_db()
                restored_db = True
            finally:
                try:
                    os.remove(tmp_db)
                except OSError:
                    pass
        if updates:
            old_music_path = config.get("music_path", "/music")
            config.update(_merge_config_updates(config.get_all(), updates))
            await _apply_config_side_effects(updates, old_music_path)
    except Exception as e:
        logger.error(f"[Backup] 恢复失败: {e}", exc_info=True)
        return {"code": 1, "msg": f"恢复失败: {str(e)[:120]}", "data": {"pre_restore_files": pre_paths}}
    finally:
        set_paused(False)

    try:
        from app.events import emit
        emit("backup_restore", db_restored=restored_db,
             config_keys=len(updates), schema_version=restored_schema)
    except Exception:
        pass
    logger.info(
        f"[Backup] 恢复完成: db={restored_db} schema=v{restored_schema} "
        f"config_keys={len(updates)} pre={pre_paths}"
    )
    return {
        "code": 0,
        "msg": "备份已恢复",
        "data": {
            "db_restored": restored_db,
            "config_keys": len(updates),
            "schema_version": restored_schema,
            "backup_app_version": manifest.get("app_version", ""),
            "pre_restore_files": pre_paths,
            "warnings": warnings,
            "restart_recommended": True,
        },
    }


@router.get("/api/logs")
async def api_logs(lines: int = 200) -> dict:
    """查看最近日志（脱敏后展示，用于网页排障）"""
    lines = min(max(lines, 10), 1000)
    path = Path(_DEBUG_LOG_PATH)
    if not path.exists():
        return {"code": 0, "data": {"lines": [], "path": _DEBUG_LOG_PATH}}
    def _tail() -> list[str]:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return [ln.rstrip("\n") for ln in f.readlines()[-lines:]]
    try:
        content = await asyncio.to_thread(_tail)
    except Exception as e:
        return {"code": 1, "msg": f"读取日志失败: {e}", "data": {"lines": []}}
    return {"code": 0, "data": {"lines": [_redact_log_text(x) for x in content], "path": _DEBUG_LOG_PATH}}


@router.get("/api/update/check")
async def api_update_check() -> dict:
    """检查更新（GitHub Releases，可选；失败静默返回当前版本）"""
    repo = os.environ.get("UPDATE_CHECK_REPO", "lendo/MusicNest")
    result = {"current": __version__, "latest": "", "update_available": False, "url": ""}
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(connect=5.0, read=8.0)) as client:
            resp = await client.get(
                f"https://api.github.com/repos/{repo}/releases/latest",
                headers={"Accept": "application/vnd.github+json"},
            )
            if resp.status_code == 200:
                data = resp.json()
                latest = str(data.get("tag_name", "")).lstrip("v")
                result["latest"] = latest
                result["url"] = data.get("html_url", "")
                result["update_available"] = bool(latest and latest != __version__)
    except Exception as e:
        logger.debug(f"[Update] 检查更新失败: {e}")
    return {"code": 0, "data": result}


async def _ensure_default_device_selection(devices: list | None = None) -> None:
    """R3-03 / Q-2: 首次登录或换账号后默认勾选，避免语音/拦截/播放静默失效

    规则：
      * 自动启用只做一次（用户主动取消全部勾选后不再被打开）；
      * "已自动勾选过的账号"落盘（R5-04），进程重启后不会被当成换账号重新勾选；
      * 换账号（miot_user_id 变化）复位标记，按新账号设备自动启用；
      * 每次调用都按当前设备列表裁剪 device_selections，清掉旧账号遗留 ID（Q-11）。
    """
    try:
        if devices is None:
            client = await _check_miot()
            devices = await client.get_device_list()
        if not devices:
            return
        valid_ids = {d.get("deviceID", "") for d in devices if d.get("deviceID")}
        selections: dict = dict(config.get("device_selections", {}) or {})
        pruned = {k: v for k, v in selections.items() if k in valid_ids}
        selections_changed = pruned != selections

        # Q-2/R5-04: 账号切换后复位一次性标记，让新账号的设备能自动启用。
        # 账号记录必须持久化，否则每次重启都判定"换账号"并重新勾选设备。
        user_id = config.get("miot_user_id", "") or ""
        if user_id and user_id != (config.get("_device_autoselect_user_id", "") or ""):
            config.set("_device_autoselect_user_id", user_id)
            if config.get("_device_autoselect_done", False):
                config.set("_device_autoselect_done", False)

        if config.get("_device_autoselect_done", False):
            if selections_changed:
                config.set("device_selections", pruned)
            return
        if any(bool(v) for v in pruned.values()):
            config.set("_device_autoselect_done", True)
            if user_id:
                config.set("_device_autoselect_user_id", user_id)
            if selections_changed:
                config.set("device_selections", pruned)
            return
        online = [d for d in devices if d.get("presence") == "online"]
        target = (online or devices)[0]
        did = target.get("deviceID", "")
        if not did:
            return
        pruned[did] = True
        config.set("device_selections", pruned)
        # 只自动启用一次：用户之后主动取消全部勾选时不再被重新打开
        config.set("_device_autoselect_done", True)
        if user_id:
            config.set("_device_autoselect_user_id", user_id)
        logger.info(
            "[DeviceSelect] 发现设备，默认启用: %s (%s...)；其余设备可在设备页勾选",
            target.get("name", ""), did[:12],
        )
    except Exception as e:
        logger.debug(f"[DeviceSelect] 默认勾选设备失败（忽略）: {e}")


@router.get("/api/config/server_host/detect")
async def api_detect_server_host() -> dict:
    """R3-18: 自动检测本机局域网地址，供设置页一键填回 server_host（NAS 换网后自救）"""
    host = _detect_lan_server_host()
    if not host:
        return {"code": 1, "msg": "未检测到可用的局域网地址，请手动填写"}
    return {"code": 0, "data": {"server_host": host}}


@router.get("/api/devices")
async def api_devices() -> dict:
    """设备列表（含勾选状态）

    R4-11: 附加本地别名 display_name 与最近在线时间 last_online_at。
    """
    try:
        client = await _check_miot()
        devices = await client.get_device_list()
        # R3-03/R5-17: 老用户/首装都自愈一次默认勾选（复用已取到的设备列表，避免二次请求）
        await _ensure_default_device_selection(devices)
        # 合并本地勾选状态
        selections: dict = config.get("device_selections", {})
        aliases: dict = config.get("device_aliases", {}) or {}
        now = time.time()
        for d in devices:
            did = d.get("deviceID", "")
            d["selected"] = bool(selections.get(did, False))
            alias = str(aliases.get(did, "") or "")
            d["alias"] = alias
            d["display_name"] = alias or d.get("name", "")
            if d.get("presence") == "online":
                _device_last_seen[did] = now
            d["last_online_at"] = _device_last_seen.get(did) or d.get("last_online_at")
        return {"code": 0, "data": devices}
    except ValueError:
        return {"code": 1, "msg": "未配置小米账号", "data": []}
    except Exception as e:
        logger.error(f"[API] /api/devices 获取设备列表失败: {e}", exc_info=True)
        return {"code": 1, "msg": str(e), "data": []}


@router.post("/api/devices/alias")
async def api_devices_alias(body: dict) -> dict:
    """R4-11: 设置/清除设备本地别名（不写回 MiOT，全站统一显示）"""
    device_id = str(body.get("device_id", "") or "")
    alias = str(body.get("alias", "") or "").strip()
    if not device_id:
        return {"code": 1, "msg": "缺少 device_id"}
    # 去掉控制字符并限制长度，避免把换行/超长文本写进配置与页面
    alias = "".join(ch for ch in alias if ch.isprintable()).strip()
    if len(alias) > 20:
        return {"code": 1, "msg": "别名最多 20 个字符"}
    try:
        devices = await _get_device_list(use_cache=False)
    except Exception as e:
        return {"code": 1, "msg": f"获取设备列表失败: {e}"}
    if device_id not in {d.get("deviceID", "") for d in (devices or [])}:
        return {"code": 1, "msg": "设备不存在或不属于当前账号"}
    aliases = dict(config.get("device_aliases", {}) or {})
    if alias:
        aliases[device_id] = alias
    else:
        aliases.pop(device_id, None)
    config.set("device_aliases", aliases)
    return {"code": 0, "msg": "别名已保存", "data": {"device_id": device_id, "alias": alias}}


@router.post("/api/devices/select")
async def api_devices_select(body: dict) -> dict:
    """更新设备勾选状态"""
    device_id = body.get("device_id", "")
    selected = body.get("selected", False)
    if not device_id:
        return {"code": 1, "msg": "缺少 device_id"}
    # N-6: 先校验再写配置——旧实现先落盘再用 int 切片打日志，500 后配置已被污染
    if not isinstance(device_id, str):
        return {"code": 1, "msg": "device_id 必须是字符串"}
    if not isinstance(selected, bool):
        return {"code": 1, "msg": "selected 必须是布尔值"}
    # Q-11: 只允许勾选当前账号真实存在的设备，避免拼错 ID / 旧账号 ID
    # 让轨道2 持续对不存在的设备发请求，并在 /api/monitor/status 里出现幽灵设备
    try:
        devices = await _get_device_list(use_cache=False)
    except Exception as e:
        return {"code": 1, "msg": f"获取设备列表失败，无法校验设备: {e}"}
    valid_ids = {d.get("deviceID", "") for d in (devices or []) if d.get("deviceID")}
    if device_id not in valid_ids:
        return {"code": 1, "msg": "设备不存在或不属于当前账号，请刷新设备列表"}
    logger.info(f"[DeviceSelect] device={device_id[:12]}... selected={selected}")
    selections: dict = config.get("device_selections", {})
    selections[device_id] = selected
    config.set("device_selections", selections)
    return {"code": 0, "msg": "ok"}


@router.post("/api/devices/auth")
async def api_devices_auth(body: dict) -> dict:
    """小米登录"""
    action = body.get("action", "")

    if action == "get_qr":
        result = await miauth.get_qr_code()
        if not result:
            return {"code": 1, "msg": "获取二维码失败"}
        config.update({"_auth_lp_url": result["lp_url"], "_auth_device_id": result["device_id"]})
        return {"code": 0, "data": result}

    elif action == "password_login":
        username = body.get("username", "").strip()
        password = body.get("password", "")
        if not username or not password:
            return {"code": 1, "msg": "请输入账号和密码"}
        result = await miauth.login_with_password(username, password)
        if result.get("ok"):
            service_token = result.get("serviceToken", "")
            user_id = result.get("userId", "")
            ssecurity = result.get("ssecurity", "")
            pass_token = result.get("passToken", "")  # 密码登录也可能返回 passToken
            device_id = _generate_device_id()
            if service_token and user_id:
                config.update({
                    "miot_token": service_token,
                    "miot_user_id": user_id,
                    "miot_ssecurity": ssecurity,
                    "miot_device_id": device_id,
                    "miot_pass_token": pass_token,  # 持久化 passToken 用于后续自动刷新
                })
                await _init_miot_client(user_id, service_token)
                # 重置 token 失效标志，恢复 core.monitor/core.media_watcher 轮询
                from app.miot.token_refresh import reset_token_invalid
                reset_token_invalid()
                # H-1: 首次登录后立即探测 LAN IP，避免容器内 localhost 导致音箱拉流失败
                _ensure_server_host()
                # R3-03: 首次登录后默认勾选设备，避免语音/拦截/播放静默失效
                await _ensure_default_device_selection()
                # 启动对话监控和媒体状态轮询
                if config.get("conversation_monitor_enabled", True):
                    await _start_monitor()
                return {"code": 0, "msg": "登录成功", "data": {"userId": user_id}}
        return {"code": 1, "msg": result.get("msg", "登录失败")}

    elif action == "poll_qr":
        lp_url = body.get("lp_url") or config.get("_auth_lp_url", "")
        device_id = body.get("device_id") or config.get("_auth_device_id", "")
        if not lp_url or not device_id:
            return {"code": 1, "msg": "请先生成二维码"}

        result = await miauth.poll_qr_result(lp_url, device_id)
        if not result:
            return {"code": 0, "msg": "等待扫码...", "data": None}

        if result.get("state") == "expired":
            return {
                "code": 0,
                "msg": result.get("message", "二维码已过期"),
                "data": {"expired": True},
            }

        if result.get("state") == "confirmed":
            pass_token = result.get("passToken", "")
            user_id = result.get("userId", "")
            c_user_id = result.get("cUserId", "")

            # 用 passToken 交换 micoapi 的 serviceToken
            token_result = await miauth.exchange_token(pass_token, user_id, c_user_id)
            if token_result:
                service_token = token_result["serviceToken"]
                user_id = token_result["userId"]
                ssecurity = token_result.get("ssecurity", "")

                config.update({
                    "miot_token": service_token,
                    "miot_user_id": user_id,
                    "miot_ssecurity": ssecurity,
                    "miot_device_id": device_id,
                    "miot_pass_token": pass_token,  # 持久化 passToken 用于后续自动刷新
                })
                config.update({"_auth_lp_url": "", "_auth_device_id": ""})

                await _init_miot_client(user_id, service_token)
                # 重置 token 失效标志，恢复 core.monitor/core.media_watcher 轮询
                from app.miot.token_refresh import reset_token_invalid
                reset_token_invalid()
                # H-1: 首次登录后立即探测 LAN IP，避免容器内 localhost 导致音箱拉流失败
                _ensure_server_host()
                # R3-03: 首次登录后默认勾选设备，避免语音/拦截/播放静默失效
                await _ensure_default_device_selection()
                # 启动对话监控和媒体状态轮询
                if config.get("conversation_monitor_enabled", True):
                    await _start_monitor()
                return {
                    "code": 0,
                    "msg": "登录成功",
                    "data": {"userId": user_id},
                }

            return {"code": 1, "msg": "Token 交换失败"}

        # state == "waiting" / "failed"
        return {"code": 0, "msg": result.get("message", "等待扫码..."), "data": None}

    elif action == "check":
        if config.is_miot_configured():
            return {"code": 0, "data": {"configured": True, "userId": config.get("miot_user_id")}}
        return {"code": 0, "data": {"configured": False}}

    elif action == "logout":
        config.update({
            "miot_token": "",
            "miot_user_id": "",
            "miot_ssecurity": "",
            "miot_pass_token": "",
        })
        # R5-18: 登出只清凭据，保留设备勾选。
        # 换账号时由 _ensure_default_device_selection 依据 miot_user_id 变化
        # 自动复位标记并裁剪旧账号设备；同账号重登不会丢多设备勾选。
        # B10: stop_refresh_loop 已是 no-op（纯被动 401 模式），移除死代码
        # 持有 _miot_init_lock 销毁单例：防止与 _check_miot/_init_miot_client 并发交错，
        # 出现"旧 client 被 close 后仍被其他请求使用"或"刚重建的 client 被 logout 置 None"
        async with _miot_init_lock:
            if core.miot_client:
                await core.miot_client.close()
                core.miot_client = None
            if core.monitor:
                await core.monitor.stop()
                core.monitor = None
            if core.media_watcher:
                await core.media_watcher.stop()
                core.media_watcher = None
        return {"code": 0, "msg": "已登出"}

    return {"code": 1, "msg": f"未知操作: {action}"}


async def _apply_config_side_effects(updates: dict, old_music_path: str) -> None:
    """Q-8: 配置写入后的统一热更新入口（/api/config 与 /api/config/import 共用）

    导入配置以前只落盘不生效（监控/语音/自动扫描仍按旧值跑），
    这里把所有"保存后需要重建/重启"的分支收敛到一处。
    """
    # S-4/R6-B8：音乐根变更后同步扫描器并重建索引（多根逐项比较）
    current_roots = config.music_roots()
    if [os.path.realpath(str(p)) for p in current_roots] != \
            [os.path.realpath(str(p)) for p in scanner.music_paths]:
        scanner.set_music_paths(current_roots)
        _create_background_task(scanner.scan(), "rescan_after_music_path")

    # 如果更新了定时扫描间隔，实时生效
    if "auto_scan_interval" in updates:
        scanner.set_auto_scan(int(updates["auto_scan_interval"]))

    # 如果更新了语音引擎开关，实时生效
    if "voice_engine_enabled" in updates:
        voice_engine.enabled = bool(updates["voice_engine_enabled"])

    # 如果更新了对话监控开关，实时生效（V-6：轨道1/轨道2 成对启停）
    if "conversation_monitor_enabled" in updates:
        enabled = bool(updates["conversation_monitor_enabled"])
        if enabled and core.miot_client:
            await _start_monitor()
            logger.info("[Config] 对话监控（含轨道2）已实时启动")
        elif not enabled:
            await core._stop_monitor()
            logger.info("[Config] 对话监控与轨道2 已实时停止")

    # V-6: 轨道2 独立开关——关闭时立即停掉旧实例，开启时按需拉起
    if "media_watcher_enabled" in updates and not bool(updates["media_watcher_enabled"]):
        await core._stop_media_watcher()
        logger.info("[Config] 轨道2 已实时停止")
    elif "media_watcher_enabled" in updates and bool(updates["media_watcher_enabled"]) and core.miot_client:
        if core.media_watcher is None:
            await core._start_media_watcher()
            # Q-10: 只有实例真的起来了才打"已启动"；对话监控关闭时轨道2 会被主动跳过
            if core.media_watcher is not None:
                logger.info("[Config] 轨道2 已实时启动")
            else:
                logger.info("[Config] 轨道2 未启动：需先开启对话监控")

    # 如果更新了 debug_logging，重新设置调试日志
    if "debug_logging" in updates:
        _setup_debug_logging()

    # 轮询间隔 / 轨道2 开关 / 设备刷新间隔变更后重启监控使其立即生效
    if any(k in updates for k in (
        "poll_interval", "media_watcher_interval", "media_watcher_enabled",
        "monitor_device_refresh_interval",
    )):
        _restart_monitor_if_running()

    # R5-08/R5-10: 音源配置（Cookie/启停）变化后清空搜索缓存，配置立即生效
    if any(k in updates for k in ("netease", "netease_cookie", "search_sources")):
        try:
            from app.routers.download import clear_search_cache
            clear_search_cache()
        except Exception:
            pass
    # R5-A1: 插件音源启停即时生效
    if "search_sources" in updates:
        try:
            from app.search.plugin_manager import plugin_manager
            plugin_manager.apply_enabled(updates.get("search_sources") or [])
        except Exception as e:
            logger.warning(f"[Plugins] 应用音源启停失败: {e}")

    # R6-C6: MQTT 配置变更后重建连接（未启用时等价于停止）
    if any(str(k).startswith("mqtt_") for k in updates):
        try:
            from app.mqtt import restart as _restart_mqtt
            await asyncio.to_thread(_restart_mqtt)
        except Exception as e:
            logger.warning(f"[MQTT] 应用配置失败: {e}")

    # R6-B9: 多房间开关/分组/轮询间隔变更后收敛运行状态
    if any(k in updates for k in (
        "multiroom_enabled", "multiroom_groups", "multiroom_sync_interval",
    )):
        try:
            from app.multiroom import multiroom
            await multiroom.on_config_changed()
        except Exception as e:
            logger.warning(f"[MultiRoom] 应用配置失败: {e}")


@router.post("/api/config")
async def api_config(body: dict) -> dict:
    """更新配置"""
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")

    # M-8：凭据/结构化业务数据不允许走通用配置写入
    blocked = [k for k in body if k in _CONFIG_WRITE_BLOCKED_KEYS]
    if blocked:
        raise HTTPException(
            status_code=400,
            detail=f"配置键不允许通过该接口写入: {', '.join(sorted(blocked)[:5])}",
        )

    # S-2：嵌套 netease.cookie 的空值/哨兵值视为"不修改"，避免静默清空已存凭据
    updates = copy.deepcopy(body)
    netease_patch = updates.get("netease")
    if isinstance(netease_patch, dict):
        cookie = netease_patch.get("cookie", None)
        if cookie is None or not str(cookie).strip() or str(cookie).strip() == _COOKIE_SENTINEL:
            netease_patch.pop("cookie", None)
        if not netease_patch:
            updates.pop("netease", None)

    # 兼容旧写法 netease_cookie（顶层字符串），空值同样忽略
    cookie_val = updates.pop("netease_cookie", "")
    if cookie_val and str(cookie_val).strip() not in ("", _COOKIE_SENTINEL):
        updates.setdefault("netease", {})
        if isinstance(updates["netease"], dict):
            updates["netease"]["cookie"] = str(cookie_val).strip()
            logger.info("[Config] 网易云 Cookie 已更新: %d 字符", len(str(cookie_val).strip()))

    # M-10: 兼容旧前端顶层 flac_priority 写法，映射到 download.flac_priority
    legacy_flac = updates.pop("flac_priority", None)
    if legacy_flac is not None:
        updates.setdefault("download", {})
        if isinstance(updates["download"], dict):
            updates["download"]["flac_priority"] = bool(legacy_flac)

    updates.pop("version", None)
    # R6-02: GET 派生字段（*_set）只读，回传时不写入配置文件
    updates.pop("webhook_secret_set", None)
    updates.pop("netease_cookie_set", None)

    # R6-02: webhook_secret 空值/哨兵视为"不修改"，避免前端回传脱敏配置时清空密钥
    if "webhook_secret" in updates:
        secret_val = str(updates.get("webhook_secret") or "").strip()
        if not secret_val or secret_val == _COOKIE_SENTINEL:
            updates.pop("webhook_secret", None)

    # R6-C6: mqtt_password 同理，脱敏回传的空值不清空已存密码
    if "mqtt_password" in updates:
        pw_val = str(updates.get("mqtt_password") or "").strip()
        if not pw_val or pw_val == _COOKIE_SENTINEL:
            updates.pop("mqtt_password", None)

    # S-3：先完成全部校验，再落盘（避免"500 但配置已改"的半生效状态）
    _validate_config_updates(updates)

    _apply_music_roots_updates(updates)

    old_music_path = config.get("music_path", "/music")
    merged = _merge_config_updates(config.get_all(), updates)
    config.update(merged)

    # Q-8: 热更新统一走公共函数（扫描/语音/监控/日志/轮询间隔）
    await _apply_config_side_effects(updates, old_music_path)

    return {"code": 0, "data": _redact_config(config.get_all())}


@router.get("/api/config")
async def api_get_config() -> dict:
    """获取配置（凭据字段脱敏，不返回 token/cookie 明文）"""
    return {"code": 0, "data": {**_redact_config(config.get_all()), "version": __version__}}


@router.post("/api/netease/verify-cookie")
async def api_netease_verify_cookie(body: dict) -> dict:
    """验证网易云 Cookie（S-2: 未传 cookie 时验证已保存的 Cookie）"""
    cookie = str(body.get("cookie", "") or "").strip()
    if not cookie:
        cookie = (config.get("netease", {}) or {}).get("cookie", "") or ""
    if not cookie:
        return {"code": 1, "msg": "请输入 Cookie"}
    valid = await netease_verify_cookie(cookie)
    if valid:
        return {"code": 0, "msg": "Cookie 有效", "data": {"valid": True}}
    # R6-C2: Cookie 失效事件（HA/通知可据此提醒重新登录）
    try:
        from app.events import emit
        emit("cookie_invalid", source="netease", reason="验证未通过")
    except Exception:
        pass
    return {"code": 1, "msg": "Cookie 无效，请重新获取", "data": {"valid": False}}
