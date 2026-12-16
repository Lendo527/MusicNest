"""第七轮第二批 B（R6-B3/B4/B5/B6/B7 + C2/C4/C5）用例（v0.0.98）

覆盖：
  * 在线搜索 offset/has_more 分页契约（假 Provider，不访问网络）；
  * 重复歌曲分组 + 保留建议（只读，不删文件）；
  * 专辑/歌手收藏表迁移与切换、智能歌单规则校验与实时选歌；
  * 备份导出/恢复（manifest 校验、版本不兼容拒绝、非法成员拒绝）；
  * 语音 play_album / 年代风格（注册表 probe + 假设备执行）；
  * 事件面新增 emit 点（音量）与事件 TTS 播报的优先级/静音时段逻辑；
  * HA 文档包含闹钟/下载/音量模板。

全部离线，使用 conftest 的临时目录，不触碰真实 /data、不访问网络。
"""

import asyncio
import base64
import io
import json
import zipfile

import pytest

import app.core as core
import app.download.tracker as tracker
import app.events as events_mod
import app.notify as notify_mod
from app.routers import config as config_router
from app.routers import download as download_router
from app.routers import library as library_router
from app.search.base import SearchProvider, SearchResult


def run(coro):
    return asyncio.run(coro)


# ===== R6-B3: 在线搜索分页 =====

class _PagingProvider(SearchProvider):
    name = "r7fake"

    def __init__(self, total: int = 60):
        self.total = total
        self.calls = []

    async def search(self, keyword, limit=10, search_type="music",
                     skip_formats=False, cookie=""):
        self.calls.append(limit)
        return [
            SearchResult(id=f"{self.name}_{i}", title=f"t{i}", artist="a", album="b",
                         source=self.name, duration=100)
            for i in range(min(limit, self.total))
        ]

    async def get_artist_detail(self, artist_id):
        return {}

    async def get_album_detail(self, album_id):
        return {}


@pytest.fixture
def paging_provider(monkeypatch):
    provider = _PagingProvider()
    monkeypatch.setattr(download_router, "_provider_enabled", lambda name: True)
    monkeypatch.setattr(download_router, "_config_fingerprint", lambda name: "")
    # 端点内部 `from app.search import get_all_providers`，打补丁到模块属性
    import app.search as search_mod
    monkeypatch.setattr(search_mod, "get_all_providers", lambda: {provider.name: provider})
    download_router.clear_search_cache()
    try:
        yield provider
    finally:
        download_router.clear_search_cache()


def test_search_online_pagination_contract(paging_provider):
    first = run(download_router.api_search_online(
        keyword="x", search_type="song", source="r7fake", limit=30, offset=0))
    assert first["code"] == 0
    assert first["offset"] == 0 and first["limit"] == 30
    assert len(first["data"]) == 30
    assert first["has_more"] is True, "还有 30 条未返回，必须提示 has_more"

    second = run(download_router.api_search_online(
        keyword="x", search_type="song", source="r7fake", limit=30, offset=30))
    assert [d["id"] for d in second["data"]] == [f"r7fake_{i}" for i in range(30, 60)]
    assert second["has_more"] is False

    last = run(download_router.api_search_online(
        keyword="x", search_type="song", source="r7fake", limit=30, offset=60))
    assert last["data"] == [] and last["has_more"] is False


def test_search_online_offset_is_clamped(paging_provider):
    res = run(download_router.api_search_online(
        keyword="x", search_type="song", source="r7fake", limit=500, offset=-20))
    assert res["offset"] == 0
    assert res["limit"] == 50, "单页上限仍为 50"


# ===== R6-B4: 重复歌曲检测 =====

def test_duplicates_grouping_and_keep_suggestion(monkeypatch):
    songs = [
        {"title": "晴天", "artist": "周杰伦", "album": "叶惠美", "duration": 269,
         "format": "MP3", "filepath": "/music/a.mp3", "size": 8_000_000, "mtime": 1},
        {"title": "晴天", "artist": "周杰伦", "album": "叶惠美", "duration": 270,
         "format": "FLAC", "filepath": "/music/a.flac", "size": 30_000_000, "mtime": 2},
        {"title": "晴天", "artist": "周杰伦", "album": "叶惠美", "duration": 271,
         "format": "MP3", "filepath": "/music/a2.mp3", "size": 9_000_000, "mtime": 3},
        {"title": "晴天(Live)", "artist": "周杰伦", "album": "演唱会", "duration": 300,
         "format": "MP3", "filepath": "/music/live.mp3", "size": 7_000_000, "mtime": 4},
    ]
    monkeypatch.setattr(core.scanner, "iter_songs", lambda: [dict(s) for s in songs])
    res = run(library_router.api_music_duplicates(limit=10, duration_tolerance=2))
    data = res["data"]
    assert data["group_count"] == 1, "Live 版时长差异大，不应并入同组"
    assert data["duplicate_songs"] == 2
    assert data["auto_delete"] is False
    group = data["groups"][0]
    assert group["count"] == 3
    keep = [it for it in group["items"] if it["suggest_keep"]]
    assert len(keep) == 1 and keep[0]["format"] == "FLAC", "无损/大文件应被建议保留"


# ===== R6-B5: 收藏扩展 + 智能歌单 =====

@pytest.fixture
def temp_db(tmp_path, monkeypatch):
    db = tmp_path / "batch2b.db"
    monkeypatch.setattr(tracker, "DB_PATH", db)
    tracker._close_thread_local_conn()
    tracker.init_db.__wrapped__()
    yield db
    tracker._close_thread_local_conn()


def test_favorite_entity_toggle_and_scope(temp_db):
    assert run(tracker.toggle_favorite_entity("album", "叶惠美")) is True
    assert run(tracker.toggle_favorite_entity("artist", "周杰伦")) is True
    assert [x["name"] for x in run(tracker.get_favorite_entities("album"))] == ["叶惠美"]
    assert [x["name"] for x in run(tracker.get_favorite_entities("artist"))] == ["周杰伦"]
    assert run(tracker.toggle_favorite_entity("album", "叶惠美")) is False
    assert run(tracker.get_favorite_entities("album")) == []
    with pytest.raises(ValueError):
        run(tracker.toggle_favorite_entity("playlist", "x"))


def test_smart_playlist_rules_and_resolution(monkeypatch):
    from app.music.smart_playlist import build_songs, normalize_rules

    rules, err = normalize_rules({"artists": ["周杰伦"], "formats": ["flac"], "limit": 5})
    assert err == "" and rules["limit"] == 5
    assert normalize_rules({"ghost": 1})[1] != ""
    assert normalize_rules({})[1] != "", "空规则必须拒绝（避免命中整个曲库）"
    assert normalize_rules({"min_duration": 300, "max_duration": 100})[1] != ""

    songs = [
        {"title": "A", "artist": "周杰伦", "album": "叶惠美", "format": "FLAC",
         "filepath": "/m/a.flac", "duration": 200, "mtime": 1000},
        {"title": "B", "artist": "周杰伦", "album": "叶惠美", "format": "MP3",
         "filepath": "/m/b.mp3", "duration": 200, "mtime": 2000},
        {"title": "C", "artist": "别人", "album": "x", "format": "FLAC",
         "filepath": "/m/c.flac", "duration": 200, "mtime": 3000},
    ]
    picked = build_songs(rules, songs, now=10_000)
    assert [s["title"] for s in picked] == ["A"]

    fav = build_songs({"favorite_only": True, "limit": 10}, songs,
                      favorite_paths={"/m/b.mp3"}, now=10_000)
    assert [s["title"] for s in fav] == ["B"]

    recent = build_songs({"added_within_days": 1, "limit": 10}, songs, now=3000 + 86400)
    assert {s["title"] for s in recent} == {"C"}

    monkeypatch.setattr(core.scanner, "iter_songs", lambda: [dict(s) for s in songs])
    created = run(library_router.api_smart_playlist_save({
        "name": "测试规则", "rules": {"artists": ["周杰伦"], "limit": 10}}))
    assert created["code"] == 0
    pl_id = created["data"]["id"]
    try:
        resolved = run(library_router.api_smart_playlist_songs(pl_id))
        assert resolved["code"] == 0
        assert {s["title"] for s in resolved["data"]["songs"]} == {"A", "B"}
        assert run(library_router.api_smart_playlist_delete(pl_id))["code"] == 0
        assert all(p["id"] != pl_id for p in core.config.get("smart_playlists", []))
    finally:
        core.config.set("smart_playlists", [
            p for p in core.config.get("smart_playlists", []) if p.get("id") != pl_id
        ])


# ===== R6-B6: 备份 / 恢复 =====

def _read_zip(resp) -> bytes:
    path = getattr(resp, "path", "")
    with open(path, "rb") as f:
        return f.read()


def test_backup_export_and_restore_roundtrip(monkeypatch, tmp_path):
    monkeypatch.setattr(config_router, "_apply_config_side_effects",
                        lambda updates, old: asyncio.sleep(0))

    backup_playlists = list(core.config.get("playlists", []) or [])
    backup_smart = list(core.config.get("smart_playlists", []) or [])
    core.config.set("playlists", [{
        "id": "plbak", "name": "备份歌单", "songs": ["/music/a.mp3"],
        "created_at": "2026-12-16T00:00:00",
    }])
    core.config.set("smart_playlists", [])
    try:
        resp = run(config_router.api_backup_export())
        raw = _read_zip(resp)
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            assert sorted(zf.namelist()) == ["config.yaml", "manifest.json", "musicnest.db"]
            manifest = json.loads(zf.read("manifest.json"))
        assert manifest["format"] == "musicnest-backup"
        assert manifest["app_version"]

        # 模拟恢复前用户又改了歌单：恢复后应回到备份内容
        core.config.set("playlists", [])
        result = run(config_router.api_backup_import({
            "data": base64.b64encode(raw).decode(),
        }))
        assert result["code"] == 0, result
        assert [p["id"] for p in core.config.get("playlists", [])] == ["plbak"]
        assert result["data"]["db_restored"] is True
        assert result["data"]["pre_restore_files"], "恢复前必须自动备份当前状态"
        from app.download.worker import PAUSED
        assert PAUSED is False, "恢复完成后必须恢复下载派发"
    finally:
        core.config.set("playlists", backup_playlists)
        core.config.set("smart_playlists", backup_smart)


def _make_zip(members: dict) -> str:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in members.items():
            zf.writestr(name, content)
    return base64.b64encode(buf.getvalue()).decode()


def test_backup_rejects_incompatible_version_and_extra_members():
    newer = _make_zip({
        "manifest.json": json.dumps({
            "format": "musicnest-backup", "format_version": 1,
            "app_version": "99.0.0", "schema_version": 4,
        }),
        "config.yaml": "debug_logging: true\n",
    })
    assert run(config_router.api_backup_import({"data": newer}))["code"] == 1

    future_schema = _make_zip({
        "manifest.json": json.dumps({
            "format": "musicnest-backup", "format_version": 1,
            "app_version": "0.0.98", "schema_version": 99,
        }),
        "config.yaml": "debug_logging: true\n",
    })
    assert run(config_router.api_backup_import({"data": future_schema}))["code"] == 1

    extra = _make_zip({
        "manifest.json": json.dumps({
            "format": "musicnest-backup", "format_version": 1,
            "app_version": "0.0.97", "schema_version": 1,
        }),
        "config.yaml": "debug_logging: true\n",
        "evil.sh": "rm -rf /",
    })
    res = run(config_router.api_backup_import({"data": extra}))
    assert res["code"] == 1 and "非法文件" in res["msg"]
    assert run(config_router.api_backup_import({"data": base64.b64encode(b"x").decode()}))["code"] == 1


# ===== R6-B7: play_album / 年代风格 =====

@pytest.fixture
def library_songs(monkeypatch):
    songs = [
        {"title": "以父之名", "artist": "周杰伦", "album": "叶惠美", "duration": 340,
         "filepath": "/music/jay1.mp3", "format": "MP3", "mtime": 1},
        {"title": "晴天", "artist": "周杰伦", "album": "叶惠美", "duration": 269,
         "filepath": "/music/jay2.mp3", "format": "MP3", "mtime": 2},
        {"title": "海阔天空", "artist": "Beyond", "album": "1989 经典", "duration": 320,
         "filepath": "/music/b1.mp3", "format": "MP3", "mtime": 3},
    ]
    monkeypatch.setattr(core.scanner, "get_songs",
                        lambda limit=500, offset=0: [dict(s) for s in songs])
    monkeypatch.setattr(core.scanner, "search",
                        lambda kw: [dict(s) for s in songs if kw in s["title"]])
    return songs


def test_probe_play_album(library_songs):
    payload = core._probe_play_album("播放周杰伦的叶惠美")
    assert payload == {"album": "叶惠美", "artist": "周杰伦"}
    assert core._probe_play_album("播放专辑 叶惠美") == {"album": "叶惠美", "artist": ""}
    # 专辑不存在时不得吞掉"播放歌曲"类指令
    assert core._probe_play_album("播放周杰伦的晴天") is None


def test_probe_play_style_decade_and_keyword(library_songs, monkeypatch):
    # 曲库里没有 genre tag，这里用标题/专辑内年份文本推断
    payload = core._probe_play_style("播放80年代的歌")
    assert payload and payload["keyword"].startswith("80")
    assert [s["title"] for s in core._style_tracks("80年代")] == ["海阔天空"]
    # 风格关键词无匹配时返回 None（继续走 play_artist/play_song）
    assert core._probe_play_style("播放摇滚的歌") is None


def test_voice_play_album_executes_on_fake_device(library_songs, monkeypatch):
    calls = []

    class FakeMiot:
        def mark_own_play(self, *a, **kw):
            pass

        async def _ubus_request(self, device_id, method, service, params):
            calls.append("stop")
            return {"code": 0}

        async def stop_all_media(self, *a, **kw):
            calls.append("stop_all")
            return True

    async def _fake_play_on_device(device_id, index):
        calls.append(("play", device_id, index))
        return True

    async def _fake_check_miot():
        return FakeMiot()

    monkeypatch.setattr(core, "miot_client", FakeMiot())
    monkeypatch.setattr(core, "_check_miot", _fake_check_miot)
    monkeypatch.setattr(core, "monitor", None)
    monkeypatch.setattr(core, "_play_on_device", _fake_play_on_device)
    monkeypatch.setattr(core, "_schedule_play_state_save", lambda: None)
    backup_sel = dict(core.config.get("device_selections", {}) or {})
    backup_playlist = list(core.play_state.playlist)
    backup_index = core.play_state.current_index
    backup_device = core.play_state.device_id
    core.config.set("device_selections", {"dev1": True})
    try:
        run(core._on_voice_message("dev1", {"query": "播放周杰伦的叶惠美"}))
        assert [s["title"] for s in core.play_state.playlist] == ["以父之名", "晴天"]
        assert ("play", "dev1", 0) in calls
        assert "stop" in calls, "起播前必须结束压制循环（light stop）"
    finally:
        core.config.set("device_selections", backup_sel)
        core.play_state.playlist = backup_playlist
        core.play_state.current_index = backup_index
        core.play_state.device_id = backup_device


# ===== R6-C2: 新增事件点 =====

def test_volume_change_event_emitted(monkeypatch):
    from types import SimpleNamespace
    captured = []
    monkeypatch.setattr(events_mod, "emit", lambda event, **kw: captured.append((event, kw)))
    monkeypatch.setattr(core, "miot_client", None)
    monkeypatch.setattr(core, "monitor", None)

    result = SimpleNamespace(
        command=SimpleNamespace(param="absolute"),
        argument="60", keyword="音量调到",
    )
    run(core._exec_set_volume("dev1", "音量调到60", result))
    assert any(e == "volume_change" and kw.get("volume") == 60 for e, kw in captured)


def test_download_event_carries_title_for_tts(temp_db):
    run(tracker.add_task("tts_task", "kuwo", "1", "晴天", "周杰伦", "叶惠美"))
    captured = []
    import app.events as ev
    original = ev.emit
    ev.emit = lambda event, **kw: captured.append((event, kw))
    try:
        tracker.update_task_status.__wrapped__("tts_task", "success", file_path="/m/a.mp3")
    finally:
        ev.emit = original
    download = [kw for e, kw in captured if e == "download"]
    assert download and download[0]["title"] == "晴天" and download[0]["artist"] == "周杰伦"


# ===== R6-C4: 事件 → TTS 播报（逻辑级） =====

def test_build_announcement_templates():
    text, priority = notify_mod.build_announcement({
        "event": "download", "status": "success", "title": "晴天", "artist": "周杰伦"})
    assert "晴天" in text and priority == "low"
    assert notify_mod.build_announcement({"event": "download", "status": "canceled"}) is None
    assert notify_mod.build_announcement({"event": "alarm_trigger"}) is None, "闹钟触发不播报"
    text, priority = notify_mod.build_announcement({"event": "device_offline", "name": "客厅"})
    assert priority == "high" and "客厅" in text


def test_quiet_hours_parsing_and_wrap():
    assert notify_mod.parse_quiet_hours("23:00-08:00") == (23 * 60, 8 * 60)
    assert notify_mod.parse_quiet_hours("bad") is None
    from datetime import datetime
    assert notify_mod.in_quiet_hours("23:00-08:00", datetime(2026, 12, 16, 23, 30))
    assert notify_mod.in_quiet_hours("23:00-08:00", datetime(2026, 12, 16, 7, 0))
    assert not notify_mod.in_quiet_hours("23:00-08:00", datetime(2026, 12, 16, 12, 0))
    assert not notify_mod.in_quiet_hours("", datetime(2026, 12, 16, 12, 0))


def test_should_announce_priority_and_playing():
    item = {"event": "download", "status": "success", "title": "x"}
    cfg = {"enabled": True, "events": [], "min_priority": "normal",
           "quiet_hours": "", "skip_when_playing": True}
    ok, reason = notify_mod.should_announce(item, cfg, playing=False)
    assert not ok and reason == "优先级低于阈值"
    cfg["min_priority"] = "low"
    assert notify_mod.should_announce(item, cfg, playing=False)[0] is True
    assert notify_mod.should_announce(item, cfg, playing=True)[1] == "正在播放音乐"
    high = {"event": "device_offline", "name": "客厅"}
    assert notify_mod.should_announce(high, cfg, playing=True)[0] is True, "高优先级可穿透播放中"


# ===== R6-C5: HA 文档 =====

def test_ha_docs_cover_alarm_download_volume():
    from pathlib import Path
    doc = (Path(__file__).resolve().parent.parent / "docs" / "HA-INTEGRATION.md").read_text(
        encoding="utf-8")
    for keyword in ("alarm_trigger", "volume_change", "download", "event_tts"):
        assert keyword in doc, f"HA 文档缺少 {keyword} 相关模板"
