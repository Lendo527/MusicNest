"""配置校验与脱敏（按 CONFIG_SCHEMA 派生的元数据表）

R6-A10：由 app/core.py 拆分而来，只做物理搬迁，逻辑未改动。
拆分模块统一通过 `_core.<name>` 晚绑定访问 core 提供的符号（函数/常量/可变全局），
使 `core.X = ...` 的 monkeypatch 与全局重绑定语义与拆分前一致。
"""

import copy
import logging
import os
from fastapi import HTTPException
from pathlib import Path

logger = logging.getLogger("musicnest")

from app import core as _core  # noqa: E402  循环导入：只做运行期属性访问

__all__ = [
    "_COOKIE_SENTINEL",
    "_redact_config",
    "_config_type_ok",
    "_validate_config_updates",
    "_merge_config_updates",
    "_validate_music_path",
    "_validate_music_paths",
    "_validate_voice_command_payload",
]


# R6-A7: 脱敏 / 禁写 / 忽略 / 范围 / 枚举表统一由 app.config.CONFIG_SCHEMA 派生
# （见文件头 import），core 不再维护副本，避免新增配置键时多张表漏改。
# 唯一保留在本地的：Cookie 脱敏哨兵（POST 语义，不属于 schema 元数据）
_COOKIE_SENTINEL = "******"


def _redact_config(data: dict) -> dict:
    """脱敏配置：凭据类字段置空，防止未授权 GET 一次性拿到全部账号凭据

    S-2：附带 netease_cookie_set 标志，前端据此显示"已配置"而不是把空值当真实值回写。
    """
    out = dict(data)
    for k in _core._REDACTED_CONFIG_KEYS:
        if k in out:
            out[k] = ""
    netease = out.get("netease")
    cookie_set = False
    if isinstance(netease, dict):
        cookie_set = bool(netease.get("cookie"))
        out["netease"] = {**netease, "cookie": ""}
    out["netease_cookie_set"] = cookie_set
    # R6-02: webhook 密钥同样只回传"是否已配置"，前端据此显示占位符
    out["webhook_secret_set"] = bool(data.get("webhook_secret"))
    return out


def _config_type_ok(default_val, value) -> bool:
    """按默认配置的类型判断写入值是否合法（bool 与 int 严格区分）"""
    if isinstance(default_val, bool):
        return isinstance(value, bool)
    if isinstance(default_val, (int, float)):
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if isinstance(default_val, str):
        return isinstance(value, str)
    if isinstance(default_val, list):
        return isinstance(value, list)
    if isinstance(default_val, dict):
        return isinstance(value, dict)
    return True


def _validate_config_updates(body: dict) -> None:
    """S-3/R6-A7：按 CONFIG_SCHEMA 派生的默认值与元数据递归校验，不合法直接 400

    范围（range）、枚举（enum）、webhook_url 特殊校验都读 schema，不再在这里写死。
    """
    for key, value in body.items():
        if key in _core._CONFIG_IGNORED_KEYS:
            continue
        default_val = _core.DEFAULT_CONFIG.get(key, None)
        if key not in _core.DEFAULT_CONFIG:
            raise HTTPException(status_code=400, detail=f"未知配置键: {key}")
        if not _core._config_type_ok(default_val, value):
            raise HTTPException(status_code=400, detail=f"配置键 {key} 类型错误")
        if isinstance(default_val, dict) and isinstance(value, dict):
            for sub_key, sub_val in value.items():
                sub_default = default_val.get(sub_key, None)
                if sub_key not in default_val:
                    raise HTTPException(
                        status_code=400, detail=f"未知配置键: {key}.{sub_key}"
                    )
                if not _core._config_type_ok(sub_default, sub_val):
                    raise HTTPException(
                        status_code=400, detail=f"配置键 {key}.{sub_key} 类型错误"
                    )
                full_key = f"{key}.{sub_key}"
                rng = _core._CONFIG_NUM_RANGES.get(full_key)
                if rng and isinstance(sub_val, (int, float)):
                    if not (rng[0] <= sub_val <= rng[1]):
                        raise HTTPException(
                            status_code=400,
                            detail=f"{full_key} 取值需在 {rng[0]}-{rng[1]} 之间",
                        )
                allowed = _core._CONFIG_ENUM_VALUES.get(full_key)
                if allowed and sub_val not in allowed:
                    raise HTTPException(
                        status_code=400,
                        detail=f"{full_key} 取值需为 {'/'.join(allowed)}",
                    )
        rng = _core._CONFIG_NUM_RANGES.get(key)
        if rng and isinstance(value, (int, float)):
            if not (rng[0] <= value <= rng[1]):
                raise HTTPException(
                    status_code=400, detail=f"{key} 取值需在 {rng[0]}-{rng[1]} 之间"
                )
        allowed = _core._CONFIG_ENUM_VALUES.get(key)
        if allowed and value not in allowed:
            raise HTTPException(
                status_code=400, detail=f"{key} 取值需为 {'/'.join(allowed)}"
            )
        # A9/C2: Webhook URL 必须 http(s) 且不能指向 link-local/云元数据
        if _core._CONFIG_VALIDATORS.get(key) == "webhook_url" and value:
            from app.events import validate_webhook_url
            if not validate_webhook_url(str(value)):
                raise HTTPException(
                    status_code=400,
                    detail="webhook_url 必须是 http/https 地址，且不能指向 link-local/元数据地址",
                )


def _merge_config_updates(current: dict, updates: dict) -> dict:
    """递归合并配置（dict 子键合并而非整体覆盖），避免遗漏字段被清空"""
    merged = copy.deepcopy(current)
    for key, value in updates.items():
        if isinstance(merged.get(key), dict) and isinstance(value, dict):
            merged[key] = _core._merge_config_updates(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


# R6-B8: 单次最多接受 16 个音乐根，避免配置面被塞入超长列表
MAX_MUSIC_ROOTS = 16


def _allowed_music_roots() -> list[Path]:
    """R6-B8: 允许的音乐根白名单（/music、MUSIC_PATH 与当前已配置的根）

    只收窄不扩大：新根必须落在这些根之一或其子目录内，
    不会因为提交了新的 music_paths 就把新目录自身变成白名单。
    """
    candidates = [os.environ.get("MUSIC_PATH", "/music"), "/music"]
    try:
        candidates.extend(_core.config.music_roots())
        candidates.append(_core.config.get("music_path", "") or "")
    except Exception:
        pass
    roots: list[Path] = []
    for r in candidates:
        if not r:
            continue
        try:
            roots.append(Path(os.path.realpath(str(r))))
        except Exception:
            continue
    return roots


def _validate_music_root(raw, allowed_roots: list[Path]) -> Path:
    """校验单个音乐根：非空、位于白名单内、真实存在且为目录"""
    mp = str(raw or "").strip()
    if not mp:
        raise HTTPException(status_code=400, detail="音乐根目录不能为空")
    real = Path(os.path.realpath(mp))
    if not allowed_roots:
        raise HTTPException(status_code=400, detail="音乐库挂载点不可用")
    if not any(real == root or real.is_relative_to(root) for root in allowed_roots):
        raise HTTPException(
            status_code=400,
            detail=f"音乐根目录必须位于预置挂载点内（/music 或 MUSIC_PATH 指定的目录）: {mp}",
        )
    if not real.is_dir():
        raise HTTPException(status_code=400, detail=f"音乐根目录不存在或不是目录: {mp}")
    return real


def _validate_music_path(raw) -> str:
    """S-4：music_path 只允许落在预置挂载点（/music 或 MUSIC_MOUNT）内"""
    return str(_validate_music_root(raw, _allowed_music_roots()))


def _validate_music_paths(raw) -> list[str]:
    """R6-B8: 校验音乐根列表（逐项白名单校验 + realpath 去重，保持提交顺序）

    空列表合法（= 回退到 music_path 单根），便于前端清空多根配置。
    """
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise HTTPException(status_code=400, detail="music_paths 必须是字符串数组")
    if len(raw) > MAX_MUSIC_ROOTS:
        raise HTTPException(
            status_code=400, detail=f"music_paths 最多 {MAX_MUSIC_ROOTS} 个目录"
        )
    allowed = _allowed_music_roots()
    roots: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            raise HTTPException(status_code=400, detail="music_paths 必须是非空字符串数组")
        real = str(_validate_music_root(item, allowed))
        if real in seen:
            continue
        seen.add(real)
        roots.append(real)
    return roots


def _validate_voice_command_payload(body: dict, *, partial: bool = False) -> None:
    """H-2：校验语音指令配置，非法直接 400，避免 null/字符串 keywords 打挂整条链路"""
    cmd_type = body.get("type", None)
    if cmd_type is not None or not partial:
        if cmd_type not in _core._KNOWN_VOICE_TYPES:
            raise HTTPException(status_code=400, detail=f"未知的指令类型: {cmd_type}")

    if "keywords" in body or not partial:
        keywords = body.get("keywords", None)
        if not isinstance(keywords, list):
            raise HTTPException(status_code=400, detail="keywords 必须是字符串数组")
        if not keywords:
            raise HTTPException(status_code=400, detail="keywords 不能为空")
        if not all(isinstance(k, str) and k.strip() for k in keywords):
            raise HTTPException(status_code=400, detail="keywords 必须是非空字符串数组")

    if "enabled" in body or not partial:
        if not isinstance(body.get("enabled", True), bool):
            raise HTTPException(status_code=400, detail="enabled 必须是布尔值")

    param = body.get("param", None)
    effective_type = cmd_type
    if param is not None:
        if not isinstance(param, str):
            raise HTTPException(status_code=400, detail="param 必须是字符串")
        if effective_type == "set_play_mode" and param not in _core._VOICE_MODE_PARAMS:
            raise HTTPException(status_code=400, detail=f"set_play_mode 的 param 非法: {param}")
        if effective_type == "set_volume" and param not in _core._VOICE_VOLUME_PARAMS:
            raise HTTPException(status_code=400, detail=f"set_volume 的 param 非法: {param}")
