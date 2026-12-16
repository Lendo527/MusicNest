"""第 7 轮第一批回归护栏（v0.0.96）

覆盖：
  * 缺陷 R6-07~R6-13：队列操作文案/元素类型、闹钟严格整数、SSE 首帧、
    SW 版本指纹、插件边界、测试隔离与路由契约；
  * 优化 R6-05/09/10/11/12/14/15；
  * 第二迭代 R6-A5/C1/B2。

全部用例只依赖进程内假对象/临时文件，不访问外网，也不需要真机。
"""

import asyncio
import shutil
import subprocess
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest

import app.core as core
from app.download import worker as worker_mod
from app.routers import config as config_router
from app.routers import library as library_router
from app.routers import player as player_router
from app.routers import voice as voice_router
from app.search.base import SearchResult
from app.search.plugin_manager import PluginManager
from app.version import __version__

ROOT = Path(__file__).resolve().parents[1]


def run(coro):
    return asyncio.run(coro)


# ===== R6-08: /api/alarm 拒绝浮点/字符串/布尔 hour/minute =====

def test_alarm_rejects_non_integer_hour_minute():
    assert run(voice_router.api_alarm_create({"hour": 7.9, "minute": 10}))["code"] == 1
    assert run(voice_router.api_alarm_create({"hour": "7", "minute": 10}))["code"] == 1
    assert run(voice_router.api_alarm_create({"hour": True, "minute": 10}))["code"] == 1
    assert run(voice_router.api_alarm_create({"hour": 7, "minute": 10.5}))["code"] == 1


# ===== R6-09: playlist set/insert 过滤非 dict 元素 =====

def test_playlist_rejects_non_dict_songs(monkeypatch):
    monkeypatch.setattr(core, "_schedule_play_state_save", lambda: None)
    backup = (list(core.play_state.playlist), core.play_state.current_index,
              core.play_state.is_playing)
    try:
        res = run(player_router.api_player_playlist(
            {"action": "set", "songs": ["x", {"title": "A"}, 3, {"title": "B"}]}
        ))
        assert res["code"] == 0
        assert [s["title"] for s in core.play_state.playlist] == ["A", "B"]

        assert run(player_router.api_player_playlist(
            {"action": "insert", "songs": ["x"]}
        ))["code"] == 1
        assert run(player_router.api_player_playlist(
            {"action": "move_next", "songs": ["x"]}
        ))["code"] == 1

        # 即使脚本绕过接口直接写入字符串，state 也不能把它当 song 返回
        core.play_state.playlist = ["x"]
        core.play_state.current_index = 0
        state = core.play_state.get_state_dict()
        assert state["song"] is None
        assert state["playlist"] == []
        assert core.play_state.current_song() is None
    finally:
        (core.play_state.playlist, core.play_state.current_index,
         core.play_state.is_playing) = backup


# ===== R6-10: SSE 首帧立即返回，keep-alive 降到 10s =====

def test_sse_sends_connected_frame_first():
    async def scenario():
        resp = await config_router.api_events_stream()
        iterator = resp.body_iterator
        first = await iterator.__anext__()
        await iterator.aclose()
        return first

    assert "connected" in run(scenario())
    src = (ROOT / "app" / "routers" / "config.py").read_text(encoding="utf-8")
    assert "timeout=10" in src


# ===== R6-11: Service Worker 缓存名带版本指纹 =====

def test_service_worker_cache_name_carries_version():
    from app import main as main_mod

    body = run(main_mod.service_worker()).body.decode("utf-8")
    assert "__MN_VERSION__" not in body
    assert f"musicnest-shell-{__version__}" in body


# ===== R6-12/A5: 插件加载边界与收敛 =====

def test_plugin_ensure_loaded_is_idempotent(tmp_path, monkeypatch):
    pm = PluginManager(str(tmp_path))
    calls = []
    monkeypatch.setattr(pm, "load_all", lambda *a, **k: (calls.append(1), {})[1])
    pm.ensure_loaded()
    pm.ensure_loaded()
    assert len(calls) == 1, "ensure_loaded 只能真正加载一次"


def test_plugin_load_all_does_not_warn_for_builtin_names(tmp_path, caplog):
    (tmp_path / "dummy.py").write_text("", encoding="utf-8")
    pm = PluginManager(str(tmp_path))
    caplog.set_level("WARNING")
    pm.load_all(["kuwo", "netease"])
    assert not any("插件不在可用列表中" in r.message for r in caplog.records)

    caplog.clear()
    pm.load_all(["ghost_plugin"])
    assert any("插件不在可用列表中" in r.message for r in caplog.records)


def test_plugin_discover_cache_invalidates_on_dir_change(tmp_path):
    pm = PluginManager(str(tmp_path))
    assert pm.discover() == []
    (tmp_path / "r7tmp_plugin.py").write_text("", encoding="utf-8")
    assert pm.discover() == ["r7tmp_plugin"], "插件目录新增文件后必须重新发现"


def test_plugin_apply_enabled_reclaims_deleted_file(tmp_path, monkeypatch):
    import time

    import app.search as search_mod
    import app.search.plugins as plugins_pkg

    plugin = tmp_path / "r7tmp_reclaim.py"
    plugin.write_text(
        "from app.search.base import SearchProvider\n\n"
        "class ReclaimProvider(SearchProvider):\n"
        "    @property\n"
        "    def name(self):\n"
        "        return 'r7tmp_reclaim'\n\n"
        "    async def search(self, keyword, limit=10, search_type='music', "
        "skip_formats=False, cookie=''):\n"
        "        return []\n\n"
        "    async def get_artist_detail(self, artist_id):\n"
        "        return {}\n\n"
        "    async def get_album_detail(self, album_id):\n"
        "        return {}\n",
        encoding="utf-8",
    )
    pm = PluginManager(str(tmp_path))
    monkeypatch.setattr(plugins_pkg, "__path__", [str(tmp_path)] + list(plugins_pkg.__path__))
    try:
        pm.apply_enabled([])
        assert search_mod.get_provider("r7tmp_reclaim") is not None

        plugin.unlink()
        time.sleep(0.01)  # 目录 mtime 精度兜底
        pm.apply_enabled([])
        assert search_mod.get_provider("r7tmp_reclaim") is None, "删除插件文件后必须回收"
    finally:
        search_mod.unregister_provider("r7tmp_reclaim")


def test_search_endpoints_do_not_call_load_all():
    src = (ROOT / "app" / "routers" / "download.py").read_text(encoding="utf-8")
    assert "plugin_manager.load_all(" not in src, "插件加载应收敛到注册中心入口"


# ===== R6-A5: 路由表契约（数量 + 关键端点） =====

def test_route_table_snapshot():
    from app.main import app as fastapi_app

    paths = fastapi_app.openapi().get("paths", {})
    ops = {(m.upper(), p) for p, item in paths.items() for m in item}
    assert len(ops) == 138, f"路由数量变化（当前 {len(ops)}），请同步更新契约测试"
    required = {
        ("GET", "/api/player/state"), ("POST", "/api/player/local-state"),
        ("GET", "/api/events/stream"), ("GET", "/api/search/providers"),
        ("GET", "/api/search/plugins"), ("GET", "/api/sources/health"),
        ("POST", "/api/alarm"), ("GET", "/api/music/preview"), ("GET", "/sw.js"),
        # R6-B3/B4/B5/B6: 第二批 B 新增端点
        ("GET", "/api/music/duplicates"), ("GET", "/api/smart-playlists"),
        ("GET", "/api/music/favorites/entities"), ("GET", "/api/backup/export"),
        ("POST", "/api/backup/import"),
    }
    assert required <= ops


# ===== R6-10(优化): 语音音量短语可执行性 =====

def test_voice_volume_phrases_are_executable():
    cases = {
        "静音": "absolute",
        "关闭音量": "absolute",
        "音量调大": "up",
        "音量调小": "down",
        "大点声": "up",
        "小点声": "down",
    }
    for text, param in cases.items():
        data = run(voice_router.api_voice_test({"text": text}))["data"]
        assert data["matched"], text
        assert data["executable"], f"{text} 应可执行"
        assert data["param"] == param, text

    over = run(voice_router.api_voice_test({"text": "音量调到150"}))["data"]
    assert over["executable"] is True
    assert "100" in over["warning"]


class _FakeMiot:
    def __init__(self):
        self.volumes = []

    async def set_volume(self, device_id, vol):
        self.volumes.append(vol)
        return True


def test_voice_volume_execution_mutes_and_clamps(monkeypatch):
    backup_client = core.miot_client
    backup_monitor = core.monitor
    backup_sel = dict(core.config.get("device_selections", {}) or {})
    fake = _FakeMiot()
    core.miot_client = fake
    core.monitor = None
    core.config.set("device_selections", {"r7dev": True})
    try:
        run(core._on_voice_message("r7dev", {"query": "静音"}))
        assert fake.volumes[-1] == 0
        run(core._on_voice_message("r7dev", {"query": "音量调到150"}))
        assert fake.volumes[-1] == 100
        assert "最大100" in core._last_voice_result
    finally:
        core.miot_client = backup_client
        core.monitor = backup_monitor
        core.config.set("device_selections", backup_sel)


# ===== R6-05: state.source 区分本机播放/设备 =====

def test_local_state_marks_source_and_resets_to_device(monkeypatch):
    monkeypatch.setattr(core, "_schedule_play_state_save", lambda: None)
    backup = (list(core.play_state.playlist), core.play_state.current_index,
              core.play_state.is_playing, core.play_state.source)
    try:
        core.play_state.playlist = [
            {"_idx": 10, "title": "A", "filepath": "/music/a.mp3", "duration": 100},
            {"_idx": 11, "title": "B", "filepath": "/music/b.mp3", "duration": 120},
        ]
        core.play_state.current_index = None
        core.play_state.is_playing = False
        core.play_state.source = "device"

        res = run(player_router.api_player_local_state({"song_index": 11, "is_playing": True}))
        assert res["data"]["source"] == "local"

        res = run(player_router.api_player_local_state({"is_playing": False, "source": "device"}))
        assert res["data"]["source"] == "device"
        assert run(player_router.api_player_local_state({"source": "bogus"}))["code"] == 1
    finally:
        (core.play_state.playlist, core.play_state.current_index,
         core.play_state.is_playing, core.play_state.source) = backup


# ===== R6-09(优化): FLAC 试听转 30 秒 MP3 =====

def test_looks_like_flac():
    assert library_router._looks_like_flac("http://a/x.flac")
    assert library_router._looks_like_flac("http://a/x?sig=1", "audio/flac")
    assert not library_router._looks_like_flac("http://a/x.mp3", "audio/mpeg")


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="需要 ffmpeg 转码试听")
def test_flac_preview_transcodes_first_30s(tmp_path, monkeypatch):
    monkeypatch.setattr(library_router, "PREVIEW_CACHE_DIR", tmp_path)
    wav_path = tmp_path / "src.wav"
    with wave.open(str(wav_path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(b"\x00\x00" * 8000 * 35)
    data = wav_path.read_bytes()

    class _Resp:
        def __init__(self):
            self.closed = False

        async def aiter_bytes(self):
            for i in range(0, len(data), 32768):
                yield data[i:i + 32768]

        async def aclose(self):
            self.closed = True

    resp = _Resp()
    path = run(library_router._transcode_preview_mp3("http://example.com/r7.flac", resp))
    assert path is not None and path.is_file()
    assert resp.closed
    duration = float(subprocess.check_output([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(path),
    ]).decode().strip())
    assert 29 <= duration <= 31
    assert not list(tmp_path.glob("*.part*")), "不能残留 .part 临时文件"

    # 第二次命中缓存，不再读取源
    resp2 = _Resp()
    assert run(library_router._transcode_preview_mp3("http://example.com/r7.flac", resp2)) == path
    assert resp2.closed


# ===== R6-12(优化): 按 music_id 下载不退化为标题匹配 =====

def test_kuwo_query_by_id_accepts_301_with_payload(monkeypatch):
    from app.search import kuwo

    class _Resp:
        def json(self):
            return {"status": 301, "data": {"songName": "晴天", "artist": "周杰伦", "duration": "269"}}

    class _Client:
        async def get(self, *args, **kwargs):
            return _Resp()

    async def _fake_client(timeout=10.0):
        return _Client()

    monkeypatch.setattr(kuwo, "_get_client", _fake_client)
    result = run(kuwo.query_song_by_id("kuwo_228908"))
    assert result is not None and result.title == "晴天"


def test_download_by_music_id_never_matches_by_title(monkeypatch):
    from app.search import kuwo

    async def _no_detail(song_id, timeout=10.0):
        return None

    async def _search(keyword, limit=5, **kwargs):
        return [SearchResult(id="kuwo_999", title="晴天", artist="x", album="y", source="kuwo")]

    errors = []

    async def _mark_loading(task_id):
        return True

    async def _update_status(task_id, status, error_msg="", file_path=""):
        errors.append((status, error_msg))

    monkeypatch.setattr(kuwo, "query_song_by_id", _no_detail)
    monkeypatch.setattr(worker_mod, "kuwo_search", _search)
    monkeypatch.setattr(worker_mod, "mark_loading", _mark_loading)
    monkeypatch.setattr(worker_mod, "update_task_status", _update_status)

    task = SimpleNamespace(
        task_id="r7_dl", source="kuwo", music_id="228908", title="晴天测试升级",
        artist="", album="", cover_url="", format_type="flac",
    )
    assert run(worker_mod._process_task(task)) is False
    assert errors and errors[-1][0] == "error"
    assert "ID 解析失败" in errors[-1][1], "ID 失败必须给出可定位原因，而不是'未找到匹配歌曲'"


# ===== R6-B2: 睡眠淡出与 duck 音量仲裁 =====

class _VolumeClient:
    def __init__(self):
        self.calls = []

    async def set_volume(self, device_id, vol):
        self.calls.append((vol, core.is_sleep_fading()))
        return True

    async def stop_all_media(self, device_id):
        self.calls.append(("stop", None))
        return True


def test_sleep_fade_marks_arbitration_and_stops(monkeypatch):
    fake = _VolumeClient()

    async def _check():
        return fake

    monkeypatch.setattr(core, "_check_miot", _check)
    backup_volume = core.play_state.volume
    backup_fade = core.config.get("sleep_fade_seconds", 10)
    core.play_state.volume = 2
    core.config.set("sleep_fade_seconds", 1)
    try:
        run(core._sleep_fade_out_and_stop("r7dev"))
    finally:
        core.play_state.volume = backup_volume
        core.config.set("sleep_fade_seconds", backup_fade)

    volume_calls = [c for c in fake.calls if c[0] != "stop"]
    assert volume_calls and all(flag for _, flag in volume_calls), "淡出期间必须标记 fading"
    assert fake.calls[-1][0] == "stop"
    assert core.is_sleep_fading() is False


def test_duck_and_restore_skip_while_sleep_fading(monkeypatch):
    from app.engine import media_watcher as mw_mod

    fake = _VolumeClient()
    watcher = mw_mod.MediaWatcher(fake)
    backup_duck = core.config.get("tts_duck_enabled", False)
    core.config.set("tts_duck_enabled", True)
    monkeypatch.setattr(core, "is_sleep_fading", lambda: True)

    async def _no_sleep(_seconds):
        return None

    monkeypatch.setattr(mw_mod.asyncio, "sleep", _no_sleep)
    try:
        assert run(watcher._duck_volume("r7dev")) is None
        run(watcher._restore_volume_later("r7dev", 50))
    finally:
        core.config.set("tts_duck_enabled", backup_duck)
    assert fake.calls == [], "淡出期间 duck/恢复都不得写音量"


# ===== R6-11/14/15 + C1: 前端源码护栏（无构建链；R6-A11 后扫全部 ESM 模块） =====

def test_frontend_round7_guards():
    js_dir = ROOT / "app" / "static" / "js"
    src = "\n".join(p.read_text(encoding="utf-8") for p in sorted(js_dir.rglob("*.js")))
    # R6-11: 错误条按 URL 前缀清除 + 用户操作 30s 保留
    assert "_maybeClearApiFailState" in src
    assert "30000" in src
    # R6-14: 相对路径键 + 先删后写 LRU
    assert "_lyricsOffsetKey" in src
    assert "delete all[key]" in src
    # R6-15: 仪表盘下载统计补充口径
    assert "dashDlExtra" in src
    # R6-C1: 消费 SSE
    assert "EventSource('/api/events/stream')" in src
    # R6-05: 本机播放不被设备旧状态覆盖
    assert "data.source !== 'local'" in src
    # R6-07: 队列操作优先使用后端文案
    assert "if (r.msg) showToast(r.msg);" in src
