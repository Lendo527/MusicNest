"""通用辅助：日志脱敏、曲库下标映射、token 状态与歌单定位

R6-A10：由 app/core.py 拆分而来，只做物理搬迁，逻辑未改动。
拆分模块统一通过 `_core.<name>` 晚绑定访问 core 提供的符号（函数/常量/可变全局），
使 `core.X = ...` 的 monkeypatch 与全局重绑定语义与拆分前一致。
"""

import logging
import re

from app.config import config

logger = logging.getLogger("musicnest")

from app import core as _core  # noqa: E402  循环导入：只做运行期属性访问

__all__ = [
    "_redact_log_text",
    "_app_start_time",
    "_is_token_invalid_cached",
    "_songs_with_index",
    "_find_playlist_sync_index",
]


# ===== 路由区内的辅助函数/常量（P2-10 迁移到 core） =====
def _redact_log_text(text: str) -> str:
    """日志脱敏：屏蔽 Cookie / token / ssecurity 等凭据值"""
    text = re.sub(r'(?i)(cookie["\']?\s*[:=]\s*)([^\s,;]{6,})', r'\1******', text)
    text = re.sub(r'(?i)((?:serviceToken|passToken|ssecurity|access_token)["\']?\s*[:=]\s*)([^\s,;&]{6,})', r'\1******', text)
    return text


# F11: 统计仪表板 — 整合库统计+下载统计+系统状态
_app_start_time: float = 0.0  # 在 lifespan 中设置


def _is_token_invalid_cached() -> bool:
    """缓存检查 token 是否失效"""
    try:
        from app.miot.token_refresh import is_token_invalid
        return is_token_invalid()
    except Exception:
        return False


def _songs_with_index(filepaths: list[str]) -> list[dict]:
    """把 filepath 列表映射为带 `_idx`（音乐库全量索引）的歌曲字典列表"""
    by_path: dict[str, tuple[int, dict]] = {}
    for i, s in enumerate(_core.scanner.iter_songs()):
        by_path[s.get("filepath", "")] = (i, s)
    out = []
    for fp in filepaths:
        item = by_path.get(fp)
        if not item:
            continue
        idx, song = item
        song = dict(song)
        song["_idx"] = idx
        song["favorite"] = True
        out.append(song)
    return out


def _find_playlist_sync_index(source: str, pl_id: str) -> int:
    """M-11: 用 source+id 定位监听歌单，避免数组下标在列表变动后偏移"""
    playlists = config.get("playlist_sync", [])
    for i, pl in enumerate(playlists):
        if str(pl.get("source", "")) == source and str(pl.get("id", "")) == str(pl_id):
            return i
    return -1
