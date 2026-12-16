"""R6-A2/A6: 语音执行层回归（FakeMiot，不访问网络/真机）

R6-A2 的 8 条主路径（next / previous / stop / set_volume(absolute) / set_volume(up)
/ query_current_song / sleep_timer / 未实现指令类型兜底）保持不动；
R6-A6 把执行链拆成 handler 注册表后，为各 handler 补充分支用例。
沙箱无真机：所有"设备收到什么调用"均为假对象逻辑级断言，真机效果需实机回归。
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
        self.seeks = []
        self.player_status = {
            "data": {"info": {"play_song_detail": {"position": 10000, "duration": 200000}}}
        }

    async def _ubus_request(self, device_id, method, service, params):
        return {"code": 0}

    async def get_player_status(self, device_id):
        return self.player_status

    async def seek(self, device_id, position):
        self.seeks.append(position)
        return True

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


# ===== R6-A6: handler 注册表与各 handler 分支 =====

class FakeScanner:
    """最小假曲库：search/get_songs 返回固定列表"""

    def __init__(self, songs=None, fuzzy=None):
        self.songs = list(songs or [])
        self.fuzzy = list(fuzzy or [])

    def search(self, keyword):
        return list(self.songs)

    def fuzzy_search(self, keyword):
        return list(self.fuzzy)

    def get_songs(self, limit=500):
        return list(self.songs)[:limit]

    def get_index_by_filepath(self, filepath):
        for i, s in enumerate(self.songs):
            if s.get("filepath") == filepath:
                return i
        return None


def test_voice_handler_registry_covers_all_types():
    """R6-A6: 所有语音类型都必须落在一张注册表里，新增类型不会静默漏执行"""
    regex_types = {cmd_type for cmd_type, _, _ in core._VOICE_REGEX_HANDLERS}
    exec_types = set(core._VOICE_EXEC_HANDLERS)
    assert set(core.VOICE_TYPE_META) == regex_types | exec_types
    assert all(callable(h) for _, _, h in core._VOICE_REGEX_HANDLERS)
    assert all(callable(h) for h in core._VOICE_EXEC_HANDLERS.values())


def test_handler_play_song_prefers_local_hit(voice_env, monkeypatch):
    fake, played = voice_env
    songs = [{"title": "晴天", "artist": "周杰伦", "filepath": "/music/a.mp3", "duration": 200}]
    monkeypatch.setattr(core, "scanner", FakeScanner(songs))

    async def _fake_play_verify(device_id, index):
        played.append((device_id, index))
        return True

    async def _noop_enrich(*args, **kwargs):
        return None

    monkeypatch.setattr(core, "_play_with_verify", _fake_play_verify)
    monkeypatch.setattr(core, "_enrich_playlist_metadata", _noop_enrich)

    run(core._on_voice_message("dev1", {"query": "播放晴天"}))
    assert core.play_state.is_playing is True
    assert core.play_state.playlist[0]["title"] == "晴天"
    assert played == [("dev1", 0)], "本地命中应直接在设备起播"
    assert fake.stops >= 1, "起播前必须先打断原生播放"


def test_handler_play_song_falls_back_to_online(voice_env, monkeypatch):
    _, _ = voice_env
    monkeypatch.setattr(core, "scanner", FakeScanner([]))

    online_calls = []

    async def _fake_online(device_id, keyword, **kwargs):
        online_calls.append((device_id, keyword))
        song = {"title": "晴天", "artist": "周杰伦", "filepath": "http://x/a.mp3"}
        return True, song, {"duration": 180}

    monkeypatch.setattr(core, "_play_online_song", _fake_online)
    run(core._on_voice_message("dev1", {"query": "播放晴天"}))
    assert online_calls == [("dev1", "晴天")]
    assert core.play_state.playlist[0]["title"] == "晴天"
    assert core.play_state.is_playing is True


def test_handler_play_song_skips_non_music_noun(voice_env, monkeypatch):
    _, _ = voice_env
    monkeypatch.setattr(core, "scanner", FakeScanner([]))
    called = []

    async def _fake_online(*args, **kwargs):
        called.append(1)
        return False, None, {}

    monkeypatch.setattr(core, "_play_online_song", _fake_online)
    run(core._on_voice_message("dev1", {"query": "播放今天的天气"}))
    assert called == [], "非音乐内容不应再去在线音源搜索"
    assert core.play_state.is_playing is False


def test_handler_play_playlist_uses_named_playlist(voice_env, monkeypatch):
    fake, played = voice_env
    songs = [
        {"title": "A", "artist": "x", "filepath": "/music/a.mp3", "duration": 100},
        {"title": "B", "artist": "x", "filepath": "/music/b.mp3", "duration": 100},
    ]
    backup = core.config.get("playlists", [])
    core.config.set("playlists", [{"id": "p1", "name": "睡前", "songs": [0, 1]}])
    monkeypatch.setattr(core, "_playlist_songs_from_config", lambda pl: list(songs))
    monkeypatch.setattr(core, "scanner", FakeScanner(songs))
    try:
        run(core._on_voice_message("dev1", {"query": "播放歌单 睡前"}))
    finally:
        core.config.set("playlists", backup)
    assert core._last_voice_result == "正在播放歌单「睡前」"
    assert core.play_state.playlist[0]["title"] == "A"
    assert played == [("dev1", 0)]
    assert fake.stops >= 1


def test_handler_play_playlist_reports_missing_name(voice_env, monkeypatch):
    _, _ = voice_env
    backup = core.config.get("playlists", [])
    core.config.set("playlists", [{"id": "p1", "name": "睡前", "songs": []}])
    monkeypatch.setattr(core, "scanner", FakeScanner([{"title": "A", "filepath": "/music/a.mp3"}]))
    try:
        run(core._on_voice_message("dev1", {"query": "播放歌单 不存在"}))
    finally:
        core.config.set("playlists", backup)
    assert "没有找到歌单" in core._last_voice_result
    assert "睡前" in core._last_voice_result


def test_handler_play_favorite_and_recent(voice_env, monkeypatch):
    _, played = voice_env
    songs = [{"title": "F", "artist": "x", "filepath": "/music/f.mp3", "duration": 100}]

    async def _fake_paths(*args, **kwargs):
        return ["/music/f.mp3"]

    monkeypatch.setattr(core, "get_favorite_filepaths", _fake_paths)
    monkeypatch.setattr(core, "get_history_filepaths", _fake_paths)
    monkeypatch.setattr(core, "_songs_with_index", lambda paths: list(songs))

    run(core._on_voice_message("dev1", {"query": "播放我喜欢的"}))
    assert core._last_voice_result == "正在播放我的收藏"
    assert played[-1] == ("dev1", 0)

    run(core._on_voice_message("dev1", {"query": "播放最近播放"}))
    assert core._last_voice_result == "正在播放最近播放"


def test_handler_set_play_mode_switches_and_plays_argument(voice_env, monkeypatch):
    _, played = voice_env
    songs = [{"title": "晴天", "artist": "周杰伦", "filepath": "/music/a.mp3", "duration": 200}]
    monkeypatch.setattr(core, "scanner", FakeScanner(songs))

    run(core._on_voice_message("dev1", {"query": "随机播放"}))
    assert core.play_state.mode == core.PlayMode.SHUFFLE
    assert core._last_voice_result == "已切换到随机模式"

    # "循环播放 晴天"：带歌名时按单曲循环并播放该歌
    run(core._on_voice_message("dev1", {"query": "循环播放 晴天"}))
    assert core.play_state.mode == core.PlayMode.SINGLE_LOOP
    assert played[-1] == ("dev1", 0)
    assert "播放 晴天" in core._last_voice_result


def test_handler_create_alarm_persists_and_schedules(voice_env, monkeypatch):
    _, _ = voice_env
    backup = core.config.get("alarms", [])
    core.config.set("alarms", [])
    monkeypatch.setattr(core, "scanner", FakeScanner([]))
    try:
        result = MatchResult(
            command=VoiceCommand(type="create_alarm", keywords=["设置闹钟"]),
            keyword="设置闹钟", argument="每天早上8点播放",
        )
        text = run(core._exec_create_alarm("dev1", "设置闹钟 每天早上8点播放", result))
        alarms = core.config.get("alarms", [])
        assert len(alarms) == 1
        assert alarms[0]["hour"] == 8 and alarms[0]["minute"] == 0
        assert "已创建闹钟" in text
    finally:
        for task in list(core._alarm_tasks.values()):
            task.cancel()
        core._alarm_tasks.clear()
        core.config.set("alarms", backup)


def test_handler_download_current_and_download(voice_env, monkeypatch):
    _, _ = voice_env
    monkeypatch.setattr(core, "scanner", FakeScanner([
        {"title": "A", "filepath": "/music/a.mp3"}
    ]))
    scheduled = []

    def _fake_create(coro, name=""):
        scheduled.append(name)
        coro.close()

    monkeypatch.setattr(core, "_create_background_task", _fake_create)
    result = MatchResult(
        command=VoiceCommand(type="download_current", keywords=["下载当前歌曲"]),
        keyword="下载当前歌曲", argument="",
    )

    # 本地歌曲：无需下载
    core.play_state.playlist = [{"title": "A", "filepath": "/music/a.mp3"}]
    core.play_state.current_index = 0
    assert run(core._exec_download_current("dev1", "下载当前歌曲", result)) == "当前歌曲已在本地，无需下载"
    assert scheduled == []

    # 在线歌曲：后台下载
    core.play_state.playlist = [{"title": "晴天", "artist": "周杰伦", "filepath": "http://x/a.mp3"}]
    core.play_state.current_index = 0
    assert "正在后台下载" in run(core._exec_download_current("dev1", "下载当前歌曲", result))
    assert "voice_download_current" in scheduled

    run(core._on_voice_message("dev1", {"query": "下载 周杰伦 青花瓷"}))
    assert core._last_voice_result == "正在后台下载: 周杰伦 青花瓷"
    assert "voice_download" in scheduled


def test_handler_seek_forward_backward_start(voice_env, monkeypatch):
    fake, _ = voice_env
    run(core._on_voice_message("dev1", {"query": "快进30秒"}))
    assert fake.seeks[-1] == 40, "10s + 30s"

    run(core._on_voice_message("dev1", {"query": "后退20秒"}))
    assert fake.seeks[-1] == 0, "10s - 20s 不得为负"

    run(core._on_voice_message("dev1", {"query": "回到开头"}))
    assert fake.seeks[-1] == 0


def test_handler_cancel_timer_and_sleep_end(voice_env, monkeypatch):
    _, _ = voice_env
    started = []

    async def _fake_timer(minutes):
        started.append(("duration", minutes))
        await asyncio.sleep(3600)

    async def _fake_smart(mode):
        started.append(("smart", mode))
        await asyncio.sleep(3600)

    monkeypatch.setattr(core, "_sleep_timer", _fake_timer)
    monkeypatch.setattr(core, "_sleep_timer_smart", _fake_smart)
    monkeypatch.setattr(core, "_sleep_timer_task", None)
    try:
        run(core._on_voice_message("dev1", {"query": "30分钟后停止播放"}))
        assert started[-1] == ("duration", 30)
        assert core._sleep_timer_task is not None

        run(core._on_voice_message("dev1", {"query": "取消睡眠定时"}))
        assert core._sleep_timer_task is None
        assert core._sleep_timer_mode == ""

        run(core._on_voice_message("dev1", {"query": "播完这首歌就停"}))
        assert started[-1] == ("smart", "end_of_song")
    finally:
        if core._sleep_timer_task:
            core._sleep_timer_task.cancel()
            core._sleep_timer_task = None


def test_handler_play_artist_filters_local_library(voice_env, monkeypatch):
    _, played = voice_env
    songs = [
        {"title": "晴天", "artist": "周杰伦", "filepath": "/music/a.mp3", "duration": 200},
        {"title": "别的", "artist": "其他人", "filepath": "/music/b.mp3", "duration": 100},
    ]
    monkeypatch.setattr(core, "scanner", FakeScanner(songs))
    run(core._on_voice_message("dev1", {"query": "播放周杰伦的歌"}))
    assert [s["title"] for s in core.play_state.playlist] == ["晴天"]
    assert played == [("dev1", 0)]


def test_handler_unknown_type_still_respects_tail(voice_env, monkeypatch):
    """未知类型走兜底分支后，公共收尾仍需 mark_query_handled + 结果日志"""
    fake, _ = voice_env
    calls = []

    class _Monitor:
        def mark_query_handled(self, device_id, query):
            calls.append((device_id, query))

        def try_claim_query(self, *args, **kwargs):
            return True

    monkeypatch.setattr(core, "monitor", _Monitor())
    monkeypatch.setattr(
        core.voice_engine, "handle_message",
        lambda query: MatchResult(command=VoiceCommand(type="ghost", keywords=["x"]), keyword="x", argument=""),
    )
    run(core._on_voice_message("dev1", {"query": "幽灵指令"}))
    assert core._last_voice_result == "指令 ghost 暂未实现"
    assert calls == [("dev1", "幽灵指令")]
