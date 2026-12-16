"""SQLite 数据库操作 - 下载队列 + 歌单同步记录"""

import atexit
import logging
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Optional, List
from dataclasses import dataclass
import asyncio
import functools

DB_PATH = Path(os.environ.get("DB_PATH", "/data/musicnest.db"))

# RLock 可重入；WAL 模式下读不阻塞写，因此读函数不再持锁，仅写函数持锁
_lock = threading.RLock()

# 线程局部连接：每个线程复用同一个 sqlite 连接，避免频繁 open/close
_thread_local = threading.local()

logger = logging.getLogger("musicnest.tracker")


def _async_wrap(func):
    """将同步函数包装为异步函数，通过 asyncio.to_thread 避免阻塞事件循环"""
    @functools.wraps(func)
    async def wrapper(*args, **kwargs):
        return await asyncio.to_thread(func, *args, **kwargs)
    return wrapper


def _get_conn() -> sqlite3.Connection:
    conn = getattr(_thread_local, "conn", None)
    if conn is None:
        conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        _thread_local.conn = conn
    return conn


def _close_thread_local_conn() -> None:
    """关闭当前线程的局部数据库连接（atexit 注册，进程退出时调用）

    O8: 关闭前执行 wal_checkpoint(PASSIVE)，将 WAL 日志合并到主数据库，
    防止长期运行 WAL 文件膨胀。
    """
    conn = getattr(_thread_local, "conn", None)
    if conn is not None:
        try:
            conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
        except Exception:
            pass
        try:
            conn.close()
        except Exception:
            pass
        _thread_local.conn = None


atexit.register(_close_thread_local_conn)


@_async_wrap
def init_db():
    """初始化数据库表"""
    with _lock:
        conn = _get_conn()
        try:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS download_queue (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT UNIQUE NOT NULL,
                    source TEXT NOT NULL,
                    music_id TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    artist TEXT NOT NULL DEFAULT '',
                    album TEXT NOT NULL DEFAULT '',
                    cover_url TEXT DEFAULT '',
                    format_type TEXT NOT NULL DEFAULT 'flac',
                    status TEXT NOT NULL DEFAULT 'waiting',
                    error_msg TEXT DEFAULT '',
                    file_path TEXT DEFAULT '',
                    downloaded_bytes INTEGER NOT NULL DEFAULT 0,
                    total_bytes INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_dq_status ON download_queue(status)
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_dq_task_id ON download_queue(task_id)
            """)

            conn.execute("""
                CREATE TABLE IF NOT EXISTS sync_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source TEXT NOT NULL,
                    playlist_id TEXT NOT NULL,
                    music_id TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'synced',
                    created_at REAL NOT NULL,
                    UNIQUE(source, playlist_id, music_id)
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_sh_source_pl ON sync_history(source, playlist_id)
            """)
            # 歌单增量同步锚点表：存储各歌单的 updateTime / trackUpdateTime
            conn.execute("""
                CREATE TABLE IF NOT EXISTS playlist_sync_anchor (
                    source TEXT NOT NULL,
                    playlist_id TEXT NOT NULL,
                    update_time INTEGER DEFAULT 0,
                    track_update_time INTEGER DEFAULT 0,
                    synced_at REAL NOT NULL,
                    PRIMARY KEY (source, playlist_id)
                )
            """)

            # P1-7: 收藏与播放历史（个人化能力的数据底座）
            conn.execute("""
                CREATE TABLE IF NOT EXISTS favorite (
                    filepath TEXT PRIMARY KEY,
                    created_at REAL NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS play_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    filepath TEXT NOT NULL,
                    played_at REAL NOT NULL
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_ph_played_at ON play_history(played_at DESC)
            """)
            # R6-B5: 收藏扩展——专辑/歌手（歌曲收藏仍在 favorite 表，保持主键语义不变）
            conn.execute("""
                CREATE TABLE IF NOT EXISTS favorite_entity (
                    kind TEXT NOT NULL,
                    name TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    PRIMARY KEY (kind, name)
                )
            """)

            # ==== 数据库迁移：基于 PRAGMA user_version 的递进式升级 ====
            # 当前 schema 版本：4。未来新增列时递增并在此追加 ALTER TABLE。
            current_version = conn.execute("PRAGMA user_version").fetchone()[0]
            if current_version < 1:
                # 版本 1：初始迁移点（表结构已由上方 CREATE TABLE IF NOT EXISTS 建立）
                conn.execute("PRAGMA user_version = 1")
            if current_version < 2:
                # 版本 2：下载进度（已下载/总字节），供前端显示百分比与速度
                cols = {row[1] for row in conn.execute("PRAGMA table_info(download_queue)").fetchall()}
                if "downloaded_bytes" not in cols:
                    conn.execute(
                        "ALTER TABLE download_queue ADD COLUMN downloaded_bytes INTEGER NOT NULL DEFAULT 0"
                    )
                if "total_bytes" not in cols:
                    conn.execute(
                        "ALTER TABLE download_queue ADD COLUMN total_bytes INTEGER NOT NULL DEFAULT 0"
                    )
                conn.execute("PRAGMA user_version = 2")
            if current_version < 3:
                # B2: 播放历史增强——设备 / 来源 / 时长（时间线 + Top 榜按设备聚合）
                cols = {row[1] for row in conn.execute("PRAGMA table_info(play_history)").fetchall()}
                if "device_id" not in cols:
                    conn.execute("ALTER TABLE play_history ADD COLUMN device_id TEXT DEFAULT ''")
                if "source" not in cols:
                    conn.execute("ALTER TABLE play_history ADD COLUMN source TEXT DEFAULT ''")
                if "duration" not in cols:
                    conn.execute("ALTER TABLE play_history ADD COLUMN duration INTEGER DEFAULT 0")
                conn.execute("PRAGMA user_version = 3")
            if current_version < 4:
                # R6-B5: 专辑/歌手收藏表（表结构已由上方 CREATE TABLE IF NOT EXISTS 建立）
                conn.execute("PRAGMA user_version = 4")

            conn.commit()
        finally:
            pass  # 线程局部连接复用，不主动关闭


@dataclass
class DownloadTask:
    id: int = 0
    task_id: str = ""
    source: str = ""
    music_id: str = ""
    title: str = ""
    artist: str = ""
    album: str = ""
    cover_url: str = ""
    format_type: str = "flac"
    status: str = "waiting"
    error_msg: str = ""
    file_path: str = ""
    downloaded_bytes: int = 0
    total_bytes: int = 0
    created_at: float = 0.0
    updated_at: float = 0.0

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "task_id": self.task_id,
            "source": self.source,
            "music_id": self.music_id,
            "title": self.title,
            "artist": self.artist,
            "album": self.album,
            "cover_url": self.cover_url,
            "format_type": self.format_type,
            "status": self.status,
            "error_msg": self.error_msg,
            "file_path": self.file_path,
            "downloaded_bytes": self.downloaded_bytes,
            "total_bytes": self.total_bytes,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@_async_wrap
def add_task(
    task_id: str,
    source: str,
    music_id: str,
    title: str,
    artist: str,
    album: str,
    cover_url: str = "",
    format_type: str = "flac",
) -> DownloadTask:
    """添加下载任务到队列"""
    now = time.time()
    with _lock:
        conn = _get_conn()
        try:
            conn.execute(
                """INSERT INTO download_queue
                   (task_id, source, music_id, title, artist, album, cover_url, format_type, status, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'waiting', ?, ?)
                   ON CONFLICT(task_id) DO UPDATE SET
                   status='waiting', error_msg='', file_path='', updated_at=excluded.updated_at,
                   downloaded_bytes=0, total_bytes=0
                   WHERE download_queue.status IN ('error', 'success', 'canceled', 'skipped', 'upgraded')""",
                (task_id, source, music_id, title, artist, album, cover_url, format_type, now, now),
            )
            conn.commit()
            # 统一通过回查构造返回值，避免 ON CONFLICT 触发 UPDATE 时
            # lastrowid 不指向当前行导致的 id 不正确问题
            row = conn.execute(
                "SELECT * FROM download_queue WHERE task_id = ?", (task_id,)
            ).fetchone()
            if row:
                task = DownloadTask(**dict(row))
                # R5-A8: 下载开始事件（非阻塞，线程安全）
                try:
                    from app.events import emit
                    emit("download_start", task_id=task_id, title=title,
                         artist=artist, source=source)
                except Exception:
                    pass
                return task
            return DownloadTask()
        finally:
            pass  # 线程局部连接复用，不主动关闭


@_async_wrap
def get_waiting_tasks(limit: int = 10) -> List[DownloadTask]:
    """获取等待中的下载任务"""
    # 读操作：WAL 模式下读不阻塞写，无需持锁
    conn = _get_conn()
    try:
        rows = conn.execute(
            "SELECT * FROM download_queue WHERE status = 'waiting' ORDER BY created_at ASC LIMIT ?",
            (limit,),
        ).fetchall()
        return [DownloadTask(**dict(r)) for r in rows]
    finally:
        pass  # 线程局部连接复用，不主动关闭


@_async_wrap
def update_task_status(task_id: str, status: str, error_msg: str = "", file_path: str = ""):
    """更新任务状态"""
    now = time.time()
    with _lock:
        conn = _get_conn()
        try:
            conn.execute(
                """UPDATE download_queue SET status=?, error_msg=?, file_path=?, updated_at=?
                   WHERE task_id=?""",
                (status, error_msg, file_path, now, task_id),
            )
            conn.commit()
        finally:
            pass  # 线程局部连接复用，不主动关闭
    # A9: 终态变更发出事件（Webhook 可选）；emit 内部有界入队，不阻塞下载线程
    if status in ("success", "upgraded", "skipped", "error", "canceled"):
        title = artist = ""
        try:
            row = conn.execute(
                "SELECT title, artist FROM download_queue WHERE task_id = ?", (task_id,)
            ).fetchone()
            if row:
                title, artist = row["title"], row["artist"]
        except Exception:
            pass
        try:
            from app.events import emit
            emit("download", task_id=task_id, status=status,
                 title=title, artist=artist,
                 file_path=file_path, error=error_msg)
        except Exception:
            pass


@_async_wrap
def update_task_progress(task_id: str, downloaded_bytes: int, total_bytes: int):
    """P1-6: 写回下载进度（字节数），前端据此显示百分比与速度

    仅更新进度字段，不改变 status/updated_at 之外的语义。
    """
    now = time.time()
    with _lock:
        conn = _get_conn()
        conn.execute(
            "UPDATE download_queue SET downloaded_bytes=?, total_bytes=?, updated_at=? WHERE task_id=?",
            (int(downloaded_bytes), int(total_bytes), now, task_id),
        )
        conn.commit()


@_async_wrap
def get_task_by_id(task_id: str) -> Optional[DownloadTask]:
    """根据 task_id 获取任务"""
    # 读操作：WAL 模式下读不阻塞写，无需持锁
    conn = _get_conn()
    try:
        row = conn.execute(
            "SELECT * FROM download_queue WHERE task_id = ?", (task_id,)
        ).fetchone()
        if row:
            return DownloadTask(**dict(row))
        return None
    finally:
        pass  # 线程局部连接复用，不主动关闭


@_async_wrap
def update_task_format(task_id: str, format_type: str):
    """更新任务格式（B12: 格式降级时持久化，避免重试时再次尝试原始格式）"""
    now = time.time()
    with _lock:
        conn = _get_conn()
        conn.execute(
            "UPDATE download_queue SET format_type=?, updated_at=? WHERE task_id=?",
            (format_type, now, task_id),
        )
        conn.commit()


@_async_wrap
def get_tasks(
    status: str = "",
    limit: int = 50,
    offset: int = 0,
) -> List[DownloadTask]:
    """获取任务列表"""
    # 读操作：WAL 模式下读不阻塞写，无需持锁
    conn = _get_conn()
    try:
        if status:
            rows = conn.execute(
                "SELECT * FROM download_queue WHERE status = ? ORDER BY id DESC LIMIT ? OFFSET ?",
                (status, limit, offset),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM download_queue ORDER BY id DESC LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
        return [DownloadTask(**dict(r)) for r in rows]
    finally:
        pass  # 线程局部连接复用，不主动关闭


@_async_wrap
def get_download_stats() -> dict:
    """获取下载统计"""
    # 读操作：WAL 模式下读不阻塞写，无需持锁
    conn = _get_conn()
    try:
        waiting = conn.execute(
            "SELECT COUNT(*) as cnt FROM download_queue WHERE status = 'waiting'"
        ).fetchone()["cnt"]
        loading = conn.execute(
            "SELECT COUNT(*) as cnt FROM download_queue WHERE status = 'loading'"
        ).fetchone()["cnt"]
        success = conn.execute(
            "SELECT COUNT(*) as cnt FROM download_queue WHERE status = 'success'"
        ).fetchone()["cnt"]
        error = conn.execute(
            "SELECT COUNT(*) as cnt FROM download_queue WHERE status = 'error'"
        ).fetchone()["cnt"]
        canceled = conn.execute(
            "SELECT COUNT(*) as cnt FROM download_queue WHERE status = 'canceled'"
        ).fetchone()["cnt"]
        # R4-02: 音质达标跳过 / 覆盖升级 单独计数（前端据此显示"已在库/已升级"）
        skipped = conn.execute(
            "SELECT COUNT(*) as cnt FROM download_queue WHERE status = 'skipped'"
        ).fetchone()["cnt"]
        upgraded = conn.execute(
            "SELECT COUNT(*) as cnt FROM download_queue WHERE status = 'upgraded'"
        ).fetchone()["cnt"]
        return {
            "waiting": waiting,
            "loading": loading,
            "success": success,
            "error": error,
            # N-8: canceled 是终态，必须纳入统计，否则四个数字与列表条数对不上
            "canceled": canceled,
            "skipped": skipped,
            "upgraded": upgraded,
        }
    finally:
        pass  # 线程局部连接复用，不主动关闭


@_async_wrap
def delete_task(task_id: str):
    """删除下载任务"""
    with _lock:
        conn = _get_conn()
        try:
            conn.execute("DELETE FROM download_queue WHERE task_id = ?", (task_id,))
            conn.commit()
        finally:
            pass  # 线程局部连接复用，不主动关闭


@_async_wrap
def cancel_task(task_id: str) -> bool:
    """P2-4: 取消等待中的任务

    N-8: 只允许取消 waiting；loading 任务无法中断，旧实现把它也标成 canceled
    但 worker 完成后会覆盖成 success（假成功）。worker 取任务时用 mark_loading
    条件更新（waiting→loading），取消后不会复活。
    """
    now = time.time()
    with _lock:
        conn = _get_conn()
        cur = conn.execute(
            "UPDATE download_queue SET status='canceled', error_msg='用户取消', updated_at=? "
            "WHERE task_id=? AND status='waiting'",
            (now, task_id),
        )
        conn.commit()
        return cur.rowcount > 0


@_async_wrap
def mark_loading(task_id: str) -> bool:
    """N-8: 条件置为 loading（仅 waiting→loading），返回是否成功抢占

    worker 用它在取到任务后确认任务仍可执行；若期间被取消则不返回 True，
    避免"取消的任务又被下载完成覆盖成 success"。
    """
    now = time.time()
    with _lock:
        conn = _get_conn()
        cur = conn.execute(
            "UPDATE download_queue SET status='loading', updated_at=? "
            "WHERE task_id=? AND status='waiting'",
            (now, task_id),
        )
        conn.commit()
        return cur.rowcount > 0


@_async_wrap
def retry_all_failed() -> int:
    """P2-4: 批量重试所有失败任务，返回重置数量"""
    now = time.time()
    with _lock:
        conn = _get_conn()
        cur = conn.execute(
            "UPDATE download_queue SET status='waiting', error_msg='', downloaded_bytes=0, "
            "total_bytes=0, updated_at=? WHERE status='error'",
            (now,),
        )
        conn.commit()
        return cur.rowcount


@_async_wrap
def clear_finished_tasks(status: str = "success"):
    """清空指定终态的任务（L-6: 默认只清 success，失败记录需显式指定 status=error）"""
    # N-8: canceled 也是终态，支持单独清空或 all 一并清空
    # R4-02: skipped/upgraded 也是终态
    valid = ("success", "error", "canceled", "skipped", "upgraded")
    if status == "all":
        targets = valid
    elif status == "success":
        # "清空成功记录"应包含 skipped/upgraded（同属成功终态）
        targets = ("success", "skipped", "upgraded")
    else:
        targets = (status,)
    if any(t not in valid for t in targets):
        return
    placeholders = ",".join("?" for _ in targets)
    with _lock:
        conn = _get_conn()
        try:
            conn.execute(
                f"DELETE FROM download_queue WHERE status IN ({placeholders})", targets
            )
            conn.commit()
        finally:
            pass  # 线程局部连接复用，不主动关闭


@_async_wrap
def reset_stale_loading_tasks(timeout_minutes: int = 30) -> int:
    """重置卡在 loading 状态超过指定时长的任务为 waiting

    Args:
        timeout_minutes: 超时分钟数，默认 30 分钟

    Returns:
        重置的任务数量
    """
    now = time.time()
    threshold = now - timeout_minutes * 60
    with _lock:
        conn = _get_conn()
        try:
            cursor = conn.execute(
                "UPDATE download_queue SET status='waiting', error_msg='', updated_at=? "
                "WHERE status='loading' AND updated_at < ?",
                (now, threshold),
            )
            conn.commit()
            count = cursor.rowcount
            if count > 0:
                logger.warning(f"[Tracker] 重置 {count} 个卡死的 loading 任务为 waiting")
            return count
        finally:
            pass  # 线程局部连接复用，不主动关闭


# ===== 收藏 / 播放历史（P1-7）=====

@_async_wrap
def toggle_favorite(filepath: str) -> bool:
    """切换收藏状态，返回切换后是否为收藏"""
    now = time.time()
    with _lock:
        conn = _get_conn()
        row = conn.execute("SELECT 1 FROM favorite WHERE filepath = ?", (filepath,)).fetchone()
        if row:
            conn.execute("DELETE FROM favorite WHERE filepath = ?", (filepath,))
            conn.commit()
            return False
        conn.execute(
            "INSERT INTO favorite (filepath, created_at) VALUES (?, ?)", (filepath, now)
        )
        conn.commit()
        return True


@_async_wrap
def get_favorite_filepaths() -> List[str]:
    """获取收藏的文件路径（最近收藏在前）"""
    conn = _get_conn()
    rows = conn.execute(
        "SELECT filepath FROM favorite ORDER BY created_at DESC"
    ).fetchall()
    return [r["filepath"] for r in rows]


@_async_wrap
def is_favorite(filepath: str) -> bool:
    conn = _get_conn()
    row = conn.execute("SELECT 1 FROM favorite WHERE filepath = ?", (filepath,)).fetchone()
    return row is not None


# ===== R6-B5: 专辑/歌手收藏 =====

_FAVORITE_ENTITY_KINDS = ("album", "artist")


@_async_wrap
def toggle_favorite_entity(kind: str, name: str) -> bool:
    """切换专辑/歌手收藏，返回切换后是否为收藏；非法类型直接抛 ValueError"""
    if kind not in _FAVORITE_ENTITY_KINDS:
        raise ValueError(f"不支持的收藏类型: {kind}")
    name = (name or "").strip()
    if not name:
        raise ValueError("收藏名称不能为空")
    now = time.time()
    with _lock:
        conn = _get_conn()
        row = conn.execute(
            "SELECT 1 FROM favorite_entity WHERE kind = ? AND name = ?", (kind, name)
        ).fetchone()
        if row:
            conn.execute("DELETE FROM favorite_entity WHERE kind = ? AND name = ?", (kind, name))
            conn.commit()
            return False
        conn.execute(
            "INSERT INTO favorite_entity (kind, name, created_at) VALUES (?, ?, ?)",
            (kind, name, now),
        )
        conn.commit()
        return True


@_async_wrap
def get_favorite_entities(kind: str = "") -> list[dict]:
    """获取专辑/歌手收藏（最近收藏在前）；kind 为空时返回全部"""
    conn = _get_conn()
    if kind:
        rows = conn.execute(
            "SELECT kind, name, created_at FROM favorite_entity WHERE kind = ? "
            "ORDER BY created_at DESC", (kind,)
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT kind, name, created_at FROM favorite_entity ORDER BY created_at DESC"
        ).fetchall()
    return [dict(r) for r in rows]


@_async_wrap
def get_favorite_entity_names(kind: str) -> List[str]:
    conn = _get_conn()
    rows = conn.execute(
        "SELECT name FROM favorite_entity WHERE kind = ? ORDER BY created_at DESC", (kind,)
    ).fetchall()
    return [r["name"] for r in rows]


@_async_wrap
def record_play_history(filepath: str, max_rows: int = 2000,
                        device_id: str = "", source: str = "", duration: int = 0) -> None:
    """记录一次播放，并裁剪历史表避免无限增长

    B2: 同时记录设备/来源/时长，支持"某设备最近听了什么"与 Top 榜。
    """
    now = time.time()
    with _lock:
        conn = _get_conn()
        conn.execute(
            "INSERT INTO play_history (filepath, played_at, device_id, source, duration) "
            "VALUES (?, ?, ?, ?, ?)",
            (filepath, now, device_id or "", source or "", int(duration or 0)),
        )
        # 只保留最近 max_rows 条
        conn.execute(
            "DELETE FROM play_history WHERE id NOT IN "
            "(SELECT id FROM play_history ORDER BY played_at DESC LIMIT ?)",
            (max_rows,),
        )
        conn.commit()


@_async_wrap
def get_history_entries(limit: int = 100, device_id: str = "") -> list[dict]:
    """B2: 播放历史时间线（含 played_at/device_id/source/duration）"""
    conn = _get_conn()
    if device_id:
        rows = conn.execute(
            "SELECT filepath, played_at, device_id, source, duration FROM play_history "
            "WHERE device_id = ? ORDER BY played_at DESC LIMIT ?",
            (device_id, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT filepath, played_at, device_id, source, duration FROM play_history "
            "ORDER BY played_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


@_async_wrap
def get_history_counts(days: int = 30, device_id: str = "") -> dict[str, int]:
    """B2: Top 榜聚合（按 filepath 统计播放次数）"""
    conn = _get_conn()
    since = time.time() - max(1, days) * 86400
    if device_id:
        rows = conn.execute(
            "SELECT filepath, COUNT(*) AS cnt FROM play_history "
            "WHERE played_at >= ? AND device_id = ? GROUP BY filepath ORDER BY cnt DESC",
            (since, device_id),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT filepath, COUNT(*) AS cnt FROM play_history "
            "WHERE played_at >= ? GROUP BY filepath ORDER BY cnt DESC",
            (since,),
        ).fetchall()
    return {r["filepath"]: int(r["cnt"]) for r in rows}


@_async_wrap
def get_history_filepaths(limit: int = 100) -> List[str]:
    """获取最近播放的文件路径（去重，保持最近顺序）"""
    conn = _get_conn()
    rows = conn.execute(
        "SELECT filepath, MAX(played_at) AS last_at FROM play_history "
        "GROUP BY filepath ORDER BY last_at DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [r["filepath"] for r in rows]


# ===== 同步历史 =====

@_async_wrap
def record_sync(source: str, playlist_id: str, music_id: str):
    """记录同步"""
    now = time.time()
    with _lock:
        conn = _get_conn()
        try:
            conn.execute(
                """INSERT OR IGNORE INTO sync_history
                   (source, playlist_id, music_id, status, created_at)
                   VALUES (?, ?, ?, 'synced', ?)""",
                (source, playlist_id, music_id, now),
            )
            conn.commit()
        finally:
            pass  # 线程局部连接复用，不主动关闭


@_async_wrap
def is_synced(source: str, playlist_id: str, music_id: str) -> bool:
    """检查是否已同步"""
    # 读操作：WAL 模式下读不阻塞写，无需持锁
    conn = _get_conn()
    try:
        row = conn.execute(
            "SELECT 1 FROM sync_history WHERE source=? AND playlist_id=? AND music_id=?",
            (source, playlist_id, music_id),
        ).fetchone()
        return row is not None
    finally:
        pass  # 线程局部连接复用，不主动关闭


@_async_wrap
def get_synced_ids(source: str, playlist_id: str) -> set:
    """获取已同步的 music_id 集合"""
    # 读操作：WAL 模式下读不阻塞写，无需持锁
    conn = _get_conn()
    try:
        rows = conn.execute(
            "SELECT music_id FROM sync_history WHERE source=? AND playlist_id=?",
            (source, playlist_id),
        ).fetchall()
        return {r["music_id"] for r in rows}
    finally:
        pass  # 线程局部连接复用，不主动关闭


@_async_wrap
def clear_sync_history(source: str = "", playlist_id: str = ""):
    """清除同步记录"""
    with _lock:
        conn = _get_conn()
        try:
            if source and playlist_id:
                conn.execute(
                    "DELETE FROM sync_history WHERE source=? AND playlist_id=?",
                    (source, playlist_id),
                )
            elif source:
                conn.execute("DELETE FROM sync_history WHERE source=?", (source,))
            else:
                conn.execute("DELETE FROM sync_history")
            conn.commit()
        finally:
            pass  # 线程局部连接复用，不主动关闭


@_async_wrap
def get_playlist_sync_anchor(source: str, playlist_id: str) -> tuple[int, int]:
    """获取歌单同步锚点

    Returns:
        (update_time, track_update_time)，均为毫秒时间戳；无记录返回 (0, 0)
    """
    # 读操作：WAL 模式下读不阻塞写，无需持锁
    conn = _get_conn()
    try:
        row = conn.execute(
            "SELECT update_time, track_update_time FROM playlist_sync_anchor "
            "WHERE source=? AND playlist_id=?",
            (source, playlist_id),
        ).fetchone()
        if row:
            return int(row["update_time"]), int(row["track_update_time"])
        return 0, 0
    finally:
        pass  # 线程局部连接复用，不主动关闭


@_async_wrap
def set_playlist_sync_anchor(source: str, playlist_id: str,
                              update_time: int, track_update_time: int) -> None:
    """更新歌单同步锚点"""
    now = time.time()
    with _lock:
        conn = _get_conn()
        try:
            conn.execute(
                """INSERT INTO playlist_sync_anchor
                   (source, playlist_id, update_time, track_update_time, synced_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(source, playlist_id) DO UPDATE SET
                   update_time=excluded.update_time,
                   track_update_time=excluded.track_update_time,
                   synced_at=excluded.synced_at""",
                (source, playlist_id, int(update_time), int(track_update_time), now),
            )
            conn.commit()
        finally:
            pass  # 线程局部连接复用，不主动关闭


# ===== R6-B6: 备份 / 恢复（sqlite 在线备份 API，不直接拷 WAL 文件） =====

def get_schema_version() -> int:
    """当前数据库 schema 版本（供备份 manifest 做版本兼容校验）"""
    conn = _get_conn()
    return int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)


@_async_wrap
def backup_db(dest_path: str) -> str:
    """把当前库在线备份到 dest_path（兼容 WAL，备份期间不阻塞读）"""
    with _lock:
        src = _get_conn()
        try:
            src.execute("PRAGMA wal_checkpoint(PASSIVE)")
        except Exception:
            pass
        dst = sqlite3.connect(str(dest_path))
        try:
            src.backup(dst)
            dst.commit()
        finally:
            dst.close()
    return str(dest_path)


@_async_wrap
def restore_db(src_path: str) -> int:
    """用备份文件覆盖当前库（调用方必须先停写），返回恢复后的 schema 版本

    恢复后立刻跑一次 init_db 完成旧版本 → 当前版本的迁移，保证版本兼容。
    """
    src = sqlite3.connect(str(src_path))
    try:
        # 备份文件必须是可用的 sqlite 库，损坏时抛 sqlite3.DatabaseError
        check = src.execute("PRAGMA integrity_check").fetchone()
        if not check or str(check[0]).lower() != "ok":
            raise sqlite3.DatabaseError("备份数据库完整性校验失败")
        with _lock:
            conn = _get_conn()
            src.backup(conn)
            conn.commit()
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except Exception:
                pass
            version = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
    finally:
        src.close()
    return version
