"""后台下载消费者 - asyncio 事件循环"""

import asyncio
import contextlib
import json
import logging
import os
import re
import signal
import time
from pathlib import Path
from typing import Optional
from urllib.parse import quote, urlsplit

import httpx

from app.download.tracker import (
    get_waiting_tasks,
    update_task_status,
    update_task_format,
    update_task_progress,
    add_task,
    reset_stale_loading_tasks,
    record_sync,
    mark_loading,
)
from app.search.kuwo import search as kuwo_search
from app.search.netease import get_download_url as netease_download_url

logger = logging.getLogger("musicnest.download")


def _parse_wanted_format(format_type: str) -> tuple[str, int | None]:
    """R3-06: 把任务格式解析成 (容器类型, 目标码率)

    支持 flac/ape/mp3 以及 320k/192k/128k（mp3 码率档位）。
    """
    ft = (format_type or "").strip().lower()
    if ft in ("320k", "192k", "128k"):
        try:
            return "mp3", int(ft[:-1])
        except ValueError:
            return "mp3", None
    if ft in ("flac", "ape", "mp3"):
        return ft, None
    return "flac", None


def _cleanup_orphaned_part_files(music_path: str) -> int:
    """启动时清理残留的 .part 文件（崩溃/中断的下载残留）

    .part 文件只在下载成功后原子重命名为目标文件，崩溃/SIGKILL/容器重启
    会留下永久残留的 .part 文件占用磁盘。本函数在 worker 启动时扫描清理。

    Returns:
        清理的文件数量
    """
    count = 0
    try:
        for root, _dirs, files in os.walk(music_path):
            for name in files:
                if name.endswith(".part"):
                    try:
                        os.remove(os.path.join(root, name))
                        count += 1
                    except Exception:
                        pass
    except Exception as e:
        logger.warning(f"[Download] 清理 .part 文件异常: {e}")
    if count > 0:
        logger.info(f"[Download] 启动时清理 {count} 个残留 .part 文件")
    return count


async def _record_sync_if_needed(task_id: str) -> None:
    """歌单同步任务下载成功后记录同步，避免失败歌曲被永久跳过

    task_id 格式: {source}_sync_{pl_id}_{track.id}
    非同步任务（task_id 不含 _sync_）忽略。
    """
    if "_sync_" not in task_id:
        return
    try:
        # 解析 task_id: {source}_sync_{pl_id}_{track.id}
        # source 可能含下划线（如 netease），用 _sync_ 分割
        parts = task_id.split("_sync_", 1)
        if len(parts) != 2:
            return
        source = parts[0]
        remainder = parts[1]
        # remainder = {pl_id}_{track.id}，pl_id 和 track.id 都可能含下划线
        # 用第一个下划线分割：pl_id 是纯数字
        idx = remainder.find("_")
        if idx <= 0:
            return
        pl_id = remainder[:idx]
        track_id = remainder[idx + 1:]
        await record_sync(source, pl_id, track_id)
    except Exception as e:
        logger.debug("[Download] record_sync_if_needed 解析失败: task_id=%s error=%s", task_id, e)

RUNNING = False

# R6-B6: 备份恢复期间暂停派发新任务（已运行的任务自然结束），避免恢复过程中 DB 被写入
PAUSED = False


def set_paused(value: bool) -> None:
    """R6-B6: 暂停/恢复下载派发（备份恢复用；不中断已在下载的任务）"""
    global PAUSED
    PAUSED = bool(value)
    logger.info("[Download] Worker %s", "已暂停" if PAUSED else "已恢复")


# 并发下载上限（semaphore 真正限流，DB 查询 limit 放大以避免饿死后排任务）
MAX_CONCURRENT = 2

# 扫描器增量更新回调（由 main.py 注入，避免循环导入）
_scan_new_callback = None

# 外部 MusicScanner 引用（由 main.py 注入，避免 worker 内部另建实例导致缓存不同步）
_external_scanner = None

# 文件名/目录名非法字符（Windows + Linux 通用）
# Windows: \ / : * ? " < > |
# 额外去除前导/尾随空格和点（Windows 不允许）
_INVALID_FILENAME_CHARS = re.compile(r'[\\/:*?"<>|]')

# 按目标文件路径的互斥锁：同一首歌可能从多个歌单入队、或手动下载与歌单同步
# 同时发生（task_id 不同但 track_path 相同），不加锁时两个协程会同时以
# "wb"/"ab" 打开同一 .part 文件互相截断，断点续传也会发出错误的 Range 请求
_path_locks: dict[str, asyncio.Lock] = {}
_PATH_LOCKS_MAX = 200


def _get_path_lock(path: str) -> asyncio.Lock:
    """获取目标路径的互斥锁（超上限时只淘汰未被持有的锁，避免破坏互斥）"""
    lock = _path_locks.get(path)
    if lock is None:
        lock = asyncio.Lock()
        _path_locks[path] = lock
        if len(_path_locks) > _PATH_LOCKS_MAX:
            for k in list(_path_locks.keys()):
                if k != path and not _path_locks[k].locked():
                    _path_locks.pop(k)
                    break
    return lock


def _sanitize_filename(name: str, max_len: int = 200) -> str:
    """清理文件名/目录名中的非法字符，防止路径越界和创建失败

    Args:
        name: 原始名称（歌名/歌手/专辑）
        max_len: 最大长度（防止文件名过长）

    Returns:
        清理后的安全名称，永远非空（空时返回 'Unknown'）
    """
    if not name:
        return "Unknown"
    # 替换非法字符为下划线
    cleaned = _INVALID_FILENAME_CHARS.sub("_", name)
    # 去除前导/尾随空格和点（Windows 不允许）
    cleaned = cleaned.strip(" .")
    # 折叠连续空格
    cleaned = re.sub(r"\s+", " ", cleaned)
    # 限制长度（按字符数）
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip(" .")
    return cleaned or "Unknown"


def set_scan_callback(cb) -> None:
    """注入扫描器增量更新回调"""
    global _scan_new_callback
    _scan_new_callback = cb


def set_scanner_ref(scanner) -> None:
    """注入外部 MusicScanner 引用，避免 worker 内部另建实例导致缓存不同步"""
    global _external_scanner
    _external_scanner = scanner


def _min_size_for_format(fmt: str) -> int:
    """根据音频格式返回最小文件大小阈值（字节）

    用于判断已存在文件是否为完整下载（过小的文件视为损坏/不完整）。
    """
    if fmt == "flac":
        return 1024 * 1024  # 1MB（R4-02：音质达标判定，短于 1MB 的 flac 视为不完整）
    if fmt == "320k":
        return 800 * 1024  # 800KB
    if fmt == "192k":
        return 500 * 1024  # 500KB
    if fmt == "128k":
        return 300 * 1024  # 300KB
    if fmt == "mp3":
        return 30 * 1024   # 30KB
    return 10 * 1024       # 10KB


async def _probe_audio(path: Path) -> tuple[str, int]:
    """R4-02: 读取现有音频的编码格式与码率（kbps），失败返回 ("", 0)"""
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error", "-select_streams", "a:0",
            "-show_entries", "stream=codec_name,bit_rate:format=duration",
            "-of", "json", str(path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=8)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()
            return "", 0
        if proc.returncode != 0 or not stdout:
            return "", 0
        info = json.loads(stdout.decode("utf-8", errors="replace") or "{}")
        streams = info.get("streams") or []
        if not streams:
            return "", 0
        codec = str(streams[0].get("codec_name") or "").lower()
        try:
            bitrate = int(streams[0].get("bit_rate") or 0) // 1000
        except (TypeError, ValueError):
            bitrate = 0
        if bitrate <= 0:
            # 部分容器不返回流码率，用文件大小/时长粗估
            try:
                duration = float(info.get("format", {}).get("duration") or 0)
            except (TypeError, ValueError):
                duration = 0
            if duration > 0:
                bitrate = int(path.stat().st_size * 8 / duration / 1000)
        return codec, bitrate
    except Exception:
        return "", 0


async def _quality_satisfied(path: Path, format_type: str) -> bool:
    """R4-02: 已存在文件是否已满足目标音质

    旧实现只看文件大小 + .id3done，选 320K 时会直接跳过 128K 旧文件并标 success，
    用户以为升级成功但拿到的是旧音质。
    """
    want_type, want_br = _parse_wanted_format(format_type)
    codec, bitrate = await _probe_audio(path)
    if not codec:
        return False
    if want_type == "flac":
        return codec in ("flac", "ape", "wav", "alac")
    if want_type == "mp3":
        if codec != "mp3":
            return False
        if want_br:
            # 留 15% 容差（VBR 文件实际码率会低于标称值）
            return bitrate >= int(want_br * 0.85)
        return True
    if want_type == "ape":
        return codec == "ape"
    return False


# ---------- 下载 URL 安全校验（SSRF 防护）----------
# cover_url / download_url 由前端或第三方网关直传，若不校验，
# 任意 LAN 用户可传 http://127.0.0.1:PORT/ 或 http://169.254.169.254/
# 让服务端发起请求并把响应落盘（盲 SSRF）。
_ALLOWED_DOWNLOAD_HOSTS = (
    "kuwo.cn", "kuwo.com", "kwcdn.kuwo.cn", "sycdn.kuwo.cn",
    "music.163.com", "163.com", "126.net", "127.net",
    "qq.com", "gtimg.cn", "kugou.com",
)
_PRIVATE_HOST_PREFIXES = (
    "127.", "10.", "192.168.", "169.254.", "0.", "localhost",
)
_PRIVATE_HOST_PREFIX17 = ("172.16.", "172.17.", "172.18.", "172.19.",
                          "172.20.", "172.21.", "172.22.", "172.23.",
                          "172.24.", "172.25.", "172.26.", "172.27.",
                          "172.28.", "172.29.", "172.30.", "172.31.")


def is_safe_download_url(url: str) -> bool:
    """仅允许 http/https 且 host 属于已知音乐 CDN 域名，拒绝内网地址。"""
    if not url or not isinstance(url, str):
        return False
    try:
        u = urlsplit(url.strip())
    except Exception:
        return False
    if u.scheme not in ("http", "https"):
        return False
    host = (u.hostname or "").lower()
    if not host:
        return False
    if host in ("[::1]", "::1") or host.startswith(_PRIVATE_HOST_PREFIXES):
        return False
    if host.startswith(_PRIVATE_HOST_PREFIX17):
        return False
    return any(host == h or host.endswith("." + h) for h in _ALLOWED_DOWNLOAD_HOSTS)


async def _validate_download_request_hook(request: httpx.Request) -> None:
    """H-4: 下载客户端逐跳域名校验（含 3xx 重定向），与 /api/music/proxy 保持一致"""
    if not is_safe_download_url(str(request.url)):
        raise httpx.RequestError(f"下载目标域名不在白名单: {request.url.host}")


async def _download_file(url: str, dest: Path, task_id: str = "", timeout: float = 120.0) -> bool:
    """下载文件到目标路径，含进度日志

    采用原子写入：先下载到 `.part` 临时文件，成功后 os.replace 原子重命名，
    避免下载中断时残留半成品文件被误判为已下载。

    B6: 分阶段超时（connect=10s, read=60s），避免大文件总超时失败。
    O5: 支持 HTTP Range 断点续传，大文件失败后可从已下载位置继续。
    H-4: 逐跳校验重定向目标域名，防止白名单 CDN 上的开放重定向变成 SSRF。
    P1-6: 每秒写回 downloaded_bytes/total_bytes，供前端显示进度。
    """
    dest_part = dest.with_suffix(dest.suffix + ".part")
    if not is_safe_download_url(url):
        logger.warning("[Download] 拒绝不安全下载 URL（SSRF 防护）: %s", (url or "")[:120])
        return False
    try:
        headers = {
            "User-Agent": "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36",
            "Referer": "http://www.kuwo.cn/",
        }
        # O5: 断点续传 — 检查已下载的 .part 文件大小，发送 Range 请求
        existing_size = 0
        if dest_part.exists():
            try:
                existing_size = dest_part.stat().st_size
                if existing_size > 0:
                    headers["Range"] = f"bytes={existing_size}-"
                    logger.info("[Download] 断点续传: %s 已有 %d 字节", task_id[:8] if task_id else "?", existing_size)
            except Exception:
                pass

        # B6: 分阶段超时，connect 短但 read 长以支持大文件
        req_timeout = httpx.Timeout(connect=10.0, read=60.0, write=10.0, pool=10.0)
        async with httpx.AsyncClient(
            timeout=req_timeout,
            follow_redirects=True,
            headers=headers,
            event_hooks={"request": [_validate_download_request_hook]},
        ) as client:
            async with client.stream("GET", url) as resp:
                # 206 Partial Content 表示服务器支持续传，200 表示从头开始
                if resp.status_code not in (200, 206):
                    resp.raise_for_status()
                dest.parent.mkdir(parents=True, exist_ok=True)
                total = int(resp.headers.get("content-length", 0))
                if resp.status_code == 206:
                    # 续传：total 是剩余大小，实际总量需加上已下载的
                    total += existing_size
                elif existing_size > 0:
                    # L-10: 服务端忽略 Range 返回 200，必须从头覆盖写，进度也不能叠加旧字节
                    logger.info("[Download] 服务端忽略 Range，重新完整下载: %s", task_id[:8] if task_id else "?")
                    existing_size = 0
                downloaded = existing_size
                last_log_pct = -1
                last_progress_at = 0.0
                # 批量缓冲写入：累积到 256KB 后通过 asyncio.to_thread 写入，
                # 避免每个 chunk 同步 write 阻塞事件循环（FLAC 30MB×470次 write 累积阻塞明显）
                write_buffer = bytearray()
                _WRITE_FLUSH = 256 * 1024
                # 心跳：每 60 秒刷新任务 updated_at，防止大文件慢速下载超过
                # reset_stale_loading_tasks 的 60 分钟阈值被误判为卡死任务
                # 重置回 waiting（会导致同一任务被并发执行两次）
                last_heartbeat = time.monotonic()
                # 续传时用 "ab" 追加，全新下载用 "wb"
                mode = "ab" if resp.status_code == 206 and existing_size > 0 else "wb"
                with open(dest_part, mode) as f:
                    async for chunk in resp.aiter_bytes():
                        write_buffer.extend(chunk)
                        downloaded += len(chunk)
                        if len(write_buffer) >= _WRITE_FLUSH:
                            await asyncio.to_thread(f.write, bytes(write_buffer))
                            write_buffer.clear()
                        now_mono = time.monotonic()
                        if task_id and now_mono - last_heartbeat >= 60.0:
                            last_heartbeat = now_mono
                            try:
                                await update_task_status(task_id, "loading")
                            except Exception:
                                pass
                        # P1-6: 每秒写回进度（限频，避免每个 chunk 都写 SQLite）
                        if task_id and now_mono - last_progress_at >= 1.0:
                            last_progress_at = now_mono
                            try:
                                await update_task_progress(task_id, downloaded, total)
                            except Exception:
                                pass
                        if total > 0:
                            pct = int(downloaded * 100 / total)
                            if pct >= last_log_pct + 10:
                                logger.info("[Download] 下载进度: %s - %d%% (%d/%d KB)", task_id[:8] if task_id else "?", pct, downloaded // 1024, total // 1024)
                                last_log_pct = pct
                    # 写入剩余缓冲
                    if write_buffer:
                        await asyncio.to_thread(f.write, bytes(write_buffer))
                # 下载完成，原子重命名到目标路径
                os.replace(dest_part, dest)
                if task_id:
                    try:
                        await update_task_progress(task_id, downloaded, total or downloaded)
                    except Exception:
                        pass
                return True
    except Exception as e:
        logger.warning(f"[Download] 下载文件失败: {url[:80]}... err={e}")
        # 不清理 .part 文件，保留以支持断点续传（O5）
        return False


async def _download_cover(cover_url: str, artist_dir: Path, album_dir: Path) -> bool:
    """下载封面图片到专辑目录，同时存一份到歌手目录作为歌手图

    两处下载相互独立，用 asyncio.gather 并行执行以减少等待时间。
    """
    if not cover_url:
        return False
    cover_path = album_dir / "cover.jpg"
    artist_img_path = artist_dir / "artist.jpg"
    # 构造并行下载任务列表（仅下载尚不存在的文件）
    tasks = []
    if not cover_path.exists():
        tasks.append(_download_file(cover_url, cover_path))
    if not artist_img_path.exists():
        tasks.append(_download_file(cover_url, artist_img_path))
    if not tasks:
        return True
    results = await asyncio.gather(*tasks)
    ok = all(results)
    if not ok:
        # 区分失败位置便于排查
        if not cover_path.exists():
            logger.warning(f"[Cover] 专辑封面下载失败: {cover_url[:80]}")
        if not artist_img_path.exists() and tasks:
            logger.warning(f"[Cover] 歌手头像下载失败: {cover_url[:80]}")
    return ok


async def _fetch_lyrics(source: str, music_id: str, title: str, artist: str) -> Optional[str]:
    """获取歌词（R5-A3: 优先走 Provider 扩展接口，未注册时回退旧路径）

    迁移后下载器不再直接依赖具体音源模块；新音源实现 get_lyrics 即可接入。
    """
    try:
        from app.search import get_provider
        provider = get_provider(source)
        if provider is not None:
            lrc = await provider.get_lyrics(music_id)
            if lrc:
                logger.info(f"[Lyrics] {source} 歌词已获取: {title} ({len(lrc)} 字符)")
            return lrc or None
    except Exception as e:
        logger.warning(f"[Lyrics] Provider 获取歌词失败，回退旧路径: {e}")
    # ===== 兼容回退：插件未注册该源时保持旧行为 =====
    if source == "kuwo":
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                # R5-13: music_id 来自请求体，拼 URL 前编码
                lrc_url = f"http://m.kuwo.cn/newh5/singles/songinfoandlrc?musicId={quote(str(music_id), safe='')}"
                resp = await client.get(lrc_url)
                data = resp.json()
                if data.get("status") == 200:
                    lrclist = data.get("data", {}).get("lrclist", [])
                    if lrclist:
                        # R6-03(优化): 酷我 time 是纯秒数，归一化为标准 LRC 时间标签
                        from app.music.lyrics import format_lrc_timestamp
                        lines = []
                        for item in lrclist:
                            txt = item.get("lineLyric", "")
                            if txt:
                                lines.append(f"{format_lrc_timestamp(item.get('time', 0))}{txt}")
                        return "\n".join(lines)
        except Exception as e:
            logger.warning(f"[Lyrics] 获取酷我歌词失败: {e}")
    elif source == "netease":
        try:
            from app.search.netease import get_lyrics as netease_lyrics
            from app.config import config
            cookie = config.get("netease_cookie", "") or config.get("netease", {}).get("cookie", "")
            lrc = await netease_lyrics(music_id, cookie=cookie)
            if lrc:
                logger.info(f"[Lyrics] 网易云歌词已获取: {title} ({len(lrc)} 字符)")
            return lrc or None
        except Exception as e:
            logger.warning(f"[Lyrics] 获取网易云歌词失败: {e}")
    return None


async def _write_id3_tags(track_path: Path, title: str, artist: str, album: str, cover_path: Optional[Path] = None) -> bool:
    """用 ffmpeg 写入音频元数据（标题、歌手、专辑、嵌入封面图）

    Returns:
        True 表示写入成功
    """
    try:
        cmd = ["ffmpeg", "-y", "-i", str(track_path)]
        if cover_path and cover_path.exists():
            cmd += ["-i", str(cover_path)]
            cmd += ["-map", "0:a", "-map", "1:v"]
            cmd += ["-disposition:v", "attached_pic"]
        cmd += ["-metadata", f"title={title}"]
        cmd += ["-metadata", f"artist={artist}"]
        cmd += ["-metadata", f"album={album}"]
        cmd += ["-c:a", "copy"]
        if cover_path and cover_path.exists():
            cmd += ["-c:v", "mjpeg"]
        # R5-01(优化): 临时文件必须保留音频扩展名——ffmpeg 靠后缀/容器推断 muxer，
        # 旧实现用 ".mp3.tmp"，ffmpeg 7 直接报 "Unable to choose an output format"。
        tmp_path = str(track_path.with_name(f"{track_path.stem}.__id3tmp{track_path.suffix}"))
        muxer = {".mp3": "mp3", ".flac": "flac", ".wav": "wav", ".ape": "ape"}.get(
            track_path.suffix.lower()
        )
        if muxer:
            cmd += ["-f", muxer]
        cmd += [tmp_path]

        # start_new_session=True 让子进程成为新进程组组长，便于 killpg 杀掉整个进程组
        # B7: Windows 不支持 start_new_session 和 killpg，用跨平台方式处理
        is_windows = os.name == 'nt'
        kwargs = {}
        if not is_windows:
            kwargs['start_new_session'] = True
        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **kwargs,
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=30)
        except asyncio.TimeoutError:
            # 优先优雅终止：POSIX 用 killpg，Windows 直接 terminate
            if not is_windows:
                try:
                    os.killpg(os.getpgid(process.pid), signal.SIGTERM)
                except (ProcessLookupError, PermissionError):
                    pass
                except Exception:
                    pass
            else:
                try:
                    process.terminate()
                except Exception:
                    pass
            try:
                await asyncio.wait_for(process.wait(), timeout=2)
            except asyncio.TimeoutError:
                # 2 秒后仍未退出，强杀
                if not is_windows:
                    try:
                        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        pass
                    except Exception:
                        pass
                else:
                    try:
                        process.kill()
                    except Exception:
                        pass
                await process.wait()
            logger.warning(f"[ID3] ffmpeg 超时: title={title}, artist={artist}")
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass
            return False

        if process.returncode == 0:
            os.replace(tmp_path, str(track_path))
            logger.info(f"[ID3] 标签写入成功: title={title}, artist={artist}, album={album}")
            return True
        else:
            stderr_text = stderr.decode(errors="replace") if stderr else ""
            logger.warning(f"[ID3] ffmpeg 写入失败: {stderr_text[:200]}")
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass
            return False
    except Exception as e:
        logger.warning(f"[ID3] 标签写入异常: {e}")
        return False


async def _process_task(task) -> bool:
    """处理单个下载任务（sqmusic 风格三步式）"""
    task_id = task.task_id
    source = task.source
    music_id = task.music_id
    title = task.title or "未知歌曲"
    artist = task.artist or "未知歌手"
    album = task.album or "未知专辑"
    cover_url = task.cover_url or ""
    format_type = task.format_type or "flac"

    logger.info(f"[Download] 开始处理: {task_id} {title} - {artist} [{source}]")

    # N-8: 条件置 loading（waiting→loading）——若任务在取出后被用户取消，
    # 这里不会把它复活，直接跳过
    try:
        claimed = await mark_loading(task_id)
        if not claimed:
            logger.info(f"[Download] 任务状态已变化（可能已取消），跳过: {task_id}")
            return False
    except Exception as e:
        logger.error(f"[Download] 标记 loading 失败，跳过该任务: {task_id} error={e}")
        return False

    try:
        # ==== 第一步：获取歌曲详情（含封面、专辑ID、歌手ID）====
        download_url = None
        resolved_cover = cover_url
        resolved_artist = artist
        resolved_album = album

        if source == "kuwo":
            from app.search.kuwo import query_song_by_id, _get_music_formats

            # R6-12: music_id 是主键——有 ID 就以 ID 为准，标题只用于无 ID 的老调用
            music_id = str(music_id or "").strip()
            matched = None
            if music_id:
                matched = await query_song_by_id(f"kuwo_{music_id}")
                if not matched:
                    # 回退搜索时只按 ID 匹配，绝不接受"标题恰好相同"的其它歌曲
                    results = await kuwo_search(title, limit=10) if title else []
                    for r in results:
                        if r.id.replace("kuwo_", "") == music_id:
                            matched = r
                            break
                if not matched:
                    await update_task_status(
                        task_id, "error",
                        error_msg="歌曲 ID 解析失败，可稍后重试或重新搜索下载",
                    )
                    return False
            else:
                # 无 ID（旧脚本/手工任务）才退回标题精确匹配
                results = await kuwo_search(title, limit=5)
                norm_title = re.sub(r'\s+', '', title)
                for r in results:
                    if re.sub(r'\s+', '', r.title) == norm_title:
                        matched = r
                        break
                if not matched:
                    await update_task_status(task_id, "error", error_msg="未找到匹配歌曲")
                    return False

            if not resolved_cover and matched.cover:
                resolved_cover = matched.cover
            if not resolved_artist or resolved_artist == "未知歌手":
                resolved_artist = matched.artist
            if not resolved_album or resolved_album == "未知专辑":
                resolved_album = matched.album

            # 获取格式 URL（nMinfo 不包含 URL，需单独拉）
            fmt_list = await _get_music_formats(matched.id.replace("kuwo_", ""))
            want_type, want_br = _parse_wanted_format(format_type)
            for fmt in fmt_list:
                if fmt.type != want_type or not fmt.url:
                    continue
                if want_br is not None and int(fmt.bitrate or 0) != want_br:
                    continue
                download_url = fmt.url
                break
            # R3-06: 指定码率不可用时退到同容器类型的其它码率，并明确记录降级
            if not download_url:
                for fmt in fmt_list:
                    if fmt.url and fmt.type == want_type:
                        download_url = fmt.url
                        format_type = fmt.type
                        try:
                            await update_task_format(task_id, format_type)
                        except Exception as e:
                            logger.debug(f"[Download] 更新任务格式失败: {e}")
                        logger.info(
                            f"[Download] {task_id} 指定音质不可用，降级到 {fmt.name} ({fmt.type})"
                        )
                        break
            # 最后兜底：任意可用格式
            if not download_url:
                for fmt in fmt_list:
                    if fmt.url:
                        download_url = fmt.url
                        format_type = fmt.type
                        # B12: 持久化降级格式，避免重试时再次尝试原始格式
                        try:
                            await update_task_format(task_id, format_type)
                        except Exception as e:
                            logger.debug(f"[Download] 更新任务格式失败: {e}")
                        logger.info(f"[Download] {task_id} 指定格式不可用，降级到 {fmt.type} ({fmt.name})")
                        break

        elif source == "netease":
            from app.search.netease import get_song_detail as netease_song_detail
            from app.config import config

            # 网易云需要 cookie 才能获取 FLAC/Hi-Res 下载链接
            netease_cookie = config.get("netease_cookie", "") or config.get("netease", {}).get("cookie", "")

            # 先拿歌曲详情（含封面）
            detail = await netease_song_detail(music_id)
            if detail:
                if not resolved_cover and detail.cover:
                    resolved_cover = detail.cover
                if not resolved_artist or resolved_artist == "未知歌手":
                    resolved_artist = detail.artist
                if not resolved_album or resolved_album == "未知专辑":
                    resolved_album = detail.album

            # 获取下载链接（需传 cookie 才能拿到高品质）
            # R3-06: 按用户选择的音质决定码率，FLAC 不可用时才降级 mp3 320k
            _want_type, _want_br = _parse_wanted_format(format_type)
            if format_type in ("320k", "192k", "128k"):
                br = _want_br or 320000
            else:
                br = {"flac": 999000, "mp3": 320000}.get(format_type, 320000)
            download_url = await netease_download_url(music_id, br=br, cookie=netease_cookie)
            if not download_url and format_type != "mp3":
                # FLAC 不可用时降级到 MP3 320k，同步更新 format_type 确保扩展名正确
                download_url = await netease_download_url(music_id, br=320000, cookie=netease_cookie)
                if download_url:
                    format_type = "mp3"
                    # B12: 持久化降级格式
                    try:
                        await update_task_format(task_id, format_type)
                    except Exception as e:
                        logger.debug(f"[Download] 更新任务格式失败: {e}")
                    logger.info(f"[Download] {task_id} FLAC 不可用，降级到 mp3 320k")

        elif source not in ("kuwo", "netease"):
            # R6-A3: 插件音源统一走 Provider 扩展接口（内置两源保持原有降级逻辑）
            from app.search import get_provider
            provider = get_provider(source)
            if provider is None:
                await update_task_status(task_id, "error", error_msg=f"未注册的音源: {source}")
                return False
            download_url = await provider.get_download_url(
                music_id, quality=format_type, cookie="",
            )
            if not download_url:
                await update_task_status(task_id, "error", error_msg=f"音源 {source} 无法提供下载链接")
                return False

        if not download_url:
            await update_task_status(task_id, "error", "无法获取下载链接")
            return False

        # ==== 第二步：构建目录 ====
        from app.config import config
        # R6-B8: 多根目录时下载落到第一个根（music_path 与 music_paths[0] 始终同步）
        music_path = (config.music_roots() or [config.get("music_path", "/music")])[0]
        # 清理文件名/目录名中的非法字符，防止路径越界和创建失败
        safe_artist = _sanitize_filename(resolved_artist)
        safe_album = _sanitize_filename(resolved_album)
        safe_title = _sanitize_filename(title)
        # P2-4: 命名预设（artist_album_title / artist_title / title）
        naming = (config.get("download", {}) or {}).get("naming_preset", "artist_album_title")
        if naming == "artist_title":
            artist_dir = Path(music_path) / safe_artist
            album_dir = artist_dir
        elif naming == "title":
            artist_dir = Path(music_path)
            album_dir = Path(music_path)
        else:
            artist_dir = Path(music_path) / safe_artist
            album_dir = artist_dir / safe_album
        album_dir.mkdir(parents=True, exist_ok=True)

        # 确定文件扩展名
        ext = format_type if format_type in ("flac", "mp3", "wav") else "mp3"
        track_filename = f"{safe_title}.{ext}"
        track_path = album_dir / track_filename

        # 如果已存在同名文件、大小达标且 ID3 已写入，只补图片
        min_size = _min_size_for_format(format_type)
        id3done_path = track_path.with_suffix(track_path.suffix + ".id3done")

        # ==== 按目标路径互斥：同一首歌可能被多个任务并发下载（不同 task_id 相同 track_path），
        # 两个协程同时以 "wb"/"ab" 打开同一 .part 文件会互相截断损坏数据
        async with _get_path_lock(str(track_path)):
            # 拿到锁后重新检查文件状态：等待期间另一任务可能已完成下载
            file_ready = track_path.exists() and track_path.stat().st_size >= min_size
            id3_done = id3done_path.exists()
            # R4-02: 已存在文件必须"音质达标"才算完成，否则重新下载并原子替换
            quality_ok = await _quality_satisfied(track_path, format_type) if file_ready else False
            upgraded = False
            # R5-01(优化): 音频在本次任务前就已就绪（且音质达标）→ 终态用 skipped，
            # 即使 ID3 写入失败也不再把"已存在"伪装成"新下载成功"。
            preexisting_ready = bool(file_ready and quality_ok)
            id3_ok = False

            if file_ready and id3_done and quality_ok:
                logger.info(f"[Download] 已存在且音质达标，跳过: {track_path}")
                if resolved_cover:
                    await _download_cover(resolved_cover, artist_dir, album_dir)
                # R4-02: 明确区分"已达标跳过"，不再伪装成新下载
                await update_task_status(task_id, "skipped", file_path=str(track_path))
                await _record_sync_if_needed(task_id)
                return True

            # ==== 第三步：下载音频 ====
            if file_ready and not quality_ok:
                # 音质不达标（如 128K → 320K）：清掉残留 .part 后重新下载，最后原子替换
                logger.info(
                    f"[Download] 现有文件音质不达标，下载并替换: {track_path} (目标 {format_type})"
                )
                with contextlib.suppress(OSError):
                    track_path.with_suffix(track_path.suffix + ".part").unlink(missing_ok=True)
                success = await _download_file(download_url, track_path, task_id=task_id)
                if not success:
                    await update_task_status(task_id, "error", "音频下载失败")
                    return False
                upgraded = True
            elif file_ready:
                # 文件已存在且音质达标但 ID3 未完成，跳过下载只补 ID3
                logger.info(f"[Download] 音频已存在，跳过下载: {track_path}")
            else:
                logger.info(f"[Download] 下载音频: {download_url[:80]}...")
                success = await _download_file(download_url, track_path, task_id=task_id)
                if not success:
                    await update_task_status(task_id, "error", "音频下载失败")
                    return False

            # ==== 第四步：下载封面 + 歌手图 ====
            if resolved_cover:
                await _download_cover(resolved_cover, artist_dir, album_dir)

            # ==== 第五步：下载歌词 ====
            lyrics = await _fetch_lyrics(source, music_id, title, resolved_artist)
            if lyrics:
                lrc_path = album_dir / f"{safe_title}.lrc"
                await asyncio.to_thread(lrc_path.write_text, lyrics, encoding="utf-8")

            # ==== 第六步：写入 ID3 标签（用 ffmpeg 写标题/歌手/专辑 + 嵌入封面）====
            cover_img = album_dir / "cover.jpg"
            if cover_img.exists():
                id3_ok = await _write_id3_tags(track_path, title, resolved_artist, resolved_album, cover_img)
            else:
                id3_ok = await _write_id3_tags(track_path, title, resolved_artist, resolved_album)

            # ID3 写入成功后创建标记文件，避免重试时跳过 ID3
            if id3_ok:
                try:
                    id3done_path.touch()
                except Exception as e:
                    logger.warning(f"[Download] 创建 ID3 标记文件失败: {e}")

        # R4-02: upgraded=覆盖了低音质旧文件；skipped=音频本来就达标；
        # success=本次真正下载。R5-01(优化): ID3 失败只做警告，不阻断"已存在"语义。
        final_status = "upgraded" if upgraded else ("skipped" if preexisting_ready else "success")
        await update_task_status(
            task_id, final_status,
            error_msg="" if id3_ok else "ID3 标签写入失败（音频文件已就绪）",
            file_path=str(track_path),
        )
        logger.info(f"[Download] 完成({final_status}): {task_id} -> {track_path}")
        # 歌单同步任务：下载成功后记录同步，避免失败歌曲被永久跳过
        await _record_sync_if_needed(task_id)
        # 通知扫描器增量更新（优先使用外部 scanner 引用，避免缓存不同步）
        scanned = False
        if _external_scanner is not None:
            try:
                await _external_scanner.scan_new([str(track_path)])
                scanned = True
            except Exception as e:
                logger.debug(f"[Download] 外部扫描器增量更新失败: {e}")
        if not scanned and _scan_new_callback:
            try:
                await _scan_new_callback([str(track_path)])
            except Exception as e:
                logger.debug(f"[Download] 扫描器增量更新失败: {e}")
        return True

    except Exception as e:
        logger.error(f"[Download] 下载异常: {task_id} err={e}", exc_info=True)
        await update_task_status(task_id, "error", str(e))
        return False


async def download_worker(poll_interval: float = 5.0):
    """后台下载消费者，每 poll_interval 秒查询并处理等待中的任务"""
    global RUNNING
    RUNNING = True
    logger.info("[Download] 下载 Worker 已启动")

    # 启动时重置上次崩溃残留的 loading 任务，避免卡死（阈值 60 分钟，避免误杀大文件任务）
    await reset_stale_loading_tasks(timeout_minutes=60)

    # 清理上次崩溃/中断残留的 .part 文件（os.walk 是同步阻塞，用 to_thread 包裹）
    from app.config import config
    # R6-B8: 多音乐根逐个清理
    for _music_path in (config.music_roots() or [config.get("music_path", "/music")]):
        await asyncio.to_thread(_cleanup_orphaned_part_files, _music_path)

    # 并发限制：由 semaphore 真正限流，DB 查询 limit 放大以充分填充并发槽
    # P2-4: 并发数可配置（1-6），默认 MAX_CONCURRENT
    try:
        _max_concurrent = int(config.get("download", {}).get("max_concurrent", MAX_CONCURRENT) or MAX_CONCURRENT)
    except (TypeError, ValueError):
        _max_concurrent = MAX_CONCURRENT
    _max_concurrent = max(1, min(6, _max_concurrent))
    sem = asyncio.Semaphore(_max_concurrent)
    # 周期性重置 stale loading 任务（每 5 分钟一次）
    stale_reset_interval = 300
    last_reset_time = time.time()

    async def process_with_semaphore(task):
        async with sem:
            await _process_task(task)

    while RUNNING:
        try:
            # R6-B6: 备份恢复期间不派发新任务
            if PAUSED:
                await asyncio.sleep(poll_interval)
                continue
            # N-13: 每轮重读并发配置，设置页修改后无需重启容器即可生效
            try:
                _fresh = int(config.get("download", {}).get("max_concurrent", _max_concurrent) or _max_concurrent)
                _fresh = max(1, min(6, _fresh))
            except (TypeError, ValueError):
                _fresh = _max_concurrent
            if _fresh != _max_concurrent:
                _max_concurrent = _fresh
                sem = asyncio.Semaphore(_max_concurrent)
                logger.info(f"[Download] 并发数已更新为 {_max_concurrent}")

            tasks = await get_waiting_tasks(limit=10)
            if tasks:
                logger.info(f"[Download] 处理 {len(tasks)} 个待下载任务")
                coros = [process_with_semaphore(t) for t in tasks]
                await asyncio.gather(*coros, return_exceptions=True)

            # 周期性重置卡死的 loading 任务（每 5 分钟一次，阈值 60 分钟）
            now = time.time()
            if now - last_reset_time >= stale_reset_interval:
                await reset_stale_loading_tasks(timeout_minutes=60)
                last_reset_time = now
        except Exception as e:
            logger.error(f"[Download] Worker 异常: {e}", exc_info=True)

        await asyncio.sleep(poll_interval)


def stop_worker():
    """停止下载 worker"""
    global RUNNING
    RUNNING = False
    logger.info("[Download] 下载 Worker 已停止")


# ===== 歌单同步 =====

async def playlist_sync_worker(sync_interval: int = 1800):
    """歌单同步后台定时任务（增量同步）

    优化：使用 playlist_sync_anchor 锚点避免重复拉取未变化的歌单曲目列表。
    - 先获取歌单详情的 updateTime / trackUpdateTime
    - 若两个锚点与本地一致，则整个跳过（无需拉取曲目列表）
    - 若变化，才拉取曲目列表并 diff 出新增曲目
    """
    logger.info(f"[PlaylistSync] 歌单同步已启动, 间隔={sync_interval}s")

    from app.config import config
    from app.download.tracker import (
        get_synced_ids, record_sync,
        get_playlist_sync_anchor, set_playlist_sync_anchor,
    )
    from app.search.netease import get_playlist_tracks, get_playlist_detail
    from app.music.scanner import MusicScanner

    # 优先使用外部注入的 scanner（与主进程共享缓存，避免两个实例缓存不同步）；
    # 外部未注入时才本地创建。
    if _external_scanner is not None:
        _scanner = _external_scanner
    else:
        _scanner = MusicScanner(
            config.get("music_path", "/music"),
            music_paths=config.get("music_paths", []) or None,
        )

    while RUNNING:
        await asyncio.sleep(sync_interval)
        try:
            playlists = config.get("playlist_sync", [])
            if not playlists:
                continue

            for pl in playlists:
                if not pl.get("enabled", True):
                    continue

                source = pl.get("source", "netease")
                pl_id = pl.get("id", "")
                pl_name = pl.get("name", "未知歌单")

                if not pl_id:
                    continue

                # === 增量同步：先检查歌单锚点 ===
                if source == "netease":
                    cookie = config.get("netease_cookie", "") or config.get("netease", {}).get("cookie", "")
                    # 获取歌单元数据（轻量请求）
                    detail = await get_playlist_detail(pl_id, cookie=cookie)
                    remote_update = detail.get("update_time", 0)
                    remote_track_update = detail.get("track_update_time", 0)

                    # 对比本地锚点
                    local_update, local_track_update = await get_playlist_sync_anchor(source, pl_id)
                    if remote_update and remote_update == local_update \
                            and remote_track_update == local_track_update:
                        logger.debug(f"[PlaylistSync] 歌单 [{pl_name}] 锚点未变化，跳过")
                        continue

                    logger.info(f"[PlaylistSync] 歌单 [{pl_name}] 有更新 "
                                f"(updateTime: {local_update}->{remote_update}, "
                                f"trackUpdateTime: {local_track_update}->{remote_track_update})")

                    # 锚点变化，拉取曲目列表
                    tracks = await get_playlist_tracks(pl_id, cookie=cookie)
                else:
                    # R6-A3: 插件音源歌单走 Provider.playlist_tracks（能力表未声明 playlist 则跳过）
                    from app.search import get_provider
                    provider = get_provider(source)
                    caps = (getattr(provider, "capabilities", {}) or {}) if provider else {}
                    if provider is None or not caps.get("playlist"):
                        continue
                    tracks = await provider.playlist_tracks(pl_id, cookie="")

                # 已同步 ID
                synced = await get_synced_ids(source, pl_id)

                new_count = 0
                for track in tracks:
                    if track.id in synced:
                        continue

                    try:
                        # 先检查本地是否已有该歌曲（按标题+歌手集合交集匹配）
                        # scanner.search 是同步线性扫描+拷贝，大库时阻塞事件循环，放入线程执行
                        local_songs = await asyncio.to_thread(_scanner.search, track.title)
                        already_local = False
                        # 将歌手名按分隔符拆分为集合，用集合交集判断（避免子串误匹配）
                        track_artists = {p.strip() for p in re.split(r'[,/、;&]', track.artist or "") if p.strip()}
                        for ls in local_songs:
                            local_artists = {p.strip() for p in re.split(r'[,/、;&]', ls.get("artist") or "") if p.strip()}
                            if track_artists and local_artists and (track_artists & local_artists):
                                already_local = True
                                break

                        if already_local:
                            # 本地已有，直接标记为已同步，不重复下载
                            await record_sync(source, pl_id, track.id)
                            logger.info("[PlaylistSync] 跳过已存在本地的歌曲: %s - %s", track.artist, track.title)
                            continue

                        # 加入下载队列
                        task_id = f"{source}_sync_{pl_id}_{track.id}"
                        flac_priority = config.get("download", {}).get("flac_priority", True)
                        fmt = "flac" if flac_priority else "mp3"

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
                        # 不立即 record_sync：下载成功后由 worker 调用 _record_sync_if_needed
                        # 避免下载失败的歌曲被永久跳过
                        new_count += 1
                    except Exception as e:
                        logger.error(f"[PlaylistSync] 处理单曲失败: {track.artist} - {track.title} err={e}", exc_info=True)
                        continue

                # 仅当本轮没有新任务入队时才更新锚点：
                # 有任务入队时推迟到下一轮——若此时更新锚点，下载失败的歌曲停留在
                # error 状态，下轮同步锚点未变化直接跳过，失败歌曲永远不会自动重试。
                # 成功的歌曲由 _record_sync_if_needed 记录，下轮会被 synced 检查跳过；
                # 仍排队中的歌曲 add_task 不会重置其状态，无副作用。
                if new_count == 0 and (remote_update or remote_track_update):
                    await set_playlist_sync_anchor(source, pl_id, remote_update, remote_track_update)

                if new_count > 0:
                    logger.info(f"[PlaylistSync] 歌单 [{pl_name}] 新增 {new_count} 首待下载")
                else:
                    logger.info(f"[PlaylistSync] 歌单 [{pl_name}] 无新歌曲（已更新锚点）")

        except Exception as e:
            logger.error(f"[PlaylistSync] 同步异常: {e}", exc_info=True)
