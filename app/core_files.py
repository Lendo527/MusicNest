"""本地文件操作：路径校验、删除歌曲/目录与标签重写

R6-A10：由 app/core.py 拆分而来，只做物理搬迁，逻辑未改动。
拆分模块统一通过 `_core.<name>` 晚绑定访问 core 提供的符号（函数/常量/可变全局），
使 `core.X = ...` 的 monkeypatch 与全局重绑定语义与拆分前一致。
"""

import asyncio
import contextlib
import logging
import os
from fastapi.responses import JSONResponse
from pathlib import Path
from typing import Optional

from app.config import config

logger = logging.getLogger("musicnest")

from app import core as _core  # noqa: E402  循环导入：只做运行期属性访问

__all__ = [
    "_fix_play_state_after_delete",
    "_AUDIO_EXTS",
    "_is_safe_path",
    "_has_audio_files",
    "_delete_song_by_filepath",
    "_remove_file_sync",
    "_batch_remove_files",
    "_rmdir_if_empty_sync",
    "_ANCILLARY_EXTS",
    "_cleanup_dir_after_index_delete",
    "_ALLOWED_AUDIO_EXTS",
    "_apply_metadata_sync",
]


async def _fix_play_state_after_delete(deleted_filepath: Optional[str] = None) -> None:
    """歌曲删除后修复 play_state（防止 current_index 指向已删除的歌曲）

    加 _play_lock 防止与语音指令/API 端点并发修改 play_state 竞态。
    """
    async with _core._play_lock:
        if _core.play_state.current_index is None:
            return
        if deleted_filepath:
            # 如果当前播放的歌曲正好是被删的那首，停止播放
            current = _core.play_state.current_song()
            if current and current.get("filepath") == deleted_filepath:
                _core.play_state.stop_playing()
                logger.info("[PlayState] 当前播放歌曲已被删除，已停止播放")
                return
        else:
            # 批量删除（歌手/专辑），检查当前歌曲是否还在扫描器中
            # 用 get_index_by_filepath 替代构建完整 filepath 集合，避免 O(n) 深拷贝
            current = _core.play_state.current_song()
            if current:
                filepath = current.get("filepath", "")
                if filepath and _core.scanner.get_index_by_filepath(filepath) is None:
                    _core.play_state.stop_playing()
                    logger.info("[PlayState] 当前播放歌曲已被批量删除，已停止播放")


_AUDIO_EXTS = {".mp3", ".flac", ".wav", ".ogg", ".m4a", ".wma", ".aac"}


def _is_safe_path(path: str) -> bool:
    """校验路径是否在音乐库目录下，防止误删系统文件

    使用 Path.is_relative_to() 替代字符串前缀匹配，
    避免 /music_evil 这类前缀攻击绕过校验。
    R6-B8: 支持多音乐根，路径落在任一配置根内即合法。
    """
    if not path:
        return False
    try:
        target = Path(path).resolve()
        roots = config.music_roots() or [config.get("music_path", "/music")]
        for root in roots:
            try:
                if target.is_relative_to(Path(root).resolve()):
                    return True
            except (ValueError, OSError):
                continue
        return False
    except Exception:
        return False


def _has_audio_files(dirpath: str) -> bool:
    """检查目录下是否还有音频文件（递归检查子目录）"""
    if not dirpath or not os.path.isdir(dirpath):
        return False
    for root, dirs, files in os.walk(dirpath):
        for fname in files:
            if os.path.splitext(fname)[1].lower() in _core._AUDIO_EXTS:
                return True
    return False


async def _delete_song_by_filepath(filepath: str) -> dict:
    """按 filepath 删除单首歌曲（删文件+歌词），如果歌手目录无音频则删歌手目录"""
    if not filepath:
        return JSONResponse({"code": 1, "msg": "缺少 filepath"}, status_code=400)
    # 安全校验：filepath 必须在音乐库目录下（防止路径遍历攻击）
    if not _core._is_safe_path(filepath):
        logger.error(f"[API] 拒绝删除不安全路径: {filepath}")
        return JSONResponse({"code": 1, "msg": "非法路径"}, status_code=400)
    # 按 filepath 直接取歌曲（get_songs(limit=5000)[idx] 在库超 5000 首时越界，
    # 且 idx 在下方多个 await 点之间可能失效指向别的歌）
    song = _core.scanner.get_song_by_filepath(filepath)
    if song is None:
        return JSONResponse({"code": 1, "msg": "歌曲不存在"}, status_code=404)
    artist_path = song.get("artist_path", "")
    lyrics_path = song.get("lyrics_path", "")
    try:
        # 删音频（NAS 上的删除是网络往返，放入线程避免阻塞事件循环）
        deleted_audio = await asyncio.to_thread(_core._remove_file_sync, filepath)
        # 删歌词（仅删除该歌曲对应的 .lrc，保留专辑封面图片）
        if lyrics_path and _core._is_safe_path(lyrics_path):
            await asyncio.to_thread(_core._remove_file_sync, lyrics_path)
        # 专辑目录若完全为空才删除空目录
        song_dir = os.path.dirname(filepath) if filepath else ""
        if song_dir and song_dir != artist_path:
            await asyncio.to_thread(_core._rmdir_if_empty_sync, song_dir)
        # 检查歌手目录是否还有音频（先校验路径安全性；os.walk 递归遍历放入线程）
        if artist_path and not _core._is_safe_path(artist_path):
            logger.error(f"[API] 拒绝删除不安全歌手路径: {artist_path}")
        elif artist_path and not await asyncio.to_thread(_core._has_audio_files, artist_path):
            import shutil
            await asyncio.to_thread(shutil.rmtree, artist_path, ignore_errors=True)
        if deleted_audio:
            # 按 filepath 删缓存条目（remove_song(idx) 的 idx 在 await 点之间可能失效）
            await asyncio.to_thread(_core.scanner.remove_by_filepath, filepath)
            # Q-4: 删除歌曲后同步清理封面缓存，避免残留在 /tmp 且路径被复用
            _core._invalidate_cover_cache(filepath)
            await _core._fix_play_state_after_delete(filepath)
        logger.info(f"[API] 删除歌曲成功: {filepath}")
        return {"code": 0, "msg": "删除成功"}
    except Exception as e:
        logger.error(f"[API] 删除歌曲失败: {e}", exc_info=True)
        return JSONResponse({"code": 1, "msg": f"删除失败: {e}"}, status_code=500)


def _remove_file_sync(path: str) -> bool:
    """同步删除文件（存在才删），异常向上抛"""
    if path and os.path.isfile(path):
        os.remove(path)
        return True
    return False


def _batch_remove_files(filepaths: list[str]) -> int:
    """同步批量删除文件（存在才删，单个失败跳过），返回实际删除数量"""
    deleted = 0
    for fp in filepaths:
        try:
            if fp and os.path.isfile(fp):
                os.remove(fp)
                deleted += 1
        except OSError:
            pass
    return deleted


def _rmdir_if_empty_sync(dirpath: str) -> None:
    """同步删除空目录（不存在或非空则跳过）"""
    try:
        if dirpath and os.path.isdir(dirpath) and not os.listdir(dirpath):
            os.rmdir(dirpath)
    except OSError:
        pass


_ANCILLARY_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".lrc", ".txt", ".id3done"}


def _cleanup_dir_after_index_delete(dirpath: str) -> None:
    """M-9: 删除索引内歌曲后清理目录，但不 rmtree 整个目录。

    只删除封面/歌词/ID3 标记等附属文件，并自底向上删除空目录；
    目录里未入索引的新文件（例如刚下载完成、尚未 scan_new 的歌）会被保留，
    避免"删旧歌连带删掉新下载"的数据丢失。
    """
    if not dirpath or not os.path.isdir(dirpath):
        return
    if _core._has_audio_files(dirpath):
        return
    for root, dirs, files in os.walk(dirpath, topdown=False):
        for fname in files:
            if os.path.splitext(fname)[1].lower() in _core._ANCILLARY_EXTS:
                with contextlib.suppress(OSError):
                    os.remove(os.path.join(root, fname))
        for dname in dirs:
            _core._rmdir_if_empty_sync(os.path.join(root, dname))
        _core._rmdir_if_empty_sync(root)


_ALLOWED_AUDIO_EXTS = {".mp3", ".flac", ".m4a", ".wav", ".ogg", ".ape", ".wma", ".aac"}


def _apply_metadata_sync(src: str, metadata: dict, cover_path: str = "") -> bool:
    """用 ffmpeg 重写标签（-c copy 不重编码），成功后原子替换原文件"""
    import subprocess
    src_path = Path(src)
    tmp_path = src_path.with_name(f"{src_path.stem}.__meta_tmp{src_path.suffix}")
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(src_path)]
    if cover_path:
        cmd += ["-i", cover_path]
    for key, value in metadata.items():
        if value:
            cmd += ["-metadata", f"{key}={value}"]
    cmd += ["-map", "0:a"]
    if cover_path:
        cmd += ["-map", "1:v", "-c:v", "mjpeg", "-disposition:v", "attached_pic"]
    cmd += ["-c:a", "copy", str(tmp_path)]
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=180)
        if result.returncode != 0 or not tmp_path.exists() or tmp_path.stat().st_size == 0:
            logger.warning("[Metadata] ffmpeg 写入标签失败: %s", result.stderr[-300:])
            with contextlib.suppress(OSError):
                tmp_path.unlink()
            return False
        os.replace(tmp_path, src_path)
        return True
    except Exception as e:
        logger.warning(f"[Metadata] 写入标签异常: {e}")
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        return False
