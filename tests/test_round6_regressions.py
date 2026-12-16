"""第 6 轮回归护栏：Provider 初始化/同名护栏、配置脱敏、健康度口径、
本机播放状态回写、歌词时间标签归一化、音源启停、Provider 调用点迁移、
配置键一致性、路由契约。

全部用例只依赖进程内假对象/临时目录，不访问外网，也不需要真机。
"""

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

import app.core as core
from app.config import DEFAULT_CONFIG
from app.music.lyrics import format_lrc_timestamp, parse_lrc
from app.routers import config as config_router
from app.routers import download as download_router
from app.routers import library as library_router
from app.routers import player as player_router
from app.search.base import SearchProvider, SearchResult

ROOT = Path(__file__).resolve().parents[1]


def run(coro):
    import asyncio
    return asyncio.run(coro)


class _FakeProvider(SearchProvider):
    """通用假音源：记录调用并按需返回固定结果"""

    def __init__(self, name="fakeunit", results=None, download_url=None,
                 tracks=None, album=None):
        self._name = name
        self._results = results or []
        self._download_url = download_url
        self._tracks = tracks or []
        self._album = album or {}
        self.calls = []

    @property
    def name(self):
        return self._name

    @property
    def capabilities(self):
        return {"formats": ["128k"], "lyrics": False, "playlist": True,
                "album": True, "artist": True, "needs_cookie": False}

    async def search(self, keyword, limit=10, search_type="music",
                     skip_formats=False, cookie=""):
        self.calls.append(("search", keyword))
        return list(self._results)

    async def get_artist_detail(self, artist_id):
        return {}

    async def get_album_detail(self, album_id):
        self.calls.append(("album", album_id))
        return self._album

    async def get_download_url(self, music_id, quality="flac", cookie=""):
        self.calls.append(("download_url", music_id, quality))
        return self._download_url

    async def playlist_tracks(self, playlist_id, cookie=""):
        self.calls.append(("playlist_tracks", playlist_id))
        return list(self._tracks)


# ===== R6-01/A1: 内置 Provider 初始化 + 同名覆盖护栏 =====

def test_builtin_providers_survive_plugin_loaded_first(monkeypatch):
    """插件先加载（注册表为空时）也必须补齐内置 kuwo/netease"""
    import app.search as search_mod

    monkeypatch.setattr(search_mod, "_PROVIDERS", {})
    monkeypatch.setattr(search_mod, "_BUILTIN_INSTANCES", {})
    plugin = _FakeProvider(name="earlyplugin")
    search_mod.register_provider(plugin)      # 模拟插件先加载

    providers = search_mod.get_all_providers()
    assert {"kuwo", "netease"} <= set(providers), "插件先加载后内置音源不能缺失"
    assert providers["earlyplugin"] is plugin
    assert search_mod.get_provider("kuwo") is not None


def test_plugin_cannot_override_builtin_name(monkeypatch):
    """插件把 name 写成 kuwo 时必须被拒绝，内置实现保持不变"""
    import app.search as search_mod

    builtin = search_mod.get_all_providers()["kuwo"]
    shadow = _FakeProvider(name="kuwo")
    search_mod.register_provider(shadow)
    assert search_mod.get_all_providers()["kuwo"] is builtin


def test_plugin_manager_rejects_builtin_name(tmp_path, monkeypatch):
    """R6-01: load_plugin 不实例化内置同名 Provider，也不注册到注册中心"""
    import app.search as search_mod
    import app.search.plugins as plugins_pkg
    from app.search import plugin_manager as pm_mod

    (tmp_path / "shadow_kuwo.py").write_text(
        "from app.search.base import SearchProvider\n\n"
        "class ShadowKuwo(SearchProvider):\n"
        "    @property\n"
        "    def name(self):\n"
        "        return 'kuwo'\n\n"
        "    async def search(self, keyword, limit=10, search_type='music', "
        "skip_formats=False, cookie=''):\n"
        "        return []\n\n"
        "    async def get_artist_detail(self, artist_id):\n"
        "        return {}\n\n"
        "    async def get_album_detail(self, album_id):\n"
        "        return {}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(plugins_pkg, "__path__", [str(tmp_path)] + list(plugins_pkg.__path__))
    builtin = search_mod.get_all_providers()["kuwo"]
    pm = pm_mod.PluginManager(plugins_dir=str(tmp_path))
    assert pm.load_plugin("shadow_kuwo") is False, "同名内置音源的插件必须被拒绝"
    assert "kuwo" not in pm.get_all_providers()
    assert search_mod.get_all_providers()["kuwo"] is builtin


def test_builtin_provider_cannot_be_unregistered():
    """卸载保护：unregister_provider 不能移除内置音源"""
    import app.search as search_mod

    builtin = search_mod.get_all_providers()["kuwo"]
    search_mod.unregister_provider("kuwo")
    assert search_mod.get_all_providers()["kuwo"] is builtin


# ===== R6-02: webhook_secret 脱敏 =====

def test_webhook_secret_is_redacted_and_blank_does_not_overwrite():
    import yaml

    backup = dict(core.config.get_all())
    try:
        core.config.set("webhook_secret", "top-secret-signing-key")
        data = run(config_router.api_get_config())["data"]
        assert data["webhook_secret"] == ""
        assert data["webhook_secret_set"] is True

        export = run(config_router.api_config_export())
        body = export.body.decode("utf-8")
        assert "top-secret-signing-key" not in body
        assert "webhook_secret_set" not in yaml.safe_load(body)

        # 前端回传脱敏配置（空值/哨兵）不得清空已存密钥
        run(config_router.api_config({"webhook_secret": ""}))
        assert core.config.get("webhook_secret") == "top-secret-signing-key"
        run(config_router.api_config({"webhook_secret": core._COOKIE_SENTINEL}))
        assert core.config.get("webhook_secret") == "top-secret-signing-key"
        # 显式新值仍然生效
        run(config_router.api_config({"webhook_secret": "new-key"}))
        assert core.config.get("webhook_secret") == "new-key"
    finally:
        core.config.set("webhook_secret", backup.get("webhook_secret", ""))


# ===== R6-03: 健康度全 stale 口径 =====

def test_sources_health_all_stale_uses_last_probe_at(monkeypatch):
    from app.search import netease

    gateways = [{
        "url": "https://gw.example", "healthy": False, "state": "stale",
        "fail_count": 0, "cookie_allowed": True, "last_fail_at": None,
        "last_ok_at": None, "last_probe_at": 1700000000.0, "cooldown_until": None,
    }]
    monkeypatch.setattr(netease, "get_gateway_status", lambda: gateways)
    data = run(config_router.api_sources_health())["data"]["netease"]
    assert data["available"] == 0
    assert data["stale"] == 1
    assert data["failed"] == 0
    assert data["last_probe_at"] == 1700000000.0


def test_sources_health_reports_disabled_netease(monkeypatch):
    backup = dict(core.config.get("netease", {}) or {})
    try:
        core.config.set("netease", {**backup, "enabled": False})
        data = run(config_router.api_sources_health())["data"]["netease"]
        assert data["enabled"] is False
    finally:
        core.config.set("netease", backup)


# ===== R6-04/R6-06: state 默认窗口 + 本机播放状态回写 =====

def test_local_state_syncs_index_playing_and_volume(monkeypatch):
    monkeypatch.setattr(core, "_schedule_play_state_save", lambda: None)
    backup = (
        list(core.play_state.playlist), core.play_state.current_index,
        core.play_state.is_playing, core.play_state.volume,
    )
    try:
        core.play_state.playlist = [
            {"_idx": 10, "title": "A", "filepath": "/music/a.mp3", "duration": 100},
            {"_idx": 11, "title": "B", "filepath": "/music/b.mp3", "duration": 120},
        ]
        core.play_state.current_index = None
        core.play_state.is_playing = False

        res = run(player_router.api_player_local_state(
            {"song_index": 11, "is_playing": True, "volume": 30}
        ))
        assert res["code"] == 0
        assert core.play_state.current_index == 1
        assert core.play_state.is_playing is True
        assert core.play_state.volume == 30
        state = run(player_router.api_player_state())["data"]
        assert state["current_index"] == 1
        assert state["song"]["_idx"] == 11
        assert state["duration"] == 120

        # 队列里没有的歌曲/非法类型都要明确报错，不能静默改状态
        assert run(player_router.api_player_local_state({"song_index": 999}))["code"] == 1
        assert run(player_router.api_player_local_state({"song_index": True}))["code"] == 1
        assert run(player_router.api_player_local_state({"volume": "loud"}))["code"] == 1
        assert run(player_router.api_player_local_state({"is_playing": "yes"}))["code"] == 1
    finally:
        (core.play_state.playlist, core.play_state.current_index,
         core.play_state.is_playing, core.play_state.volume) = backup


# ===== 优化 R6-03: 酷我歌词时间标签归一化 =====

def test_parse_lrc_accepts_plain_seconds():
    lines = parse_lrc("[0.0]第一句\n[12.34]第二句\n[ti:标题]")
    assert lines[0] == (0.0, "第一句")
    assert lines[1][0] == pytest.approx(12.34)
    assert format_lrc_timestamp(0) == "[00:00.00]"
    assert format_lrc_timestamp(65.5) == "[01:05.50]"
    assert format_lrc_timestamp("bad") == "[00:00.00]"


def test_kuwo_lyrics_are_normalized_to_standard_lrc(monkeypatch):
    from app.search import kuwo

    class _Resp:
        def json(self):
            return {"status": 200, "data": {"lrclist": [
                {"time": "0.0", "lineLyric": "第一句"},
                {"time": "12.34", "lineLyric": "第二句"},
            ]}}

    class _Client:
        async def get(self, *args, **kwargs):
            return _Resp()

    async def _fake_client(timeout=10.0):
        return _Client()

    monkeypatch.setattr(kuwo, "_get_client", _fake_client)
    lrc = run(kuwo.KuwoProvider().get_lyrics("228908"))
    assert lrc.startswith("[00:00.00]第一句")
    assert "[00:12.34]第二句" in lrc
    # 归一化后必须能被标准解析器识别（旧格式 [0.0] 会被整首丢弃）
    assert len(parse_lrc(lrc)) == 2


# ===== 优化 R6-08: netease.enabled 真正生效 =====

def test_search_skips_disabled_netease(monkeypatch):
    import app.search as search_mod

    fake = _FakeProvider(
        name="kuwo",
        results=[SearchResult(id="kuwo_1", title="歌", artist="人", album="专", source="kuwo")],
    )
    monkeypatch.setitem(search_mod._PROVIDERS, "kuwo", fake)
    backup = dict(core.config.get("netease", {}) or {})
    core.config.set("netease", {**backup, "enabled": False})
    try:
        res = run(download_router.api_search_online(
            keyword="停用音源测试", source="all", limit=3,
        ))
        assert len(res["data"]) == 1
        assert all(e.get("source") != "netease" for e in res.get("errors", []))

        explicit = run(download_router.api_search_online(
            keyword="停用音源测试", source="netease", limit=3,
        ))
        assert explicit["code"] == 1
        assert "停用" in explicit["msg"]

        provs = run(download_router.api_search_providers())["data"]
        assert next(p for p in provs if p["name"] == "netease")["enabled"] is False
    finally:
        core.config.set("netease", backup)
        download_router.clear_search_cache()


# ===== R6-A3: 下载/歌单/专辑/试听调用点走 Provider =====

def test_download_worker_uses_provider_download_url(monkeypatch):
    import app.search as search_mod
    from app.download import worker as worker_mod

    provider = _FakeProvider(name="plugsrc", download_url="http://example.com/x.flac")
    monkeypatch.setitem(search_mod._PROVIDERS, "plugsrc", provider)

    monkeypatch.setattr(core.config, "get", core.config.get)  # 保持真实配置读取
    backup_music = core.config.get("music_path", "/music")

    async def _mark_loading(task_id):
        return True

    downloaded = {}

    async def _fake_download_file(url, dest, task_id="", timeout=120.0):
        downloaded["url"] = url
        return False

    async def _noop_status(*args, **kwargs):
        return None

    async def _noop_format(*args, **kwargs):
        return None

    monkeypatch.setattr(worker_mod, "mark_loading", _mark_loading)
    monkeypatch.setattr(worker_mod, "_download_file", _fake_download_file)
    monkeypatch.setattr(worker_mod, "update_task_status", _noop_status)
    monkeypatch.setattr(worker_mod, "update_task_format", _noop_format)
    task = SimpleNamespace(
        task_id="t_plug_1", source="plugsrc", music_id="42", title="歌",
        artist="人", album="专", cover_url="", format_type="flac",
    )
    try:
        assert run(worker_mod._process_task(task)) is False
    finally:
        core.config.set("music_path", backup_music)
    assert ("download_url", "42", "flac") in provider.calls
    assert downloaded["url"] == "http://example.com/x.flac"


def test_playlist_tracks_helper_uses_provider(monkeypatch):
    import app.search as search_mod

    tracks = [SearchResult(id="plugsrc_1", title="A", artist="x", album="y", source="plugsrc")]
    provider = _FakeProvider(name="plugsrc", tracks=tracks)
    monkeypatch.setitem(search_mod._PROVIDERS, "plugsrc", provider)

    got, err = run(download_router._provider_playlist_tracks("plugsrc", "777"))
    assert err == ""
    assert [t.id for t in got] == ["plugsrc_1"]
    assert ("playlist_tracks", "777") in provider.calls


def test_playlist_tracks_helper_rejects_unsupported_provider(monkeypatch):
    import app.search as search_mod

    class _NoPlaylist(_FakeProvider):
        @property
        def capabilities(self):
            return {"playlist": False}

    monkeypatch.setitem(search_mod._PROVIDERS, "noplaylist", _NoPlaylist(name="noplaylist"))
    got, err = run(download_router._provider_playlist_tracks("noplaylist", "1"))
    assert got == []
    assert "不支持" in err


def test_album_download_uses_provider(monkeypatch):
    import app.search as search_mod

    tracks = [SearchResult(id="plugsrc_1", title="A", artist="x", album="y", source="plugsrc")]
    provider = _FakeProvider(name="plugsrc", album={"name": "专辑", "tracks": tracks})
    monkeypatch.setitem(search_mod._PROVIDERS, "plugsrc", provider)
    added = []

    async def _fake_add_task(**kwargs):
        added.append(kwargs)

    monkeypatch.setattr(download_router, "add_task", _fake_add_task)
    res = run(download_router.api_download_album(
        {"source": "plugsrc", "album_id": "9", "format_type": "320k"}
    ))
    assert res["code"] == 0
    assert res["data"]["count"] == 1
    assert ("album", "9") in provider.calls
    assert added[0]["music_id"] == "1"


def test_preview_resolve_uses_provider_for_unknown_source(monkeypatch):
    import app.search as search_mod

    provider = _FakeProvider(name="plugsrc", download_url="http://example.com/preview.mp3")
    monkeypatch.setitem(search_mod._PROVIDERS, "plugsrc", provider)
    res = run(library_router.api_music_preview_resolve(
        source="plugsrc", music_id="plugsrc_5", quality="128k",
    ))
    assert res["code"] == 0
    assert res["data"]["url"] == "http://example.com/preview.mp3"
    assert ("download_url", "5", "128k") in provider.calls


def test_playlist_sync_worker_calls_provider(monkeypatch):
    """R6-A3: 歌单同步后台任务对插件音源走 Provider.playlist_tracks"""
    import asyncio
    import app.search as search_mod
    from app.download import worker as worker_mod

    provider = _FakeProvider(name="plugsrc", tracks=[])
    monkeypatch.setitem(search_mod._PROVIDERS, "plugsrc", provider)
    backup = list(core.config.get("playlist_sync", []) or [])
    core.config.set("playlist_sync", [{
        "source": "plugsrc", "id": "888", "name": "插件歌单", "enabled": True,
    }])

    class _Scanner:
        def search(self, keyword):
            return []

    monkeypatch.setattr(worker_mod, "_external_scanner", _Scanner())
    monkeypatch.setattr(worker_mod, "RUNNING", True)

    async def _scenario():
        task = asyncio.create_task(worker_mod.playlist_sync_worker(0))
        await asyncio.sleep(0.1)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    try:
        run(_scenario())
    finally:
        core.config.set("playlist_sync", backup)
    assert ("playlist_tracks", "888") in provider.calls


# ===== R6-A4: 配置键一致性 =====

_ALLOWED_EXTRA_CONFIG_KEYS = {
    # 历史/派生键：读取时允许，但不属于 DEFAULT_CONFIG（写入口径由校验器拦截）
    "_auth_lp_url", "_auth_device_id", "netease_cookie",
    "_device_autoselect_done", "_device_autoselect_user_id", "miot_pass_token",
}


def test_all_config_get_keys_exist_in_default_config():
    keys = set()
    for path in (ROOT / "app").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "get"
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "config"
                    and node.args and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)):
                keys.add(node.args[0].value)
    missing = sorted(k for k in keys
                     if k not in DEFAULT_CONFIG and k not in _ALLOWED_EXTRA_CONFIG_KEYS)
    assert not missing, f"配置键拼写不一致（DEFAULT_CONFIG 中不存在）: {missing}"


def test_get_config_payload_is_postable(monkeypatch):
    """GET /api/config 的派生字段不能污染配置，且整体可原样 POST 回去"""
    data = run(config_router.api_get_config())["data"]
    derived = {"version", "netease_cookie_set", "webhook_secret_set"}
    assert derived <= set(data)
    payload = {k: v for k, v in data.items() if k not in derived}
    assert set(payload) <= set(DEFAULT_CONFIG)
    core._validate_config_updates(payload)


# ===== R6-C3: Webhook 投递可观测性 =====

def test_events_status_exposes_webhook_stats():
    from app import events

    events.reset_stats()
    data = run(config_router.api_events_status())["data"]
    assert {"queued", "delivered", "failed", "dropped", "last_error",
            "queue_size", "subscribers"} <= set(data)


def test_webhook_failure_is_recorded(monkeypatch):
    from app import events

    events.reset_stats()
    monkeypatch.setattr(events, "_webhook_config", lambda: {
        "enabled": True, "url": "http://192.168.1.10/hook", "secret": "",
        "events": [], "allow_loopback": False,
    })
    monkeypatch.setattr(events, "validate_webhook_url", lambda *a, **k: True)

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, *args, **kwargs):
            raise RuntimeError("boom")

    monkeypatch.setattr(events.httpx, "AsyncClient", lambda **kwargs: _Client())
    assert run(events._post_webhook({"event": "probe", "ts": 0})) is False
    st = events.get_status()
    assert st["failed"] == 1
    assert "boom" in st["last_error"]


# ===== R6-A12: 路由契约 =====

def test_critical_routes_registered():
    from app.main import app as fastapi_app

    # 用 OpenAPI schema 收集（不同 FastAPI 版本对 include_router 的内部结构不同）
    paths = set(fastapi_app.openapi().get("paths", {}))
    required = {
        "/api/status", "/api/config", "/api/config/export", "/api/config/import",
        "/api/player/state", "/api/player/local-state", "/api/player/play",
        "/api/player/playlist", "/api/search/online", "/api/search/providers",
        "/api/sources/health", "/api/alarm", "/api/events", "/api/events/status",
    }
    missing = sorted(p for p in required if p not in paths)
    assert not missing, f"关键路由缺失: {missing}"


# ===== R6-03(优化): 健康度前端三态（源码护栏）=====

def test_health_ui_has_all_stale_and_disabled_states():
    # R6-A11: 前端拆成 ESM 模块后，源码护栏扫全部模块
    js_dir = ROOT / "app" / "static" / "js"
    src = "\n".join(p.read_text(encoding="utf-8") for p in sorted(js_dir.rglob("*.js")))
    assert "allStale" in src, "健康度需要区分'全部未验证'与'全部不可用'"
    assert "已停用" in src, "netease.enabled=false 时前端要显示已停用"
