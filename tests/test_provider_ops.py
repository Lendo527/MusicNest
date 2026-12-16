"""R6-A9: Provider 元数据 / 健康 / 启停 / 生命周期用例（v0.0.97）

覆盖：
  * 内置 Provider 的 label/color/health 与能力表输出；
  * 插件 Provider 的默认元数据（label=name、color=secondary、health=unknown）；
  * /api/search/plugins 启停视图、/api/sources/health 的 providers 健康位；
  * 停用/卸载/应用关闭时的 close() 生命周期。

全部为进程内假对象，不访问外网/真机。
"""

import asyncio

import app.search as search_mod
from app.routers import config as config_router
from app.routers import download as download_router
from app.search.base import SearchProvider
from app.search.plugin_manager import PluginManager


class _DummyProvider(SearchProvider):
    def __init__(self, name="r7a9", health_state="unknown"):
        self._name = name
        self._health_state = health_state
        self.closed = 0

    @property
    def name(self):
        return self._name

    async def search(self, keyword, limit=10, search_type="music", skip_formats=False, cookie=""):
        return []

    async def get_artist_detail(self, artist_id):
        return {}

    async def get_album_detail(self, album_id):
        return {}

    async def health(self):
        return {"state": self._health_state}

    async def close(self):
        self.closed += 1


def run(coro):
    return asyncio.run(coro)


def test_builtin_provider_metadata():
    providers = search_mod.get_all_providers()
    assert providers["kuwo"].label == "酷我"
    assert providers["kuwo"].color == "warning"
    assert providers["netease"].label == "网易云"
    assert providers["netease"].color == "danger"
    assert run(providers["kuwo"].health())["state"] in {"ok", "stale", "failed"}
    assert run(providers["netease"].health())["state"] in {"ok", "stale", "failed", "unknown"}


def test_plugin_default_metadata_and_lifecycle():
    provider = _DummyProvider()
    assert provider.label == "r7a9"
    assert provider.color == "secondary"
    assert run(provider.health()) == {"state": "unknown"}
    run(provider.close())


def test_providers_endpoint_exposes_display_metadata():
    data = run(download_router.api_search_providers())["data"]
    by_name = {p["name"]: p for p in data}
    assert by_name["kuwo"]["label"] == "酷我"
    assert by_name["kuwo"]["color"] == "warning"
    assert by_name["kuwo"]["kind"] == "builtin"
    assert by_name["netease"]["kind"] == "builtin"
    # 能力表原有字段仍在（前端音质下拉依赖）
    assert by_name["kuwo"]["formats"]


def test_search_plugins_endpoint_shape():
    data = run(download_router.api_search_plugins())["data"]
    assert isinstance(data["providers"], list)
    assert isinstance(data["available_plugins"], list)
    assert isinstance(data["enabled_plugins"], list)
    assert isinstance(data["search_sources"], list)
    names = {p["name"] for p in data["providers"]}
    assert {"kuwo", "netease"} <= names


def test_sources_health_contains_provider_health():
    data = run(config_router.api_sources_health())["data"]
    providers = data["providers"]
    assert {"kuwo", "netease"} <= set(providers)
    assert providers["kuwo"]["kind"] == "builtin"
    assert providers["kuwo"]["label"] == "酷我"
    assert "state" in providers["kuwo"]["health"]


def test_plugin_health_visible_in_sources_health():
    fake = _DummyProvider(name="r7a9_ok", health_state="ok")
    search_mod.register_provider(fake)
    try:
        data = run(config_router.api_sources_health())["data"]
        assert data["providers"]["r7a9_ok"]["health"]["state"] == "ok"
        assert data["providers"]["r7a9_ok"]["kind"] == "plugin"
    finally:
        search_mod.unregister_provider("r7a9_ok")


def test_plugin_disable_calls_close(tmp_path, monkeypatch):
    import time

    import app.search.plugins as plugins_pkg

    plugin = tmp_path / "r7a9_close.py"
    plugin.write_text(
        "from app.search.base import SearchProvider\n\n"
        "class CloseProvider(SearchProvider):\n"
        "    closed = 0\n"
        "    @property\n"
        "    def name(self):\n"
        "        return 'r7a9_close'\n\n"
        "    async def search(self, keyword, limit=10, search_type='music', "
        "skip_formats=False, cookie=''):\n"
        "        return []\n\n"
        "    async def get_artist_detail(self, artist_id):\n"
        "        return {}\n\n"
        "    async def get_album_detail(self, album_id):\n"
        "        return {}\n\n"
        "    async def close(self):\n"
        "        type(self).closed += 1\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(plugins_pkg, "__path__", [str(tmp_path)] + list(plugins_pkg.__path__))
    pm = PluginManager(str(tmp_path))

    async def _scenario():
        pm.apply_enabled([])
        provider = search_mod.get_provider("r7a9_close")
        assert provider is not None
        plugin.unlink()
        time.sleep(0.01)  # 目录 mtime 精度兜底
        pm.apply_enabled([])
        await asyncio.sleep(0)  # 让 close 任务跑完
        return type(provider).closed

    try:
        assert run(_scenario()) == 1
    finally:
        search_mod.unregister_provider("r7a9_close")


def test_aclose_all_releases_plugins():
    pm = PluginManager("")
    provider = _DummyProvider(name="r7a9_aclose")
    pm._providers[provider.name] = provider
    run(pm.aclose_all())
    assert provider.closed == 1


def test_settings_page_exposes_source_controls():
    """R6-A9: 前端无构建链，用源码契约护栏保证设置页入口存在（R6-A11 后扫全部模块）"""
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    html = (root / "app" / "templates" / "index.html").read_text(encoding="utf-8")
    js = "\n".join(
        p.read_text(encoding="utf-8")
        for p in sorted((root / "app" / "static" / "js").rglob("*.js"))
    )
    assert 'id="cfgSearchSources"' in html
    assert 'id="cfgNeteaseEnabled"' in html
    assert "loadSearchSources" in js
    assert "cfg-plugin-source" in js
    assert "/api/search/plugins" in js
    # 来源标签/徽标改为能力表驱动
    assert "caps.label" in js
    assert "caps.color" in js
