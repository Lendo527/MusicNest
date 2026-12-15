"""A6/R4-09：扫描器进度、排队、取消与 ETA 单测（无需 NAS）。"""

import asyncio
import shutil
import subprocess

import pytest

from app.music.scanner import MusicScanner


def test_scan_slot_is_exclusive():
    scanner = MusicScanner("/tmp/does-not-matter")
    assert scanner.begin_scan_progress() is True
    assert scanner.is_scan_running() is True
    # 第二次占位应被拒绝（API 守卫）
    assert scanner.begin_scan_progress() is False
    progress = scanner.get_scan_progress()
    assert progress["running"] is True
    assert progress["queued"] == 1
    scanner.end_scan_progress()
    assert scanner.is_scan_running() is False
    assert scanner.get_scan_progress()["running"] is False


def test_cancel_without_scan_returns_false():
    scanner = MusicScanner("/tmp/does-not-matter")
    assert scanner.cancel_scan() is False


def test_cancel_sets_flag_and_progress():
    scanner = MusicScanner("/tmp/does-not-matter")
    assert scanner.begin_scan_progress() is True
    assert scanner.cancel_scan() is True
    progress = scanner.get_scan_progress()
    assert progress["cancelled"] is True
    # 取消后必须释放槽位
    scanner.end_scan_progress()
    assert scanner.is_scan_running() is False


def test_queued_scan_keeps_running_until_all_done():
    scanner = MusicScanner("/tmp/does-not-matter")
    assert scanner.begin_scan_progress() is True
    # 模拟排队中的第二个扫描：scan() 内部会再占一个槽位
    scanner._acquire_scan_slot()
    scanner.end_scan_progress()
    # 还有一个未结束 → 仍显示 running（修复"假完成"窗口）
    assert scanner.is_scan_running() is True
    scanner.end_scan_progress()
    assert scanner.is_scan_running() is False


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="需要 ffmpeg 生成测试音频")
def test_scan_real_file_and_progress(tmp_path, monkeypatch):
    music = tmp_path / "music"
    music.mkdir()
    wav = music / "测试歌曲.wav"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
         "-y", str(wav)],
        check=True,
    )
    # R5-09: CACHE_FILE 是类属性（导入期常量），setenv 不会生效；
    # 直接改实例属性，避免写入 conftest 共享缓存造成跨用例污染。
    scanner = MusicScanner(str(music))
    monkeypatch.setattr(scanner, "CACHE_FILE", str(tmp_path / "cache.json"))
    songs = asyncio.run(scanner.scan())
    assert len(songs) == 1
    assert songs[0]["title"] == "测试歌曲"
    progress = scanner.get_scan_progress()
    assert progress["running"] is False
    assert progress["total"] == 1
    assert progress["processed"] == 1
    assert progress["added"] == 1
    assert progress["eta"] == 0  # 已结束不返回剩余时间


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="需要 ffmpeg 生成测试音频")
def test_cancelled_scan_keeps_previous_index(tmp_path, monkeypatch):
    music = tmp_path / "music"
    music.mkdir()
    for name in ("a.wav", "b.wav"):
        subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
             "-y", str(music / name)],
            check=True,
        )
    scanner = MusicScanner(str(music))
    monkeypatch.setattr(scanner, "CACHE_FILE", str(tmp_path / "cache.json"))
    assert len(asyncio.run(scanner.scan())) == 2

    # 第二次扫描一开始就取消：必须保留原索引而不是写入半截结果
    assert scanner.begin_scan_progress() is True
    scanner._scan_cancel = True
    result = asyncio.run(scanner.scan(reserved=True))
    assert result == []
    assert len(scanner.get_songs(limit=10)) == 2
    assert scanner.get_scan_progress()["cancelled"] is True
