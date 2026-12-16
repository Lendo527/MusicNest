"""第七轮第三批 C（R6-B8 多音乐根目录 + R6-C6 MQTT 双向）用例（v0.1.1）

覆盖：
  * 音乐根白名单逐项校验（越界/穿越/非目录拒绝）、realpath 去重与数量上限；
  * 旧配置（只有 music_path）自动迁移出 music_paths，music_path 始终同步第一根；
  * scanner 多根遍历、按 realpath 去重、播放键稳定与索引反查；
  * 删除/路径校验/统计/配置写入的多根适配；
  * MQTT 默认关闭、paho 未安装时降级、状态/事件发布、命令映射到现有路由处理器、
    TLS/账号密码生效、退避序列与配置热更新重启；
  * 全部离线：MQTT 用假 client，不访问网络、不连真实 broker。
"""

import asyncio
import os
from pathlib import Path

import pytest

import app.events as events_mod
import app.mqtt as mqtt_mod
from app.config import ConfigManager, config
from app.core import _validate_music_paths
from app.core_files import _is_safe_path
from app.music.scanner import MusicScanner, song_key
from app.routers import config as config_router


def run(coro):
    return asyncio.run(coro)


MUSIC_ROOT = os.environ["MUSIC_PATH"]


def _make_roots(name: str) -> tuple[str, str]:
    """在 MUSIC_PATH 下创建两个临时音乐根"""
    base = os.path.join(MUSIC_ROOT, f"b8-{name}")
    root_a = os.path.join(base, "a")
    root_b = os.path.join(base, "b")
    os.makedirs(root_a, exist_ok=True)
    os.makedirs(root_b, exist_ok=True)
    return root_a, root_b


def _touch(path: str) -> str:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(b"")
    return path


@pytest.fixture(autouse=True)
def _restore_music_and_mqtt_config():
    """用例会改全局 config，结束后恢复，避免污染其它文件"""
    backup = {
        k: config.get(k) for k in (
            "music_path", "music_paths", "mqtt_enabled", "mqtt_host", "mqtt_port",
            "mqtt_tls", "mqtt_topic_prefix", "mqtt_username", "mqtt_password",
        )
    }
    yield
    config.update(backup)


# ===== R6-B8: 路径校验 =====

def test_music_paths_rejects_outside_directory():
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc:
        _validate_music_paths(["/etc"])
    assert exc.value.status_code == 400
    assert "预置挂载点" in str(exc.value.detail)


def test_music_paths_rejects_traversal():
    from fastapi import HTTPException
    traversal = os.path.join(MUSIC_ROOT, "..", "..", "etc")
    with pytest.raises(HTTPException) as exc:
        _validate_music_paths([traversal])
    assert exc.value.status_code == 400


def test_music_paths_requires_list_and_scalar_strings():
    from fastapi import HTTPException
    with pytest.raises(HTTPException):
        _validate_music_paths("/music")
    with pytest.raises(HTTPException):
        _validate_music_paths([123])
    with pytest.raises(HTTPException):
        _validate_music_paths([os.path.join(MUSIC_ROOT, f"x{i}") for i in range(17)])


def test_music_paths_dedupes_realpath_and_keeps_missing_dir_out():
    from fastapi import HTTPException
    root_a, _ = _make_roots("dedupe")
    roots = _validate_music_paths([root_a, root_a + os.sep, os.path.join(root_a, ".")])
    assert roots == [os.path.realpath(root_a)], "同一目录的多种写法必须按 realpath 去重"
    with pytest.raises(HTTPException):
        _validate_music_paths([os.path.join(root_a, "不存在")])


def test_music_paths_nested_under_allowed_root_is_ok():
    root_a, _ = _make_roots("nested")
    sub = os.path.join(root_a, "Bulk")
    os.makedirs(sub, exist_ok=True)
    assert _validate_music_paths([sub]) == [os.path.realpath(sub)]
    # 空列表合法：表示回退到 music_path 单根
    assert _validate_music_paths([]) == []


# ===== R6-B8: 旧配置迁移 =====

def test_legacy_config_migrates_music_paths(tmp_path):
    cfg_path = tmp_path / "config.yaml"
    legacy_root = os.path.join(MUSIC_ROOT, "legacy")
    os.makedirs(legacy_root, exist_ok=True)
    cfg_path.write_text(f'music_path: "{legacy_root}"\n', encoding="utf-8")
    manager = ConfigManager(str(cfg_path))
    assert manager.get("music_paths") == [legacy_root]
    assert manager.music_roots() == [legacy_root]
    # 迁移结果已落盘
    assert "music_paths" in cfg_path.read_text(encoding="utf-8")


def test_music_paths_primary_syncs_music_path(tmp_path):
    root_a, root_b = _make_roots("primary")
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        f'music_path: "{root_b}"\nmusic_paths: ["{root_a}", "{root_b}"]\n',
        encoding="utf-8",
    )
    manager = ConfigManager(str(cfg_path))
    assert manager.music_roots() == [root_a, root_b]
    assert manager.get("music_path") == root_a, "music_path 必须同步为第一根"


# ===== R6-B8: scanner 多根 / 去重 / 键稳定 =====

@pytest.fixture
def silent_probe(monkeypatch, tmp_path):
    """屏蔽 ffprobe，避免扫描真的调用外部进程"""
    async def _fake_probe(_path):
        return {}

    monkeypatch.setattr("app.music.scanner._probe_file_async", _fake_probe)
    monkeypatch.setattr(MusicScanner, "CACHE_FILE", str(tmp_path / "cache.json"))
    return _fake_probe


def test_scanner_scans_multiple_roots_without_duplicate_keys(silent_probe):
    root_a, root_b = _make_roots("scan")
    fa = _touch(os.path.join(root_a, "歌手A", "专辑A", "01-a.mp3"))
    fb = _touch(os.path.join(root_b, "歌手B", "专辑B", "02-b.mp3"))
    # 嵌套根：root_b 与 root_b/sub 同时配置，sub 内的文件只能入索引一次
    nested = os.path.join(root_b, "sub")
    fc = _touch(os.path.join(nested, "03-c.mp3"))

    scanner = MusicScanner(root_a, music_paths=[root_a, root_b, nested])
    songs = run(scanner.scan())
    paths = [s["filepath"] for s in songs]
    assert sorted(paths) == sorted([fa, fb, fc]), "多根必须全部扫到且不重复"
    assert len(set(paths)) == 3

    stats = scanner.get_stats()
    assert stats["total_songs"] == 3
    assert stats["music_paths"] == [root_a, root_b, nested]
    assert stats["music_path"] == root_a

    # 播放键稳定 + 反查一致
    for fp in paths:
        key = song_key(fp)
        assert scanner.get_filepath_by_key(key) == fp


def test_scanner_key_stable_when_other_root_removed(silent_probe):
    root_a, root_b = _make_roots("stable")
    fa = _touch(os.path.join(root_a, "x.mp3"))
    _touch(os.path.join(root_b, "y.mp3"))
    scanner = MusicScanner(root_a, music_paths=[root_a, root_b])
    key_before = song_key(fa)

    async def _sequence():
        await scanner.scan()
        assert scanner.get_filepath_by_key(key_before) == fa
        scanner.set_music_paths([root_a])
        await scanner.scan()

    # asyncio.Lock 绑定首个事件循环，两次扫描必须放在同一个 loop 里
    run(_sequence())
    assert scanner.get_filepath_by_key(key_before) == fa, "移除其它根不能改变已有播放键"
    assert scanner.get_stats()["total_songs"] == 1


def test_scanner_safety_and_scan_new_cover_all_roots(silent_probe):
    root_a, root_b = _make_roots("safe")
    fa = _touch(os.path.join(root_a, "a.mp3"))
    fb = _touch(os.path.join(root_b, "b.mp3"))
    fc = os.path.join(root_b, "sub", "c.mp3")
    scanner = MusicScanner(root_a, music_paths=[root_a, root_b])
    assert scanner._is_path_safe(Path(fb))
    assert not scanner._is_path_safe(Path("/etc/passwd"))

    async def _sequence():
        await scanner.scan()
        # 扫描后再落盘一个文件，模拟下载完成后的增量入索引
        await asyncio.to_thread(_touch, fc)
        return await scanner.scan_new([fc, "/etc/passwd"])

    added = run(_sequence())
    assert added == 1, "scan_new 必须接受第二个根内的文件并拒绝根外路径"
    for fp in (fa, fb, fc):
        assert scanner.get_song_by_filepath(fp) is not None
        assert scanner.get_filepath_by_key(song_key(fp)) == fp


def test_is_safe_path_covers_every_configured_root():
    root_a, root_b = _make_roots("issafe")
    config.update({"music_path": root_a, "music_paths": [root_a, root_b]})
    assert _is_safe_path(os.path.join(root_a, "x.mp3"))
    assert _is_safe_path(os.path.join(root_b, "y.mp3"))
    assert not _is_safe_path("/etc/passwd")


def test_config_post_multi_roots_syncs_primary(monkeypatch):
    root_a, root_b = _make_roots("post")

    async def _noop(updates, old_music_path):
        return None

    monkeypatch.setattr(config_router, "_apply_config_side_effects", _noop)

    res = run(config_router.api_config({"music_paths": [root_a, root_b]}))
    assert res["code"] == 0
    assert config.get("music_path") == os.path.realpath(root_a)
    assert config.get("music_paths") == [os.path.realpath(root_a), os.path.realpath(root_b)]

    # 只改 music_path → 等价单根
    res = run(config_router.api_config({"music_path": root_b}))
    assert res["code"] == 0
    assert config.get("music_paths") == [os.path.realpath(root_b)]

    from fastapi import HTTPException
    with pytest.raises(HTTPException):
        run(config_router.api_config({"music_paths": ["/etc"]}))


def test_delete_artist_rejects_traversal_with_multi_roots(monkeypatch):
    root_a, root_b = _make_roots("delete")
    config.update({"music_path": root_a, "music_paths": [root_a, root_b]})
    from app.routers import library as library_router

    res = run(library_router.api_music_artist_delete("../../../../etc"))
    assert res["code"] == 1


# ===== R6-C6: MQTT =====

class _FakeInfo:
    rc = 0


class FakeMQTTClient:
    """最小 paho client 替身（只记录调用，不做网络 IO）"""

    instances: list["FakeMQTTClient"] = []

    def __init__(self, client_id: str = ""):
        self.client_id = client_id
        self.published: list[tuple] = []
        self.subscribed: list[tuple] = []
        self.auth = None
        self.tls = False
        self.backoff = None
        self.connect_args = None
        self.loop_started = False
        self.disconnected = False
        self.on_connect = None
        self.on_disconnect = None
        self.on_message = None
        FakeMQTTClient.instances.append(self)

    def publish(self, topic, payload, qos=0, retain=False):
        self.published.append((topic, payload, retain))
        return _FakeInfo()

    def subscribe(self, topic, qos=0):
        self.subscribed.append((topic, qos))

    def username_pw_set(self, username, password=None):
        self.auth = (username, password)

    def tls_set(self):
        self.tls = True

    def reconnect_delay_set(self, min_delay=1, max_delay=120):
        self.backoff = (min_delay, max_delay)

    def connect_async(self, host, port, keepalive=60):
        self.connect_args = (host, port, keepalive)

    def loop_start(self):
        self.loop_started = True

    def loop_stop(self):
        self.loop_started = False

    def disconnect(self):
        self.disconnected = True


@pytest.fixture
def fake_mqtt(monkeypatch):
    FakeMQTTClient.instances = []
    mqtt_mod.reset_state()
    monkeypatch.setattr(mqtt_mod, "_client_factory", lambda cid: FakeMQTTClient(cid))
    monkeypatch.setattr(mqtt_mod, "_paho_available", True)
    yield FakeMQTTClient
    mqtt_mod.stop()
    mqtt_mod.reset_state()


def _enable_mqtt(**extra):
    data = {
        "mqtt_enabled": True,
        "mqtt_host": "192.168.1.10",
        "mqtt_port": 1883,
        "mqtt_tls": False,
        "mqtt_topic_prefix": "mn-test",
        "mqtt_username": "",
        "mqtt_password": "",
    }
    data.update(extra)
    config.update(data)


def test_mqtt_disabled_by_default(fake_mqtt):
    config.update({"mqtt_enabled": False, "mqtt_host": ""})
    status = mqtt_mod.start()
    assert status["running"] is False
    assert status["enabled"] is False
    assert not fake_mqtt.instances, "默认关闭时不应创建连接"


def test_mqtt_missing_paho_degrades_without_raising(monkeypatch, fake_mqtt):
    monkeypatch.setattr(mqtt_mod, "_paho_available", False)
    _enable_mqtt()
    status = mqtt_mod.start()
    assert status["running"] is False
    assert "paho" in status["last_error"]
    assert not fake_mqtt.instances


def test_mqtt_connect_publishes_retained_state_and_events(fake_mqtt):
    _enable_mqtt()
    status = mqtt_mod.start()
    assert status["running"] is True
    client = fake_mqtt.instances[-1]
    assert client.connect_args == ("192.168.1.10", 1883, 60)
    assert client.backoff == (mqtt_mod.MIN_RECONNECT_DELAY, mqtt_mod.MAX_RECONNECT_DELAY)

    client.on_connect(client, None, {}, 0)
    assert ("mn-test/command/#", 1) in client.subscribed
    state_topics = [t for t, _p, retain in client.published if t == "mn-test/state" and retain]
    assert state_topics, "连接成功后必须发布 retain 状态"

    client.published.clear()
    mqtt_mod.on_event({"event": "download", "status": "success", "title": "x"})
    topics = [t for t, _p, _r in client.published]
    assert "mn-test/event/download" in topics and "mn-test/event" in topics
    assert "mn-test/state" not in topics, "下载事件不需要重复发布播放状态"

    client.published.clear()
    mqtt_mod.on_event({"event": "play", "title": "x"})
    topics = [t for t, _p, _r in client.published]
    assert "mn-test/state" in topics, "播放事件必须同步刷新状态"

    assert mqtt_mod.on_event in events_mod._listeners
    mqtt_mod.stop()
    assert mqtt_mod.on_event not in events_mod._listeners


def test_mqtt_tls_and_credentials_applied(fake_mqtt):
    _enable_mqtt(mqtt_tls=True, mqtt_username="u", mqtt_password="p")
    mqtt_mod.start()
    client = fake_mqtt.instances[-1]
    assert client.tls is True
    assert client.auth == ("u", "p")


def test_mqtt_commands_map_to_existing_handlers(monkeypatch, fake_mqtt):
    from app.routers import library as library_router
    from app.routers import player as player_router

    calls = []

    async def _fake_volume(body):
        calls.append(("volume", body))
        return {"code": 0, "data": {"volume": body.get("volume")}}

    async def _fake_next():
        calls.append(("next", {}))
        return {"code": 0, "data": {}}

    async def _fake_scan():
        calls.append(("scan", {}))
        return {"code": 0, "data": {"scanning": True}}

    monkeypatch.setattr(player_router, "api_player_volume", _fake_volume)
    monkeypatch.setattr(player_router, "api_player_next", _fake_next)
    monkeypatch.setattr(library_router, "api_music_scan", _fake_scan)

    _enable_mqtt()
    mqtt_mod.start()
    client = fake_mqtt.instances[-1]
    client.on_connect(client, None, {}, 0)

    assert run(mqtt_mod._handle_command("volume", {"volume": 33}))["code"] == 0
    assert run(mqtt_mod._handle_command("next", {}))["code"] == 0
    assert run(mqtt_mod._handle_command("scan", {}))["code"] == 0
    assert calls == [("volume", {"volume": 33}), ("next", {}), ("scan", {})]

    # 执行结果回发到 command/result
    result_topics = [t for t, _p, _r in client.published if t == "mn-test/command/result"]
    assert result_topics

    unknown = run(mqtt_mod._handle_command("no_such_action", {}))
    assert unknown["code"] == 1
    assert "未知命令" in unknown["msg"]


def test_mqtt_message_parsing_is_fault_tolerant(fake_mqtt):
    _enable_mqtt()
    mqtt_mod.start()
    client = fake_mqtt.instances[-1]
    client.on_connect(client, None, {}, 0)

    class _Msg:
        def __init__(self, payload):
            self.payload = payload

    before = mqtt_mod.get_status()["commands"]
    mqtt_mod._on_message(client, None, _Msg(b"not-json"))
    mqtt_mod._on_message(client, None, _Msg(b'{"no_action": 1}'))
    assert mqtt_mod.get_status()["commands"] == before
    assert "解析失败" in mqtt_mod.get_status()["last_error"] or \
        "缺少 action" in mqtt_mod.get_status()["last_error"]


def test_mqtt_reconnect_backoff_sequence():
    assert [mqtt_mod._reconnect_delay(i) for i in range(7)] == [1, 2, 4, 8, 16, 32, 60]
    assert mqtt_mod._reconnect_delay(99) == mqtt_mod.MAX_RECONNECT_DELAY


def test_mqtt_config_change_restarts_bridge(monkeypatch):
    monkeypatch.setattr(config_router, "_create_background_task", lambda coro, name: coro.close())
    calls = []
    monkeypatch.setattr(mqtt_mod, "restart", lambda: calls.append("restart") or {"running": False})

    run(config_router._apply_config_side_effects({"mqtt_enabled": True}, ""))
    assert calls == ["restart"], "MQTT 配置变更必须触发连接重建"
