"""R6-A2: 语音执行层回归（FakeMiot，不访问网络/真机）

覆盖 _on_voice_message 的 8 条主路径：next / previous / stop / set_volume(absolute)
/ set_volume(up) / query_current_song / sleep_timer / 未实现指令类型兜底。
"""

import asyncio

import pytest

import app.core as core
from app.engine.voice import MatchResult, VoiceCommand


class FakeMiot:
    """最小假设备客户端：只记录 stop/volume/TTS 调用"""

    def __init__(self):
        self.stops = 0
        self.volumes = []
        self.tts = []

    async def _ubus_request(self, device_id, method, service, params):
        return {"code": 0}

    async def stop_all_media(self, device_id, *args, **kwargs):
        self.stops += 1
        return True

    async def set_volume(self, device_id, volume, *args, **kwargs):
        self.volumes.append(volume)
        return True

    async def text_to_speech(self, device_id, text, *args, **kwargs):
        self.tts.append(text)
        return True

    def mark_own_play(self, *args, **kwargs):
        pass


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def voice_env(monkeypatch):
    fake = FakeMiot()
    monkeypatch.setattr(core, "miot_client", fake)
    monkeypatch.setattr(core, "monitor", None)
    monkeypatch.setattr(core, "_schedule_play_state_save", lambda: None)

    async def _fake_check_miot():
        return fake

    monkeypatch.setattr(core, "_check_miot", _fake_check_miot)

    played = []

    async def _fake_play_on_device(device_id, song_index):
        played.append((device_id, song_index))
        return True

    monkeypatch.setattr(core, "_play_on_device", _fake_play_on_device)

    backup_sel = dict(core.config.get("device_selections", {}) or {})
    core.config.set("device_selections", {"dev1": True})
    backup_state = (
        list(core.play_state.playlist), core.play_state.current_index,
        core.play_state.is_playing, core.play_state.device_id,
        core.play_state.mode, core.play_state.volume,
    )
    core.play_state.playlist = [
        {"title": "A", "artist": "x", "filepath": "/music/a.mp3", "duration": 100},
        {"title": "B", "artist": "x", "filepath": "/music/b.mp3", "duration": 100},
        {"title": "C", "artist": "x", "filepath": "/music/c.mp3", "duration": 100},
    ]
    core.play_state.current_index = 0
    core.play_state.is_playing = False
    core.play_state.device_id = "dev1"
    core.play_state.mode = core.PlayMode.LIST
    core.play_state.volume = 50
    try:
        yield fake, played
    finally:
        core.config.set("device_selections", backup_sel)
        (core.play_state.playlist, core.play_state.current_index,
         core.play_state.is_playing, core.play_state.device_id,
         core.play_state.mode, core.play_state.volume) = backup_state


def test_voice_next_switches_to_next_song(voice_env):
    fake, played = voice_env
    run(core._on_voice_message("dev1", {"query": "下一首"}))
    assert core.play_state.current_index == 1
    assert core.play_state.is_playing is True
    assert played == [("dev1", 1)]
    assert fake.stops >= 1, "切歌前必须先停掉原生播放"


def test_voice_previous_goes_back(voice_env):
    fake, played = voice_env
    core.play_state.current_index = 1
    run(core._on_voice_message("dev1", {"query": "上一首"}))
    assert core.play_state.current_index == 0
    assert played == [("dev1", 0)]


def test_voice_stop_clears_playing(voice_env):
    fake, _ = voice_env
    core.play_state.is_playing = True
    run(core._on_voice_message("dev1", {"query": "停止播放"}))
    assert core.play_state.is_playing is False
    assert fake.stops >= 1


def test_voice_set_volume_absolute(voice_env):
    fake, _ = voice_env
    run(core._on_voice_message("dev1", {"query": "音量调到三十"}))
    assert core.play_state.volume == 30
    assert fake.volumes == [30]


def test_voice_set_volume_up_is_capped(voice_env):
    fake, _ = voice_env
    core.play_state.volume = 95
    run(core._on_voice_message("dev1", {"query": "音量大一点"}))
    assert core.play_state.volume == 100
    assert fake.volumes == [100]


def test_voice_query_current_song_does_not_touch_playback(voice_env):
    fake, played = voice_env
    core.play_state.is_playing = True
    run(core._on_voice_message("dev1", {"query": "这是什么歌"}))
    assert core.play_state.current_index == 0
    assert core.play_state.is_playing is True
    assert played == []
    assert fake.tts == [], "语音反馈默认关闭，不应触发 TTS"


def test_voice_sleep_timer_creates_task(voice_env, monkeypatch):
    started = []

    async def _fake_timer(minutes):
        started.append(minutes)
        await asyncio.sleep(3600)

    monkeypatch.setattr(core, "_sleep_timer", _fake_timer)
    monkeypatch.setattr(core, "_sleep_timer_task", None)
    try:
        run(core._on_voice_message("dev1", {"query": "30分钟后停止播放"}))
        assert started == [30]
        assert core._sleep_timer_task is not None
    finally:
        if core._sleep_timer_task:
            core._sleep_timer_task.cancel()
            core._sleep_timer_task = None


def test_voice_unknown_type_reports_not_implemented(voice_env, monkeypatch):
    monkeypatch.setattr(
        core.voice_engine, "handle_message",
        lambda query: MatchResult(
            command=VoiceCommand(type="no_such_cmd", keywords=["x"]),
            keyword="x",
            argument="",
        ),
    )
    run(core._on_voice_message("dev1", {"query": "未知指令测试"}))
    assert core._last_voice_result == "指令 no_such_cmd 暂未实现"
