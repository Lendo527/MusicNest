"""R6-B9: 多房间同步播放（fake MIoT，逻辑级；真机时序需手工回归）

覆盖：
  * 默认关闭：status 只回 enabled=false、所有控制接口返回"未开启"、全局 play_state 不变；
  * 分组 CRUD：设备必须已启用、一台设备只能属于一个分组；
  * 组内 play/pause/stop/seek/volume 逐设备下发，每设备独立 PlayState；
  * 单设备 stop 不影响同组其它设备；起播落后补偿 seek（best-effort 对齐）；
  * 拦截观察按设备记录。沙箱无真机，所有断言只针对假设备收到的调用。
"""

import asyncio

import pytest
from fastapi import HTTPException

import app.config as config_mod
import app.core as core
from app.multiroom import MultiRoomError, multiroom


class FakeMiot:
    """最小假设备客户端：按设备记录调用，可指定慢速/失败设备"""

    def __init__(self):
        self.played = {}      # device_id -> [url]
        self.own = []         # (device_id, title, duration)
        self.pauses = []
        self.plays = []
        self.stops = []
        self.volumes = []     # (device_id, volume)
        self.seeks = []       # (device_id, position)
        self.fail_play = set()
        self.slow_play = {}   # device_id -> 秒
        self._api = "play_music_url"

    def mark_own_play(self, device_id="", title=None, duration=None):
        self.own.append((device_id, title, duration))

    async def _record_play(self, device_id, url):
        delay = self.slow_play.get(device_id)
        if delay:
            await asyncio.sleep(delay)
        if device_id in self.fail_play:
            return False
        self.played.setdefault(device_id, []).append(url)
        return True

    async def play_music_url(self, device_id, url):
        return await self._record_play(device_id, url)

    async def play_url(self, device_id, url):
        return await self._record_play(device_id, url)

    async def player_play(self, device_id):
        self.plays.append(device_id)
        return device_id not in self.fail_play

    async def player_pause(self, device_id):
        self.pauses.append(device_id)
        return True

    async def player_stop(self, device_id):
        self.stops.append(device_id)
        return True

    async def set_volume(self, device_id, volume):
        self.volumes.append((device_id, volume))
        return True

    async def seek(self, device_id, position):
        self.seeks.append((device_id, position))
        return True

    async def get_player_status(self, device_id):
        return {"data": {"info": {"status": 0, "play_song_detail": {}}}}


SONGS = [
    {"title": "A", "artist": "x", "filepath": "/music/a.mp3", "duration": 100},
    {"title": "B", "artist": "x", "filepath": "/music/b.mp3", "duration": 120},
    {"title": "C", "artist": "x", "filepath": "/music/c.mp3", "duration": 90},
]


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def mr(monkeypatch):
    """开启多房间 + 假设备环境（结束后完整还原配置与全局播放状态）"""
    fake = FakeMiot()
    monkeypatch.setattr(core, "miot_client", fake)
    monkeypatch.setattr(core, "_ensure_server_host", lambda: "http://192.168.1.10:58092")

    async def _hardware(device_id):
        return ""

    monkeypatch.setattr(core, "_get_device_hardware", _hardware)
    monkeypatch.setattr(core.scanner, "get_index_by_filepath", lambda fp: 0)
    # 后台任务在测试里直接关闭协程，避免 QT 循环外的任务泄漏
    monkeypatch.setattr(
        core, "_create_background_task",
        lambda coro, name="": coro.close(),
    )

    backup_enabled = core.config.get("multiroom_enabled", False)
    backup_groups = core.config.get("multiroom_groups", [])
    backup_selections = core.config.get("device_selections", {})
    backup_playlist = list(core.play_state.playlist)
    backup_index = core.play_state.current_index
    backup_device = core.play_state.device_id
    backup_mode = core.play_state.mode

    core.config.set("device_selections", {"dev1": True, "dev2": True, "dev3": True})
    core.config.set("multiroom_enabled", True)
    core.config.set("multiroom_groups", [])
    core.play_state.playlist = [dict(s) for s in SONGS]
    core.play_state.current_index = 0
    core.play_state.device_id = "dev1"
    core.play_state.mode = core.PlayMode.LIST_LOOP
    multiroom.reset()
    try:
        yield multiroom, fake
    finally:
        core.config.set("multiroom_enabled", backup_enabled)
        core.config.set("multiroom_groups", backup_groups)
        core.config.set("device_selections", backup_selections)
        core.play_state.playlist = backup_playlist
        core.play_state.current_index = backup_index
        core.play_state.device_id = backup_device
        core.play_state.mode = backup_mode
        multiroom.reset()


def _make_group(m, devices=("dev1", "dev2"), name="客厅"):
    return m.save_group({"name": name, "devices": list(devices)})


# ===== 默认关闭：行为完全不变 =====

def test_multiroom_config_defaults_and_validation():
    assert core.DEFAULT_CONFIG["multiroom_enabled"] is False
    assert core.DEFAULT_CONFIG["multiroom_groups"] == []
    assert core.DEFAULT_CONFIG["multiroom_sync_interval"] == 5
    assert "multiroom_groups" in config_mod.CONFIG_WRITE_BLOCKED_KEYS
    core._validate_config_updates({"multiroom_enabled": True, "multiroom_sync_interval": 10})
    with pytest.raises(HTTPException):
        core._validate_config_updates({"multiroom_enabled": 1})
    with pytest.raises(HTTPException):
        core._validate_config_updates({"multiroom_sync_interval": 1})


def test_disabled_status_and_controls_are_inert(monkeypatch):
    backup = core.config.get("multiroom_enabled", False)
    core.config.set("multiroom_enabled", False)
    before = (
        list(core.play_state.playlist), core.play_state.current_index,
        core.play_state.device_id, core.play_state.is_playing,
    )
    try:
        status = multiroom.status()
        assert status["enabled"] is False
        assert status["groups"] == [] and status["states"] == []
        assert multiroom.groups() == []
        with pytest.raises(MultiRoomError):
            run(multiroom.play("any"))
        with pytest.raises(MultiRoomError):
            multiroom.save_group({"name": "x", "devices": ["dev1"]})
        # 关闭时不会创建任何设备状态
        assert multiroom.get_state("dev1") is None
        # 全局播放状态不被触碰
        assert (
            list(core.play_state.playlist), core.play_state.current_index,
            core.play_state.device_id, core.play_state.is_playing,
        ) == before
    finally:
        core.config.set("multiroom_enabled", backup)


def test_disabled_api_returns_not_enabled():
    """接口层：关闭时状态接口只回 enabled=false，控制接口拒绝执行"""
    from app.main import app
    from app.routers import multiroom as mr_router

    rec = core.config.get("multiroom_enabled", False)
    core.config.set("multiroom_enabled", False)
    try:
        data = run(mr_router.api_multiroom_status())
        assert data["code"] == 0 and data["data"]["enabled"] is False
        r = run(mr_router.api_multiroom_play({"group_id": "g1"}))
        assert r["code"] == 1 and "未开启" in r["msg"]
        r = run(mr_router.api_multiroom_volume({"group_id": "g1", "volume": 30}))
        assert r["code"] == 1 and "未开启" in r["msg"]
        assert core.config.get("multiroom_enabled", False) is False
    finally:
        core.config.set("multiroom_enabled", rec)
    # 路由面存在（关闭时也不隐藏接口，前端据 enabled 字段隐藏 UI）
    paths = app.openapi().get("paths", {})
    for path in (
        "/api/multiroom/status", "/api/multiroom/groups", "/api/multiroom/play",
        "/api/multiroom/pause", "/api/multiroom/stop", "/api/multiroom/seek",
        "/api/multiroom/volume",
    ):
        assert path in paths, path


# ===== 分组校验 =====

def test_group_requires_enabled_devices(mr):
    m, _ = mr
    core.config.set("device_selections", {"dev1": True, "dev2": False})
    with pytest.raises(MultiRoomError):
        m.save_group({"name": "含未启用设备", "devices": ["dev1", "dev2"]})
    with pytest.raises(MultiRoomError):
        m.save_group({"name": "", "devices": ["dev1"]})
    with pytest.raises(MultiRoomError):
        m.save_group({"name": "空设备", "devices": []})


def test_device_cannot_belong_to_two_groups(mr):
    m, _ = mr
    g1 = _make_group(m, ["dev1", "dev2"])
    with pytest.raises(MultiRoomError):
        m.save_group({"name": "第二组", "devices": ["dev2", "dev3"]})
    # 更新自己那一组（同一设备 + 新增）应允许
    updated = m.save_group({"id": g1["id"], "name": "客厅+书房", "devices": ["dev1", "dev2", "dev3"]})
    assert updated["name"] == "客厅+书房"
    assert len(m.groups()) == 1
    assert m.delete_group(g1["id"])["deleted"] is True
    assert m.groups() == []


# ===== 组内同步 =====

def test_group_play_dispatches_to_each_device_with_independent_state(mr):
    m, fake = mr
    group = _make_group(m)
    data = run(m.play(group["id"], index=1))
    assert sorted(data["started"]) == ["dev1", "dev2"]
    assert data["failed"] == []
    assert set(fake.played) == {"dev1", "dev2"}
    for did in ("dev1", "dev2"):
        st = m.get_state(did)
        assert st.play.current_index == 1
        assert st.play.is_playing is True
        assert st.play.current_song()["title"] == "B"
        assert st.play.mode == core.PlayMode.LIST_LOOP
        assert st.fingerprint.startswith("B|")
    # 全局单设备状态完全没有被改写
    assert core.play_state.current_index == 0
    assert core.play_state.playlist[0]["title"] == "A"

    # 单设备覆盖：只改 dev2 的索引，dev1 保持独立
    run(m.play(group["id"], index=2, device_id="dev2"))
    assert m.get_state("dev1").play.current_index == 1
    assert m.get_state("dev2").play.current_index == 2


def test_group_pause_resume_stop_volume_seek(mr):
    m, fake = mr
    group = _make_group(m)
    run(m.play(group["id"], index=0))
    fake.pauses.clear()

    paused = run(m.pause(group["id"]))
    assert sorted(paused["paused"]) == ["dev1", "dev2"]
    assert sorted(fake.pauses) == ["dev1", "dev2"]
    assert all(not m.get_state(d).play.is_playing for d in ("dev1", "dev2"))

    resumed = run(m.play(group["id"]))
    assert resumed["resumed"] is True
    assert sorted(resumed["started"]) == ["dev1", "dev2"]
    assert all(m.get_state(d).play.is_playing for d in ("dev1", "dev2"))

    vol = run(m.set_volume(group["id"], 31))
    assert sorted(vol["applied"]) == ["dev1", "dev2"]
    assert set(fake.volumes) == {("dev1", 31), ("dev2", 31)}
    assert m.get_state("dev1").play.volume == 31

    seek = run(m.seek(group["id"], 20))
    assert sorted(seek["seeked"]) == ["dev1", "dev2"]
    assert ("dev1", 20) in fake.seeks and ("dev2", 20) in fake.seeks

    stopped = run(m.stop(group["id"]))
    assert sorted(stopped["stopped"]) == ["dev1", "dev2"]
    assert sorted(fake.stops) == ["dev1", "dev2"]
    assert all(not m.get_state(d).play.is_playing for d in ("dev1", "dev2"))


def test_stop_one_device_does_not_stop_others(mr):
    m, fake = mr
    group = _make_group(m)
    run(m.play(group["id"], index=0))
    fake.stops.clear()

    data = run(m.stop(group["id"], device_id="dev1"))
    assert data["stopped"] == ["dev1"]
    assert fake.stops == ["dev1"]
    assert m.get_state("dev1").play.is_playing is False
    # 同组另一台仍在播放，且没有被下发停止
    assert m.get_state("dev2").play.is_playing is True
    assert "dev2" not in fake.stops


def test_partial_failure_is_best_effort(mr):
    m, fake = mr
    fake.fail_play.add("dev2")
    group = _make_group(m)
    data = run(m.play(group["id"], index=0))
    assert data["started"] == ["dev1"]
    assert [f["device_id"] for f in data["failed"]] == ["dev2"]
    assert m.get_state("dev1").play.is_playing is True
    assert m.get_state("dev2").play.is_playing is False
    assert m.get_state("dev2").last_error


def test_play_aligns_slow_device_with_seek(mr):
    m, fake = mr
    fake.slow_play["dev2"] = 1.3
    group = _make_group(m)
    data = run(m.play(group["id"], index=0))
    assert sorted(data["started"]) == ["dev1", "dev2"]
    assert "dev2" in data["aligned"], f"落后设备应补发 seek: {data}"
    assert any(did == "dev2" and pos >= 1 for did, pos in fake.seeks)


def test_intercept_note_is_per_device(mr):
    m, _ = mr
    group = _make_group(m)
    run(m.play(group["id"], index=0))
    m.note_intercept("dev1", "播放晴天")
    st1 = m.get_state("dev1")
    st2 = m.get_state("dev2")
    assert st1.intercept_count == 1
    assert st1.last_intercept_query == "播放晴天"
    assert st1.play.is_playing is False
    assert st1.fingerprint == ""
    assert st2.intercept_count == 0
    assert st2.play.is_playing is True


def test_group_with_all_devices_disabled_is_rejected(mr):
    m, _ = mr
    group = _make_group(m)
    core.config.set("device_selections", {"dev1": False, "dev2": False})
    with pytest.raises(MultiRoomError):
        run(m.play(group["id"], index=0))


def test_seek_clamps_to_duration_and_invalid_input(mr):
    m, fake = mr
    group = _make_group(m, ["dev1"])
    run(m.play(group["id"], index=0))  # duration=100
    run(m.seek(group["id"], 999))
    assert ("dev1", 100) in fake.seeks
    with pytest.raises(MultiRoomError):
        run(m.seek(group["id"], True))


# ===== 语音“全屋播放/停止”（可选类型，默认无关键词） =====

def test_multiroom_voice_types_registered():
    assert "multiroom_play" in core.VOICE_TYPE_META
    assert "multiroom_stop" in core.VOICE_TYPE_META
    assert core._VOICE_EXEC_HANDLERS["multiroom_play"] is core._exec_multiroom_play
    assert core._VOICE_EXEC_HANDLERS["multiroom_stop"] is core._exec_multiroom_stop


def test_multiroom_voice_handlers_are_inert_when_disabled():
    backup = core.config.get("multiroom_enabled", False)
    core.config.set("multiroom_enabled", False)
    try:
        assert run(core._exec_multiroom_play("dev1", "全屋播放", None)) == "多房间同步未开启"
        assert run(core._exec_multiroom_stop("dev1", "全屋停止", None)) == "多房间同步未开启"
    finally:
        core.config.set("multiroom_enabled", backup)


def test_multiroom_voice_handlers_dispatch_all_groups(mr):
    m, fake = mr
    _make_group(m, ["dev1", "dev2"])
    text = run(core._exec_multiroom_play("dev1", "全屋播放", None))
    assert "2" in text
    assert set(fake.played) == {"dev1", "dev2"}
    text = run(core._exec_multiroom_stop("dev1", "全屋停止", None))
    assert "2" in text
    assert set(fake.stops) == {"dev1", "dev2"}
