"""媒体缓存：转码缓存（ffmpeg）与封面缓存/默认封面

R6-A10：由 app/core.py 拆分而来，只做物理搬迁，逻辑未改动。
拆分模块统一通过 `_core.<name>` 晚绑定访问 core 提供的符号（函数/常量/可变全局），
使 `core.X = ...` 的 monkeypatch 与全局重绑定语义与拆分前一致。
"""

import asyncio
import contextlib
import hashlib
import logging
import os
import time
from fastapi.responses import FileResponse
from fastapi.responses import Response
from pathlib import Path

logger = logging.getLogger("musicnest")

from app import core as _core  # noqa: E402  循环导入：只做运行期属性访问

__all__ = [
    "TRANSCODE_CACHE_DIR",
    "TRANSCODE_CACHE_MAX_BYTES",
    "_transcode_locks",
    "_transcode_status",
    "_TRANSCODE_STATUS_MAX",
    "_cleanup_transcode_cache",
    "_cleanup_transcode_status_index",
    "_ensure_transcode_cached",
    "_last_cover_cleanup_at",
    "_COVER_CACHE_MAX_BYTES",
    "_COVER_CACHE_DIR",
    "_NOCOVER_TTL_SEC",
    "_COVER_CACHE_VERSION",
    "_purge_legacy_cover_markers",
    "_cover_cache_key",
    "_invalidate_cover_cache",
    "_cleanup_cover_cache",
    "STATIC_DIR",
    "_DEFAULT_COVER_PATH",
    "_default_cover_response",
    "_serve_cover_from_dir",
]


TRANSCODE_CACHE_DIR = Path("/data/musicnest_transcode")  # 持久化路径，避免容器重启丢失缓存


# 第二轮顺手修复：原注释吞掉了下面的赋值，导致清理函数走到这里时 NameError
TRANSCODE_CACHE_MAX_BYTES = 1024 * 1024 * 1024  # 1GB


_transcode_locks: dict[str, asyncio.Lock] = {}  # per-file 转码锁，防止并发转码同一文件


# 转码状态追踪: file_hash -> {"status": "transcoding"|"done"|"failed", "started_at": float, "completed_at": float, "filepath": str}
_transcode_status: dict[str, dict] = {}


# _transcode_status 的最大条目数，防止大曲库场景下无限增长（内存泄漏）
_TRANSCODE_STATUS_MAX = 500


async def _cleanup_transcode_cache() -> None:
    """清理转码缓存：总大小超过 1GB 时，按 mtime 升序删除最久未访问的文件。

    用 mtime 作为"最后访问时间"：缓存命中时 os.utime 更新 mtime，
    清理时按 mtime 升序（最老的先删）。
    """
    try:
        files = [(p, p.stat()) for p in _core.TRANSCODE_CACHE_DIR.glob("*.mp3") if p.is_file()]
        total = sum(st.st_size for _, st in files)
        if total <= _core.TRANSCODE_CACHE_MAX_BYTES:
            _core._cleanup_transcode_status_index()
            return
        # 按 mtime 升序（最久未访问的在前）
        files.sort(key=lambda x: x[1].st_mtime)
        removed = 0
        freed = 0
        for p, st in files:
            if total <= _core.TRANSCODE_CACHE_MAX_BYTES:
                break
            size = st.st_size
            with contextlib.suppress(FileNotFoundError):
                p.unlink()
            total -= size
            freed += size
            removed += 1
            # 同步清理 _transcode_status 索引（文件名格式 {file_hash}_v2.mp3）
            file_hash = p.stem.removesuffix("_v2")
            with contextlib.suppress(KeyError):
                _core._transcode_status.pop(file_hash, None)
            _core._transcode_locks.pop(file_hash, None)
        if removed:
            logger.info(f"[Transcode] 缓存清理: 删除 {removed} 个文件, 释放 {freed // 1024 // 1024}MB, 当前 {total // 1024 // 1024}MB")
        _core._cleanup_transcode_status_index()
    except Exception as e:
        logger.warning(f"[Transcode] 缓存清理失败: {e}")


def _cleanup_transcode_status_index() -> None:
    """清理 _transcode_status 中已完成/失败的旧条目，防止字典无限增长。

    仅保留最近 _TRANSCODE_STATUS_MAX 条已完成记录，正在转码中的条目不清理。
    """
    if len(_core._transcode_status) <= _core._TRANSCODE_STATUS_MAX:
        return
    # 分离正在转码的和已完成的
    done_items = [(k, v) for k, v in _core._transcode_status.items() if v.get("status") != "transcoding"]
    # 已完成条目按 completed_at 升序，删除最老的
    done_items.sort(key=lambda x: x[1].get("completed_at", 0))
    remove_count = len(_core._transcode_status) - _core._TRANSCODE_STATUS_MAX
    for k, _ in done_items[:remove_count]:
        _core._transcode_status.pop(k, None)
        _core._transcode_locks.pop(k, None)


async def _ensure_transcode_cached(filepath: str) -> None:
    """确保转码缓存就绪：若未缓存则预转码整个文件并等待完成。

    使用 per-file asyncio.Lock 确保同一文件只转码一次，
    多个协程（play前预热、HTTP请求）可以并发等待同一文件的转码完成。

    原子写入：ffmpeg 输出到 xxx.mp3.tmp，完成后 rename 到 xxx.mp3。
    这样 xxx.mp3 存在就意味着转码完成，不会读到不完整的文件。
    """
    file_hash = hashlib.md5(filepath.encode()).hexdigest()[:16]
    _core.TRANSCODE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    # 文件名含版本后缀 v2：v1 的缓存用错误ffmpeg参数（含封面图）生成，文件膨胀3倍
    # v2 加 -vn 跳过封面图，文件大小正确
    tmp_path = _core.TRANSCODE_CACHE_DIR / f"{file_hash}_v2.mp3"
    tmp_part = _core.TRANSCODE_CACHE_DIR / f"{file_hash}_v2.mp3.part"  # 转码中的临时文件

    # 快速路径：缓存命中（xxx.mp3 存在 = 转码完成，无需加锁）
    if os.path.isfile(tmp_path):
        with contextlib.suppress(OSError):
            os.utime(tmp_path, None)
        _core._transcode_status[file_hash] = {"status": "done", "filepath": filepath, "started_at": 0, "completed_at": os.path.getmtime(tmp_path)}
        logger.debug(f"[Transcode] 缓存命中: {tmp_path}")
        return

    # 加锁，确保同一文件只转码一次（其他协程等待）
    if file_hash not in _core._transcode_locks:
        _core._transcode_locks[file_hash] = asyncio.Lock()
    async with _core._transcode_locks[file_hash]:
        # 双重检查：可能其他协程已经转码完成
        if os.path.isfile(tmp_path):
            with contextlib.suppress(OSError):
                os.utime(tmp_path, None)
            _core._transcode_status[file_hash] = {"status": "done", "filepath": filepath, "started_at": 0, "completed_at": os.path.getmtime(tmp_path)}
            logger.debug(f"[Transcode] 缓存命中(锁内): {tmp_path}")
            return

        # 预转码整个文件并等待完成（写入 .part 文件，完成后 rename）
        logger.info(f"[Transcode] 预转码开始: {filepath}")
        _core._transcode_status[file_hash] = {"status": "transcoding", "filepath": filepath, "started_at": time.time(), "completed_at": 0}
        # 清理可能残留的 .part 文件
        with contextlib.suppress(FileNotFoundError):
            os.remove(tmp_part)
        # 先获取源文件时长（用于日志诊断和估算转码耗时）
        probe_proc = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", filepath,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        probe_stdout = b""
        try:
            probe_stdout, _ = await probe_proc.communicate()
        finally:
            if probe_proc.returncode is None:
                try:
                    probe_proc.kill()
                except ProcessLookupError:
                    pass
                await probe_proc.wait()
        src_duration = float(probe_stdout.decode().strip()) if probe_stdout.decode().strip() else 0
        if src_duration > 0:
            logger.info(f"[Transcode] 源文件时长: {src_duration:.1f}s, 预计 96k MP3 约 {int(src_duration * 96000 / 8)} 字节")
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-loglevel", "error", "-i", filepath,
            "-vn",  # 跳过视频流（FLAC封面图），否则封面图被编码进MP3导致文件膨胀3倍
            "-codec:a", "libmp3lame", "-b:a", "96k",
            "-ar", "44100", "-ac", "2",
            "-f", "mp3", str(tmp_part),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await proc.communicate()
        finally:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()
        if proc.returncode != 0:
            stderr_text = stderr.decode("utf-8", errors="replace")[-800:] if stderr else ""
            logger.warning(f"[Transcode] 预转码失败 code={proc.returncode} stderr={stderr_text}")
            with contextlib.suppress(FileNotFoundError):
                os.remove(tmp_part)
            prev = _core._transcode_status.get(file_hash, {})
            _core._transcode_status[file_hash] = {"status": "failed", "filepath": filepath, "started_at": prev.get("started_at", 0), "completed_at": time.time()}
            # R6-C2: 转码失败事件（前端/HA 可提示"这首歌放不了"）
            try:
                from app.events import emit
                emit("transcode_failed", filepath=filepath, code=proc.returncode,
                     error=stderr_text[:120])
            except Exception:
                pass
            return
        # 原子 rename：.part → .mp3（rename 后 xxx.mp3 才存在，保证读到的是完整文件）
        os.replace(tmp_part, tmp_path)
        actual_size = os.path.getsize(tmp_path)
        actual_br = int(actual_size * 8 / src_duration) if src_duration > 0 else 0
        logger.info(f"[Transcode] 预转码完成: {tmp_path} size={actual_size} duration={src_duration:.1f}s bitrate={actual_br}bps")
        if src_duration > 0 and actual_br > 120000:  # 实际比特率远超 96k
            logger.warning(f"[Transcode] ⚠️ 实际比特率 {actual_br}bps 远超目标 96000bps，检查 ffmpeg 参数")
        prev = _core._transcode_status.get(file_hash, {})
        _core._transcode_status[file_hash] = {"status": "done", "filepath": filepath, "started_at": prev.get("started_at", 0), "completed_at": time.time()}
        # 写入新缓存后清理超额（fire-and-forget）
        _core._create_background_task(_core._cleanup_transcode_cache(), "cleanup_transcode")


# 封面缓存清理节流时间戳（清理需 glob+stat 全部缓存文件，放线程执行并限频）
_last_cover_cleanup_at: float = 0.0


# 第二轮顺手修复：该常量此前只有引用没有定义（NameError 隐患）
_COVER_CACHE_MAX_BYTES = 512 * 1024 * 1024  # 512MB


# Q-4: 封面缓存目录与无效标记的过期时间（无封面曲目不再永久短路）
_COVER_CACHE_DIR = Path("/tmp/musicnest_cover")


_NOCOVER_TTL_SEC = 7 * 24 * 3600


# R5-07: 缓存签名版本。旧版本写入的 .meta 没有版本前缀，且对应 .nocover
# 是"ffmpeg 因 .part 扩展名失败"造成的误判；升级后必须整体丢弃一次。
_COVER_CACHE_VERSION = "v2"


def _purge_legacy_cover_markers(cache_dir: Path = None) -> int:
    """R5-07: 启动时清理旧版本留下的 .nocover/.meta（避免修复后仍 7 天不出图）

    只删除"签名不带当前版本前缀"的标记；jpg 缓存保留，命中后会重新校验签名。
    返回清理的标记数量。
    """
    directory = cache_dir or _core._COVER_CACHE_DIR
    if not directory.exists():
        return 0
    removed = 0
    prefix = f"{_core._COVER_CACHE_VERSION}:"
    try:
        for meta in directory.glob("*.meta"):
            try:
                fresh = meta.read_text(encoding="utf-8").strip().startswith(prefix)
            except OSError:
                fresh = False
            if fresh:
                continue
            with contextlib.suppress(OSError):
                meta.unlink(missing_ok=True)
            with contextlib.suppress(OSError):
                meta.with_suffix(".nocover").unlink(missing_ok=True)
            removed += 1
    except Exception:
        return removed
    if removed:
        logger.info(f"[Cover] 已清理 {removed} 条旧版本封面标记（升级后重建）")
    return removed


def _cover_cache_key(filepath: str) -> str:
    """封面缓存键：路径哈希（mtime/size 记录在同名 .meta，用于失效判断）"""
    return hashlib.md5((filepath or "").encode()).hexdigest()


def _invalidate_cover_cache(filepath: str) -> None:
    """Q-4: 删除某首歌的封面缓存（元数据写入/删除/重下后调用）

    缓存键是路径哈希，因此同名路径重下、内嵌封面更新后必须显式失效，
    否则会一直返回旧图或默认图。
    """
    key = _core._cover_cache_key(filepath)
    for suffix in (".jpg", ".nocover", ".meta"):
        with contextlib.suppress(OSError):
            (_core._COVER_CACHE_DIR / f"{key}{suffix}").unlink(missing_ok=True)


def _cleanup_cover_cache(cache_dir: Path) -> None:
    """清理封面缓存目录：总大小超过上限时按 mtime 升序删除最老的 jpg，
    并清理过期的 .nocover/.meta（Q-4：无封面标记不再无限增长）。"""
    try:
        now = time.time()
        files = [(p, p.stat()) for p in cache_dir.glob("*.jpg") if p.is_file()]
        total = sum(st.st_size for _, st in files)
        if total > _core._COVER_CACHE_MAX_BYTES:
            files.sort(key=lambda x: x[1].st_mtime)
            for p, st in files:
                if total <= _core._COVER_CACHE_MAX_BYTES:
                    break
                size = st.st_size
                with contextlib.suppress(FileNotFoundError):
                    p.unlink()
                total -= size
        # Q-4: .nocover 没有大小，按时间过期回收（每首无封面歌一个，长期会积累）
        for p in cache_dir.glob("*.nocover"):
            with contextlib.suppress(OSError):
                if now - p.stat().st_mtime > _core._NOCOVER_TTL_SEC:
                    p.unlink()
                    with contextlib.suppress(OSError):
                        p.with_suffix(".meta").unlink(missing_ok=True)
        # R5-01: 兜底清理异常退出遗留的临时文件（60s 前的 .jpg.part）
        for p in cache_dir.glob("*.jpg.part"):
            with contextlib.suppress(OSError):
                if now - p.stat().st_mtime > 60:
                    p.unlink()
    except Exception:
        pass


# N-1: 静态资源目录统一由 core 提供，禁止各 router 自行拼 __file__（拆分后会指向 app/routers/static）
STATIC_DIR = Path(__file__).parent / "static"


_DEFAULT_COVER_PATH = STATIC_DIR / "vinyl.svg"


def _default_cover_response() -> Response:
    """N-1/R3-05: 默认封面（无封面时统一返回 vinyl.svg）

    Q-4: 不再允许浏览器长缓存一天——补齐/替换封面后默认图必须能及时失效。
    """
    if _core._DEFAULT_COVER_PATH.is_file():
        return FileResponse(
            str(_core._DEFAULT_COVER_PATH),
            media_type="image/svg+xml",
            headers={"Cache-Control": "no-cache"},
        )
    return Response(status_code=404, headers={"Cache-Control": "no-store"})


def _serve_cover_from_dir(directory: Path) -> Response:
    """从目录查找 cover 图片并返回"""
    if not directory.exists() or not directory.is_dir():
        return _core._default_cover_response()
    for ext in (".jpg", ".jpeg", ".png", ".webp"):
        cover_path = directory / f"cover{ext}"
        if cover_path.exists():
            media_type_map = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}
            return FileResponse(str(cover_path), media_type=media_type_map.get(ext, "image/jpeg"))
    # No cover found, return default
    return _core._default_cover_response()
