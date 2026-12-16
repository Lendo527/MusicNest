"""第 5 轮回归护栏：封面、播放顺序、缓存、参数校验、能力表、事件出口

这些用例只依赖进程内假对象/临时目录，不访问外网，也不需要真机。
"""

import ast
import asyncio
import shutil
import subprocess
import time
from pathlib import Path

import pytest

import app.core as core
from app import events
from app.engine.monitor import ConversationMonitor
from app.routers import download as download_router
from app.routers import library as library_router
from app.routers import player as player_router
from app.routers import voice as voice_router
from app.search import get_all_providers, register_provider, unregister_provider
from app.search.base import ProviderUnavailable, SearchProvider, SearchResult

ROOT = Path(__file__).resolve().parents[1]


def core_source_files():
    """R6-A10: core 拆分后，运行时代码分散在 app/core.py 与 app/core_*.py"""
    return sorted((ROOT / "app").glob("core*.py"))


def core_source_trees():
    return [(p.name, ast.parse(p.read_text(encoding="utf-8"))) for p in core_source_files()]


def callee_name(node):
    """取调用名：兼容 `f(...)` 与拆分后的 `_core.f(...)` 两种写法"""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def run(coro):
    return asyncio.run(coro)


# ===== P0: 封面缓存 =====

def test_cover_extract_uses_jpg_extension_and_succeeds(tmp_path, monkeypatch):
    """R5-01: 临时文件必须是 .jpg（ffmpeg 靠扩展名/muxer 推断容器）

    R6-05: 缺 ffmpeg 不再静默 skip（否则等于没有护栏），CI 已安装 ffmpeg。
    """
    if not shutil.which("ffmpeg"):
        pytest.fail("缺少 ffmpeg，无法验证封面提取（CI 需安装 ffmpeg）")
    src = tmp_path / "cover.mp3"
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", "color=c=red:s=64x64:d=1",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
        "-map", "0:v", "-map", "1:a", "-c:v", "mjpeg", "-c:a", "libmp3lame",
        "-id3v2_version", "3", "-frames:v", "1", str(src),
    ]
    if subprocess.run(cmd, capture_output=True).returncode != 0:
        pytest.fail("当前 ffmpeg 缺少 libmp3lame，无法验证封面提取（CI 需安装完整 ffmpeg）")

    cache_dir = tmp_path / "cover_cache"
    monkeypatch.setattr(core, "_COVER_CACHE_DIR", cache_dir)

    class _Scanner:
        def get_songs(self, limit=1, offset=0):
            return [{"filepath": str(src)}] if offset == 0 else []

    monkeypatch.setattr(library_router, "scanner", _Scanner())
    resp = run(library_router.api_music_cover(0))
    assert resp.status_code == 200, "封面请求不应失败（旧实现会因 .part 后缀必然 500/降级）"
    # FileResponse 不暴露 body，直接校验落盘缓存内容
    jpgs = list(cache_dir.glob("*.jpg"))
    assert jpgs, "应生成 jpg 缓存"
    assert jpgs[0].read_bytes()[:2] == b"\xff\xd8", "缓存内容应为 JPEG"
    assert not list(cache_dir.glob("*.nocover")), "成功提取后不应写 .nocover"
    assert not list(cache_dir.glob("*.part")), "不应残留临时文件"


def test_purge_legacy_cover_markers(tmp_path):
    """R5-07: 旧版本 .nocover/.meta（无 v2 前缀）启动时清理，v2 保留"""
    old_meta = tmp_path / "old.meta"
    old_meta.write_text("1700000000:123", encoding="utf-8")
    (tmp_path / "old.nocover").write_text("", encoding="utf-8")
    new_meta = tmp_path / "new.meta"
    new_meta.write_text(f"{core._COVER_CACHE_VERSION}:1:2", encoding="utf-8")
    (tmp_path / "new.nocover").write_text("", encoding="utf-8")
    (tmp_path / "new.jpg").write_bytes(b"jpeg")

    removed = core._purge_legacy_cover_markers(tmp_path)
    assert removed == 1
    assert not old_meta.exists() and not (tmp_path / "old.nocover").exists()
    assert new_meta.exists() and (tmp_path / "new.nocover").exists()


# ===== P1: 压制块内不能下发 play =====

def test_no_play_call_inside_suppress_block():
    """R5-02/R6-05: 压制块内不得在 stop 之前下发 play

    `async with _suppress_native(...)` 的 __aexit__ 会再发一批 stop；
    如果 play 在块内且早于 stop，最后一批 stop 会把刚起播的闹钟/切歌停掉。
    护栏覆盖 _play_on_device / _play_song_list_on_device / _play_with_verify /
    _play_online_song（后者传 suppress= 时由它自己负责 stop→play 顺序）。
    R6-A10: core 拆分为 app/core*.py 后改为扫描全部 core 源码，护栏不缩水。
    """
    play_names = ("_play_on_device", "_play_song_list_on_device",
                  "_play_with_verify", "_play_online_song")
    offenders = []
    scanned = 0
    for fname, tree in core_source_trees():
        for node in ast.walk(tree):
            if not isinstance(node, ast.AsyncWith):
                continue
            is_suppress = any(
                isinstance(item.context_expr, ast.Call)
                and callee_name(item.context_expr.func) == "_suppress_native"
                for item in node.items
            )
            if not is_suppress:
                continue
            scanned += 1
            stop_lines = []   # `await suppressor.stop()` 的位置
            play_lines = []   # 真正下发 play 的位置
            for child in ast.walk(node):
                if isinstance(child, ast.Call):
                    name = callee_name(child.func)
                    if name in play_names:
                        # _play_online_song 传了 suppress= 时自身会在 play 前 stop
                        if name == "_play_online_song" and any(
                            kw.arg == "suppress" for kw in child.keywords
                        ):
                            continue
                        play_lines.append(getattr(child, "lineno", 0))
                # R6-05: 只认压制器自身的 stop（其它对象的 .stop 不算数）
                if (isinstance(child, ast.Attribute) and child.attr == "stop"
                        and getattr(child.value, "id", "") == "suppressor"):
                    stop_lines.append(getattr(child, "lineno", 0))
            for line in play_lines:
                # play 之前必须已经显式 stop 过（__aexit__ 的 stop 是幂等的）
                if not stop_lines or min(stop_lines) > line:
                    offenders.append(f"{fname}:{line}")
    assert scanned >= 10, f"压制块扫描数量异常（{scanned}），护栏可能失效"
    assert not offenders, f"压制块内在 stop 之前就下发 play，位置: {offenders}"


# ===== P1: 同一指令两次回调只认领一次 =====

def test_claim_query_by_message_timestamp():
    monitor = ConversationMonitor(None)
    now_ms = int(time.time() * 1000)
    monitor._message_buffer.append(
        {"device_id": "d1", "query": "下一首", "timestamp_ms": now_ms, "handled": False}
    )
    monitor._message_buffer.append(
        {"device_id": "d1", "query": "下一首", "timestamp_ms": now_ms + 1000, "handled": False}
    )
    assert monitor.try_claim_query("d1", "下一首", within_sec=0, message_ts=now_ms) is True
    assert monitor.try_claim_query("d1", "下一首", within_sec=0, message_ts=now_ms) is False
    assert monitor.try_claim_query("d1", "下一首", within_sec=0, message_ts=now_ms + 1000) is True


def test_claim_query_within_sec_zero_ignores_age():
    monitor = ConversationMonitor(None)
    old_ms = int((time.time() - 3600) * 1000)
    monitor._message_buffer.append(
        {"device_id": "d1", "query": "播放", "timestamp_ms": old_ms, "handled": False}
    )
    assert monitor.try_claim_query("d1", "播放", within_sec=0) is True


def test_core_claim_query_passes_zero_window():
    """R5-09: 守住 core 调用点确实传了 within_sec=0（改回 30s 必须失败）

    R6-A10: `_on_voice_message` 已搬到 app/core_voice.py，这里扫描全部 core 源码。
    """
    found = []
    for _fname, tree in core_source_trees():
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "try_claim_query":
                for kw in node.keywords:
                    if kw.arg == "within_sec" and isinstance(kw.value, ast.Constant):
                        found.append(kw.value.value)
    assert 0 in found, f"core 未以 within_sec=0 认领语音指令（实际: {found}）"


# ===== R5-05: move_next 不能移除当前播放曲 =====

def test_move_next_ignores_current_song():
    songs = [
        {"title": "A", "artist": "x", "filepath": "/music/a.mp3"},
        {"title": "B", "artist": "x", "filepath": "/music/b.mp3"},
        {"title": "C", "artist": "x", "filepath": "/music/c.mp3"},
    ]
    backup = (list(core.play_state.playlist), core.play_state.current_index)
    try:
        core.play_state.playlist = list(songs)
        core.play_state.current_index = 1
        result = run(player_router.api_player_playlist({
            "action": "move_next", "songs": [songs[1]], "mode": "move",
        }))
        assert result["code"] == 0
        assert result["data"]["moved"] is False
        assert result["data"]["removed"] == 0
        assert core.play_state.current_index == 1
        assert len(core.play_state.playlist) == 3
    finally:
        core.play_state.playlist, core.play_state.current_index = backup


def test_player_state_window_is_slim_and_small():
    """R5-14/R6-04: API 默认窗口 60 首、只保留必需字段，序列化后应 <20KB"""
    import json
    backup = (list(core.play_state.playlist), core.play_state.current_index)
    try:
        core.play_state.playlist = [
            {
                "_idx": i, "filepath": f"/music/song_{i}.flac", "title": f"歌曲{i}",
                "artist": "歌手", "album": "专辑", "duration": 240,
                "cover_url": "/api/music/cover/1", "format": "flac",
                "extra_field_should_be_dropped": "x" * 200,
            }
            for i in range(500)
        ]
        core.play_state.current_index = 200
        # R6-04/R6-13: 不传参数时必须走默认 60 首窗口（不再默认 200）
        state = run(player_router.api_player_state())["data"]
        assert len(state["playlist"]) == 60
        assert state["playlist_offset"] > 0
        assert all("extra_field_should_be_dropped" not in s for s in state["playlist"])
        assert len(json.dumps(state, ensure_ascii=False).encode()) < 20 * 1024
        # 显式要求 200 首时仍能拿到 200 首（向后兼容）
        big = run(player_router.api_player_state(200))["data"]
        assert len(big["playlist"]) == 200
    finally:
        core.play_state.playlist, core.play_state.current_index = backup


# ===== R5-11: playlist_limit 不能被负数绕过窗口 =====

def test_player_state_playlist_limit_zero_and_negative():
    backup = (list(core.play_state.playlist), core.play_state.current_index)
    try:
        core.play_state.playlist = [{"title": f"s{i}"} for i in range(5)]
        core.play_state.current_index = 2
        zero = run(player_router.api_player_state(0))
        assert zero["data"]["playlist"] == []
        assert zero["data"]["playlist_length"] == 5
        negative = run(player_router.api_player_state(-1))
        assert negative["data"]["playlist"] == []
    finally:
        core.play_state.playlist, core.play_state.current_index = backup


# ===== R5-A6: FakeMiotClient 执行层护栏（压制/播放顺序）=====

class FakeMiotClient:
    """最小假设备客户端：只记录 stop/play 的调用顺序"""

    def __init__(self):
        self.calls = []

    async def _ubus_request(self, device_id, method, service, params):
        self.calls.append("stop")
        await asyncio.sleep(0.01)
        return {"code": 0}

    def mark_own_play(self, *args, **kwargs):
        pass


def test_fake_miot_suppressor_stops_before_play(monkeypatch):
    """压制上下文：play 之后不能再出现 stop（否则会把自己停掉）"""
    fake = FakeMiotClient()

    async def _fake_check():
        return fake

    monkeypatch.setattr(core, "_check_miot", _fake_check)

    async def scenario():
        async with core._suppress_native("dev1") as suppressor:
            await asyncio.sleep(0.05)   # 让压制循环至少发一次 stop
            await suppressor.stop()
            fake.calls.append("play")
            await asyncio.sleep(0.05)   # __aexit__ 不应再发 stop

    run(scenario())
    assert "play" in fake.calls
    assert fake.calls[-1] == "play", f"play 之后仍有 stop: {fake.calls}"
    assert fake.calls.count("stop") >= 1


# ===== R5-08 / 优化 O2: 失败不缓存，配置指纹进 key =====

class _FlakyProvider:
    def __init__(self):
        self.calls = 0

    async def search(self, keyword, limit=10, search_type="music", skip_formats=True, cookie=""):
        self.calls += 1
        if self.calls == 1:
            raise ProviderUnavailable("kuwo", "模拟网关不可用")
        return [SearchResult(id="kuwo_1", title="歌", artist="人", album="专", source="kuwo")]


def test_search_failure_not_cached(monkeypatch):
    import app.search as search_mod
    provider = _FlakyProvider()
    monkeypatch.setattr(download_router, "_SEARCH_BUDGET_SEC", 2.0)
    monkeypatch.setitem(search_mod._PROVIDERS, "kuwo", provider)
    monkeypatch.setattr(download_router, "_config_fingerprint", lambda name: "")
    from app.search import plugin_manager
    monkeypatch.setattr(plugin_manager.plugin_manager, "load_all", lambda *a, **k: {})
    download_router.clear_search_cache()

    first = run(download_router.api_search_online(keyword="测试", source="kuwo", limit=5))
    assert first["data"] == []
    assert first["errors"] and first["errors"][0]["level"] == "error"
    assert "不可用" in first["errors"][0]["reason"]

    second = run(download_router.api_search_online(keyword="测试", source="kuwo", limit=5))
    assert len(second["data"]) == 1, "失败不能缓存，恢复后应立刻返回结果"
    assert provider.calls == 2

    third = run(download_router.api_search_online(keyword="测试", source="kuwo", limit=5))
    assert len(third["data"]) == 1
    assert provider.calls == 2, "成功结果应命中缓存"


def test_search_cache_key_changes_with_config(monkeypatch):
    import app.search as search_mod
    monkeypatch.setattr(download_router, "_config_fingerprint", lambda name: "0:0:0")
    monkeypatch.setitem(search_mod._PROVIDERS, "kuwo", _FlakyProvider())
    from app.search import plugin_manager
    monkeypatch.setattr(plugin_manager.plugin_manager, "load_all", lambda *a, **k: {})
    download_router.clear_search_cache()
    run(download_router.api_search_online(keyword="指纹", source="kuwo", limit=3))
    run(download_router.api_search_online(keyword="指纹", source="kuwo", limit=3))
    # 换配置指纹后必须重新请求（不命中旧缓存）
    monkeypatch.setattr(download_router, "_config_fingerprint", lambda name: "1:30:99")
    provider = _FlakyProvider()
    monkeypatch.setitem(search_mod._PROVIDERS, "kuwo", provider)
    run(download_router.api_search_online(keyword="指纹", source="kuwo", limit=3))
    assert provider.calls >= 1


# ===== R5-12: bool 不能当整数 =====

def test_alarm_rejects_bool_and_bad_date():
    assert run(voice_router.api_alarm_create({"hour": True, "minute": 10}))["code"] == 1
    assert run(voice_router.api_alarm_create({"hour": 7, "minute": 30, "date": "2026-13-40"}))["code"] == 1
    assert run(voice_router.api_alarm_create({"hour": 7, "minute": 30, "volume": True}))["code"] == 1


def test_playlist_remove_rejects_bool():
    result = run(player_router.api_player_playlist({"action": "remove", "index": True}))
    assert result["code"] == 1


# ===== 优化 O16: 音量参数解析（试说可执行性）=====

def test_parse_volume_argument():
    assert core._parse_volume_argument("静音") == 0
    assert core._parse_volume_argument("关掉声音") == 0
    assert core._parse_volume_argument("最大") == 100
    assert core._parse_volume_argument("百分之三十") == 30
    assert core._parse_volume_argument("55") == 55
    assert core._parse_volume_argument("随便") is None


# ===== 优化 O12: 试听 ID 前缀兼容 =====

def test_preview_resolve_accepts_prefixed_id(monkeypatch):
    captured = {}

    async def fake_formats(music_id):
        captured["id"] = music_id
        from app.search.base import MusicFormat
        return [MusicFormat(name="128K", bitrate=128, type="mp3", url="http://example/x.mp3")]

    monkeypatch.setattr("app.search.kuwo._get_music_formats", fake_formats)
    result = run(library_router.api_music_preview_resolve(
        source="kuwo", music_id="kuwo_228908", quality="128k",
    ))
    assert result["code"] == 0
    assert captured["id"] == "228908"

    bad = run(library_router.api_music_preview_resolve(
        source="kuwo", music_id="kuwo_../../etc", quality="128k",
    ))
    assert bad["code"] == 1


# ===== 优化 O11: 网易云网关分批（首波最多 3 个）=====

def test_netease_gateway_waves(monkeypatch):
    from app.search import netease

    called = []

    class _Resp:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return {"code": 200, "result": {"songs": []}}

    class _Client:
        async def post(self, url, json=None, headers=None, timeout=None):
            called.append(url)
            return _Resp()

    async def _get_client(timeout=10.0):
        return _Client()

    monkeypatch.setattr(netease, "_get_client", _get_client)
    monkeypatch.setattr(netease, "_record_gateway_result", lambda *a, **k: None)
    netease._gateway_health.clear()
    monkeypatch.setattr(netease, "NETEASE_API_BASE_URLS", [f"https://gw{i}.example" for i in range(10)])
    run(netease._netease_request("/search/get", {"s": "x"}))
    assert len(called) <= 3, f"首波应只打 3 个网关，实际 {len(called)}"


# ===== R5-20 / A8: Webhook 安全与签名 =====

def test_webhook_loopback_and_metadata_rejected():
    assert events.validate_webhook_url("http://127.0.0.1:8123/hook") is False
    assert events.validate_webhook_url("http://[::1]:8123/hook") is False
    assert events.validate_webhook_url("http://169.254.169.254/latest/meta-data") is False
    assert events.validate_webhook_url("http://192.168.1.10:8123/hook") is True
    assert events.validate_webhook_url("http://127.0.0.1:8123/hook", allow_loopback=True) is True
    assert events.validate_webhook_url("ftp://example.com/hook") is False


def test_webhook_signature():
    sig = events._sign_body("secret", b'{"a":1}')
    assert sig.startswith("sha256=")
    assert sig == "sha256=" + __import__("hmac").new(
        b"secret", b'{"a":1}', __import__("hashlib").sha256
    ).hexdigest()


def test_events_filter_and_emit():
    events.emit("test_round5", foo="bar")
    items = events.get_recent(10, event_type="test_round5")
    assert items and items[-1]["foo"] == "bar"
    assert events.get_recent(10, event_type="test_round5", since=time.time() + 10) == []


# ===== A1: 插件注册中心（注册/注销幂等）=====

def test_provider_registry_register_unregister():
    class _P(SearchProvider):
        name = "unit_source"

        async def search(self, keyword, limit=10, search_type="music", skip_formats=False, cookie=""):
            return []

        async def get_artist_detail(self, artist_id):
            return {}

        async def get_album_detail(self, album_id):
            return {}

    p = _P()
    register_provider(p)
    assert get_all_providers().get("unit_source") is p
    unregister_provider("unit_source")
    assert get_all_providers().get("unit_source") is None
    # 内置音源不允许被插件卸载
    unregister_provider("kuwo")
    assert get_all_providers().get("kuwo") is not None


# ===== A3: 能力表与扩展接口一致 =====

def test_provider_extension_interface():
    for name, provider in get_all_providers().items():
        for method in ("get_download_url", "get_lyrics", "playlist_tracks"):
            assert callable(getattr(provider, method, None)), f"{name} 缺少 {method}"
        caps = provider.capabilities or {}
        if caps.get("lyrics"):
            assert callable(getattr(provider, "get_lyrics", None))
        if caps.get("playlist"):
            assert callable(getattr(provider, "playlist_tracks", None))
        if caps.get("formats"):
            assert all(isinstance(f, str) for f in caps["formats"])


# ===== R5-A1: 插件文件 → 注册中心 → 能力表/搜索 → 配置停用 =====

def test_plugin_provider_end_to_end(tmp_path, monkeypatch):
    """R5-A1/R6-05: 插件文件 → 注册中心 → 能力表/搜索 → 配置停用

    R6-05 #2: 插件文件写在 tmp_path 并通过扩展包 __path__ 注入，
    不再往仓库里写文件（避免污染工作区与用例顺序依赖）。
    """
    import app.search as search_mod
    import app.search.plugins as plugins_pkg
    from app.search import plugin_manager as pm_mod

    plugin_file = tmp_path / "unit_fake_provider.py"
    plugin_file.write_text(
        "from app.search.base import SearchProvider, SearchResult\n\n"
        "class UnitFakeProvider(SearchProvider):\n"
        "    @property\n"
        "    def name(self):\n"
        "        return 'fakeunit'\n\n"
        "    async def search(self, keyword, limit=10, search_type='music', "
        "skip_formats=False, cookie=''):\n"
        "        return [SearchResult(id='fake_1', title='A', artist='x', album='y', source='fakeunit'),\n"
        "                SearchResult(id='fake_2', title='B', artist='x', album='y', source='fakeunit')]\n\n"
        "    async def get_artist_detail(self, artist_id):\n"
        "        return {}\n\n"
        "    async def get_album_detail(self, album_id):\n"
        "        return {}\n"
    )
    monkeypatch.setattr(plugins_pkg, "__path__", [str(tmp_path)] + list(plugins_pkg.__path__))
    try:
        pm = pm_mod.PluginManager(plugins_dir=str(tmp_path))
        pm.load_all(["unit_fake_provider"])
        assert search_mod._PROVIDERS["fakeunit"].name == "fakeunit"

        names = [p["name"] for p in run(download_router.api_search_providers())["data"]]
        assert "fakeunit" in names, "插件音源必须出现在能力表"

        res = run(download_router.api_search_online(keyword="x", source="fakeunit", limit=5))
        assert len(res["data"]) == 2, "插件音源必须能被搜索"

        # 配置里只启用内置两源 → 插件从注册中心移除，能力表不再出现
        pm.apply_enabled(["kuwo", "netease"])
        assert "fakeunit" not in search_mod._PROVIDERS
        names = [p["name"] for p in run(download_router.api_search_providers())["data"]]
        assert "fakeunit" not in names
    finally:
        search_mod._PROVIDERS.pop("fakeunit", None)


def test_plugin_lyrics_is_used_by_worker(monkeypatch):
    """R5-A3: worker 歌词获取优先走 Provider 扩展接口"""
    import app.search as search_mod
    from app.download import worker as download_worker

    class _LyricsProvider:
        def __init__(self):
            self.calls = 0

        async def get_lyrics(self, music_id, cookie=""):
            self.calls += 1
            return "[00:01.00]测试歌词"

    provider = _LyricsProvider()
    monkeypatch.setitem(search_mod._PROVIDERS, "fakeunit", provider)
    lrc = run(download_worker._fetch_lyrics("fakeunit", "1", "歌", "人"))
    assert lrc == "[00:01.00]测试歌词"
    assert provider.calls == 1


def test_builtin_provider_lyrics_offline_returns_none(monkeypatch):
    """R5-A3: 无网络时内置音源 get_lyrics 返回 None/空且不抛异常"""
    from app.search import kuwo, netease
    from app.search.kuwo import KuwoProvider
    from app.search.netease import NeteaseProvider

    async def _raise_client(*a, **k):
        raise RuntimeError("offline")

    monkeypatch.setattr(kuwo, "_get_client", _raise_client)
    assert run(KuwoProvider().get_lyrics("1")) is None

    async def _raise_req(*a, **k):
        raise RuntimeError("offline")

    monkeypatch.setattr(netease, "_netease_request", _raise_req)
    assert run(NeteaseProvider().get_lyrics("1")) is None


def test_webhook_event_whitelist_prefix():
    assert events._event_allowed("download_start", {"events": ["download"]}) is True
    assert events._event_allowed("play", {"events": ["download"]}) is False
    assert events._event_allowed("play", {"events": []}) is True


# ===== 优化 O1: ID3 临时文件保留音频扩展名 =====

def test_id3_tmp_keeps_audio_suffix():
    source = (ROOT / "app" / "download" / "worker.py").read_text(encoding="utf-8")
    assert ".__id3tmp" in source
    assert '"' + "." + 'tmp"' not in source, "ID3 临时文件不能再用 .tmp（ffmpeg 无法推断 muxer）"
