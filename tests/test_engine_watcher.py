"""A6：媒体拦截（轨道2）单测——解析兼容/指纹比对/冷却，无需真机。"""

import asyncio
import time

import pytest

from app.engine.media_watcher import (
    DevicePlayState,
    MediaWatcher,
    _normalize_title,
    _titles_similar,
)


class FakeWatcherClient:
    """最小假 client：watcher 的判定路径需要自身播放记录接口"""

    def __init__(self, own_track=None, own_recent=False):
        self._own_track = own_track
        self._own_recent = own_recent
        self.stopped = []

    def is_own_play_recent(self, device_id, window):
        return self._own_recent

    def get_own_track(self, device_id, window):
        return self._own_track or {}

    async def stop_all_media(self, device_id):
        self.stopped.append(device_id)
        return True


@pytest.mark.parametrize("raw,expected_status", [
    ({"status": 1}, 1),
    ({"status": "1"}, 1),
    ({"status": True}, 1),
    ({"status": {"value": 1}}, 1),
    ({"data": {"info": {"status": 0}}}, 0),
    ({"data": {"info": "{\"status\": 1}"}}, 1),
])
def test_parse_status_variants(raw, expected_status):
    detail = MediaWatcher._parse_status_detail(raw)
    assert detail is not None
    assert detail["status"] == expected_status
    assert MediaWatcher._parse_status(raw) == expected_status


@pytest.mark.parametrize("raw", [None, [], {"foo": 1}, {"status": "abc"}, {"data": {"info": "not-json"}}])
def test_parse_status_invalid(raw):
    assert MediaWatcher._parse_status_detail(raw) is None
    assert MediaWatcher._parse_status(raw) is None


def test_parse_duration_milliseconds():
    detail = MediaWatcher._parse_status_detail(
        {"status": 1, "position": 30000,
         "play_song_detail": {"name": "晴天", "duration": 269000}}
    )
    assert detail["duration"] == pytest.approx(269.0)
    assert detail["position"] == pytest.approx(30.0)
    assert "晴天" in _normalize_title(detail["name"])


def test_normalize_and_similar():
    assert _normalize_title("晴天 - Live") == _normalize_title("晴天live")
    assert _titles_similar("晴天", "晴天")
    # 任意子串不算相似（"夜" 不应匹配 "夜曲"）
    assert not _titles_similar("夜", "夜曲")
    assert not _titles_similar("晴天", "七里香")


def _watch(own, cur):
    w = MediaWatcher(FakeWatcherClient())
    return w._matches_own_track(own, cur)


def test_matches_own_track_same_title_and_duration():
    assert _watch({"title": "晴天", "duration": 269}, {"name": "晴天", "duration": 269.5}) is True


def test_matches_own_track_duration_mismatch_is_native():
    assert _watch({"title": "晴天", "duration": 269}, {"name": "晴天", "duration": 300}) is False


def test_matches_own_track_missing_device_detail_falls_back():
    assert _watch({"title": "晴天", "duration": 269}, {}) is True


def test_matches_own_track_different_title():
    assert _watch({"title": "晴天", "duration": 269}, {"name": "七里香", "duration": 269}) is False


def test_guard_mode_default_enforce():
    w = MediaWatcher(FakeWatcherClient())
    assert w._guard_mode() == "enforce"


class FakePlaybackClient(FakeWatcherClient):
    """提供播放状态的最小 client（用于 0→1 起播判定）"""

    async def get_player_status(self, device_id):
        return {
            "status": 1,
            "position": 0,
            "play_song_detail": {"name": "原生歌曲", "duration": 200000},
        }


def test_watch_device_detects_0_to_1_and_enqueues_intercept():
    """R5-09: 覆盖 Q-7 核心路径——预热后 status 0→1 必须入队拦截"""
    w = MediaWatcher(FakePlaybackClient())
    w._device_selected["dev"] = True
    w._last_status["dev"] = 0
    w._device_initialized["dev"] = True  # 跳过热身轮
    asyncio.run(w._watch_device("dev"))
    assert w._device_states["dev"] == DevicePlayState.NATIVE_PLAYING
    assert w._intercept_queue.qsize() == 1
    assert w._last_status["dev"] == 1


def test_prune_cooldowns_drops_expired():
    w = MediaWatcher(FakeWatcherClient())
    now = time.time()
    w._last_intercept_key = {
        ("dev", "old"): now - 3600,
        ("dev", "new"): now,
    }
    w._last_cooldown_prune = 0
    w._prune_cooldowns(now)
    assert ("dev", "old") not in w._last_intercept_key
    assert ("dev", "new") in w._last_intercept_key


def test_update_devices_and_status():
    w = MediaWatcher(FakeWatcherClient())
    added = w.update_devices([{"deviceID": "dev1", "name": "客厅", "presence": "online"}], log=False)
    assert "dev1" in added
    status = w.get_status()
    assert any(d["device_id"] == "dev1" for d in status["devices"])
    # 设备消失后状态被清理
    w.update_devices([{"deviceID": "dev2", "presence": "online"}], log=False)
    assert not any(d["device_id"] == "dev1" for d in w.get_status()["devices"])
