"""R6-A10: core.py 拆分后的护栏（兼容导出 / 晚绑定语义 / 路由表逐条一致）

拆分口径：app/core.py 只保留共享状态与兼容导出，业务代码搬到 app/core_*.py；
拆分模块统一用 `_core.<name>` 晚绑定访问 core 的符号，因此
`core.monitor = None`、`core.miot_client = fake`、`core._sleep_timer_task = task`
这类重绑定/monkeypatch 必须和拆分前一样生效。
"""

import ast
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import app.core as core
import app.core_config
import app.core_media
import app.core_playback
import app.core_timers
import app.core_voice
import app.core_voice_exec

ROOT = Path(__file__).resolve().parents[1]
ROUTE_SNAPSHOT = Path(__file__).resolve().parent / "routes_snapshot.json"


def run(coro):
    return asyncio.run(coro)


# ===== 兼容导出层 =====

def test_core_all_names_resolvable():
    missing = [n for n in core.__all__ if not hasattr(core, n)]
    assert not missing, f"core.__all__ 里有无法解析的符号: {missing}"


def test_every_name_imported_from_core_exists():
    """routers / main 从 app.core 导入的名字必须全部存在（拆分漏搬即失败）"""
    missing = []
    for path in (ROOT / "app").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "app.core":
                for alias in node.names:
                    name = alias.asname or alias.name
                    if not hasattr(core, name):
                        missing.append(f"{path.relative_to(ROOT)}:{name}")
    assert not missing, f"app.core 缺少这些被导入的符号: {missing}"


def test_reexports_point_to_split_module_objects():
    """re-export 必须是同一对象（不是复制/包装），保证身份与 patch 语义不变"""
    assert core._sleep_timer is app.core_timers._sleep_timer
    assert core._on_voice_message is app.core_voice._on_voice_message
    assert core._exec_play_song is app.core_voice_exec._exec_play_song
    assert core._play_on_device is app.core_playback._play_on_device
    assert core._cleanup_cover_cache is app.core_media._cleanup_cover_cache
    assert core._validate_config_updates is app.core_config._validate_config_updates
    # 可变全局同样共享同一对象
    assert core.play_state is not None
    assert core._alarm_tasks is app.core_timers._alarm_tasks
    assert core._transcode_status is app.core_media._transcode_status


def test_core_py_is_thin_compat_layer():
    """core.py 只留状态与导出（<=900 行），业务代码在 core_*.py"""
    core_lines = len((ROOT / "app" / "core.py").read_text(encoding="utf-8").splitlines())
    assert core_lines <= 900, f"core.py 仍偏大（{core_lines} 行），拆分可能被回退"
    for mod in ("core_proxy", "core_tasks", "core_timers", "core_voice", "core_voice_exec",
                "core_playback", "core_lifecycle", "core_media", "core_files",
                "core_config", "core_utils"):
        assert (ROOT / "app" / f"{mod}.py").is_file(), f"缺少拆分模块 app/{mod}.py"


# ===== 晚绑定（可重绑定全局）语义 =====

def test_rebinding_miot_client_visible_in_split_module(monkeypatch):
    """core.miot_client = fake 必须被 core_voice_exec 里的执行层看到"""
    calls = []

    class FakeMiot:
        async def stop_all_media(self, device_id):
            calls.append(device_id)
            return True

    monkeypatch.setattr(core, "miot_client", FakeMiot())
    backup = (core.play_state.is_playing, core.play_state._play_start_time)
    core.play_state.is_playing = True
    try:
        text = run(core._exec_stop("dev1", "停止播放", None))
    finally:
        core.play_state.is_playing, core.play_state._play_start_time = backup
    assert calls == ["dev1"], "拆分模块没有走 _core.miot_client 晚绑定"
    assert text == "已停止播放"


def test_patched_core_function_used_by_split_module(monkeypatch):
    """monkeypatch core._create_background_task 必须影响 core_voice_exec 的调用点"""
    names = []

    def _fake_create(coro, name=""):
        names.append(name)
        coro.close()
        return None

    monkeypatch.setattr(core, "_create_background_task", _fake_create)
    text = run(core._exec_download("dev1", "下载 青花瓷", SimpleNamespace(argument="青花瓷")))
    assert names == ["voice_download"]
    assert text == "正在后台下载: 青花瓷"


def test_rebinding_sleep_timer_state_visible_in_timers(monkeypatch):
    """core._sleep_timer_task 是 core 侧的唯一真源（定时器读同一份状态）"""
    sentinel = object()
    monkeypatch.setattr(core, "_sleep_timer_task", sentinel)
    assert app.core_timers._core._sleep_timer_task is sentinel


# ===== 路由表逐条一致 =====

def test_route_table_matches_snapshot():
    """path + methods + operationId（含路由名）必须与拆分前逐条一致

    快照由拆分前基线生成；新增/删除路由时请同步更新 tests/routes_snapshot.json。
    """
    from app.main import app

    spec = app.openapi()
    rows = []
    for path, item in spec["paths"].items():
        for method, op in item.items():
            rows.append([path, method.upper(), op.get("operationId")])
    rows.sort()
    expected = json.loads(ROUTE_SNAPSHOT.read_text(encoding="utf-8"))
    assert rows == expected, (
        "路由表与快照不一致（拆分/改动不应改变路由面）；"
        f"新增 {len(set(map(tuple, rows)) - set(map(tuple, expected)))} 条，"
        f"缺失 {len(set(map(tuple, expected)) - set(map(tuple, rows)))} 条"
    )
