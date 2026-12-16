"""R6-A13: SQLite 迁移（user_version 0→4）与设备/来源/时长读写护栏（v0.0.97）

覆盖：
  * 全新库初始化到 v4（R6-B5 新增 favorite_entity）；
  * v1 旧库（无下载进度、无历史设备列）升级到 v4，旧数据保留、缺失列补齐；
  * v2 旧库（有下载进度、无历史设备列）升级到 v4，进度值保留；
  * 二次迁移幂等（版本不回退、行数不变）；
  * 播放历史 device/source/duration 与下载进度真实可读写。

全部使用临时 DB，不触碰 /data，也不访问网络。
"""

import sqlite3

import pytest

import app.download.tracker as tracker

# v1 的 download_queue（没有 downloaded_bytes/total_bytes）
_V1_DOWNLOAD_QUEUE = """
CREATE TABLE download_queue (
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
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
)
"""

# v1/v2 的 play_history（没有 device_id/source/duration）
_V1_PLAY_HISTORY = """
CREATE TABLE play_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    filepath TEXT NOT NULL,
    played_at REAL NOT NULL
)
"""


@pytest.fixture
def temp_db(tmp_path, monkeypatch):
    """把 tracker 的 DB_PATH 指到临时文件，并保证前后不残留线程局部连接"""
    db = tmp_path / "migration.db"
    monkeypatch.setattr(tracker, "DB_PATH", db)
    tracker._close_thread_local_conn()
    yield db
    tracker._close_thread_local_conn()


def _create_legacy_db(db, version: int, with_progress: bool = False):
    conn = sqlite3.connect(str(db))
    try:
        conn.execute(_V1_DOWNLOAD_QUEUE)
        conn.execute(_V1_PLAY_HISTORY)
        if with_progress:
            conn.execute(
                "ALTER TABLE download_queue ADD COLUMN downloaded_bytes INTEGER NOT NULL DEFAULT 0"
            )
            conn.execute(
                "ALTER TABLE download_queue ADD COLUMN total_bytes INTEGER NOT NULL DEFAULT 0"
            )
        conn.execute(
            "INSERT INTO download_queue "
            "(task_id, source, music_id, title, artist, album, status, created_at, updated_at) "
            "VALUES ('old_task', 'kuwo', '228908', '晴天', '周杰伦', '叶惠美', 'success', 1000, 1001)"
        )
        if with_progress:
            conn.execute(
                "UPDATE download_queue SET downloaded_bytes=1234, total_bytes=5678 "
                "WHERE task_id='old_task'"
            )
        conn.execute(
            "INSERT INTO play_history (filepath, played_at) VALUES ('/music/old.mp3', 2000)"
        )
        conn.execute(f"PRAGMA user_version = {version}")
        conn.commit()
    finally:
        conn.close()


def _columns(db, table: str) -> set[str]:
    conn = sqlite3.connect(str(db))
    try:
        return {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    finally:
        conn.close()


def _user_version(db) -> int:
    conn = sqlite3.connect(str(db))
    try:
        return conn.execute("PRAGMA user_version").fetchone()[0]
    finally:
        conn.close()


def test_fresh_db_initializes_to_v4(temp_db):
    tracker.init_db.__wrapped__()
    assert _user_version(temp_db) == 4
    assert {"downloaded_bytes", "total_bytes"} <= _columns(temp_db, "download_queue")
    assert {"device_id", "source", "duration"} <= _columns(temp_db, "play_history")
    for table in ("sync_history", "playlist_sync_anchor", "favorite", "favorite_entity"):
        assert _columns(temp_db, table), f"{table} 未创建"


def test_v1_db_upgrades_to_v4_and_keeps_rows(temp_db):
    _create_legacy_db(temp_db, version=1, with_progress=False)
    tracker.init_db.__wrapped__()

    assert _user_version(temp_db) == 4
    assert {"downloaded_bytes", "total_bytes"} <= _columns(temp_db, "download_queue")
    assert {"device_id", "source", "duration"} <= _columns(temp_db, "play_history")

    task = tracker.get_task_by_id.__wrapped__("old_task")
    assert task is not None
    assert task.title == "晴天" and task.status == "success"
    assert task.downloaded_bytes == 0 and task.total_bytes == 0

    entries = tracker.get_history_entries.__wrapped__()
    assert entries and entries[0]["filepath"] == "/music/old.mp3"
    assert entries[0]["device_id"] == "" and entries[0]["source"] == ""
    assert entries[0]["duration"] == 0


def test_v2_db_upgrades_to_v4_and_keeps_progress(temp_db):
    _create_legacy_db(temp_db, version=2, with_progress=True)
    tracker.init_db.__wrapped__()

    assert _user_version(temp_db) == 4
    task = tracker.get_task_by_id.__wrapped__("old_task")
    assert task.downloaded_bytes == 1234 and task.total_bytes == 5678
    assert {"device_id", "source", "duration"} <= _columns(temp_db, "play_history")


def test_migration_is_idempotent(temp_db):
    _create_legacy_db(temp_db, version=1, with_progress=False)
    tracker.init_db.__wrapped__()
    tracker.init_db.__wrapped__()

    assert _user_version(temp_db) == 4
    conn = sqlite3.connect(str(temp_db))
    try:
        assert conn.execute("SELECT COUNT(*) FROM download_queue").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM play_history").fetchone()[0] == 1
    finally:
        conn.close()


def test_play_history_device_source_duration_roundtrip(temp_db):
    tracker.init_db.__wrapped__()
    tracker.record_play_history.__wrapped__("/music/a.mp3", device_id="dev1", source="local", duration=180)
    tracker.record_play_history.__wrapped__("/music/b.mp3", device_id="dev2", source="online", duration=200)

    entries = tracker.get_history_entries.__wrapped__(device_id="dev1")
    assert len(entries) == 1
    assert entries[0] == {
        "filepath": "/music/a.mp3",
        "played_at": entries[0]["played_at"],
        "device_id": "dev1",
        "source": "local",
        "duration": 180,
    }
    counts = tracker.get_history_counts.__wrapped__(device_id="dev1")
    assert counts == {"/music/a.mp3": 1}


def test_download_progress_roundtrip(temp_db):
    tracker.init_db.__wrapped__()
    tracker.add_task.__wrapped__("task1", "kuwo", "1", "title", "artist", "album")
    tracker.update_task_progress.__wrapped__("task1", 512, 1024)
    task = tracker.get_task_by_id.__wrapped__("task1")
    assert task.downloaded_bytes == 512 and task.total_bytes == 1024
