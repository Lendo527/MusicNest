"""F12: 插件式音源架构 — 动态发现、注册、聚合多音源

架构设计：
1. 插件目录 app/search/plugins/ 下每个 .py 文件实现一个 SearchProvider
2. PluginManager 启动时扫描插件目录，importlib 动态加载
3. config 配置启用的音源列表，未启用的插件不加载
4. 聚合搜索自动包含所有已启用的音源

插件示例结构：
    from app.search.base import SearchProvider, SearchResult, MusicFormat
    class QQMusicProvider(SearchProvider):
        @property
        def name(self) -> str:
            return "qqmusic"
        async def search(self, keyword, ...):
            ...
"""

import asyncio
import importlib
import logging
from pathlib import Path
from typing import Optional

from app.search.base import SearchProvider

logger = logging.getLogger("musicnest.plugins")


class PluginManager:
    """F12: 音源插件管理器

    动态发现、加载、注册音源插件。

    R5-A1: 插件 Provider 加载后必须写入 app.search 注册中心，
    否则 /api/search/online、/api/search/providers 看不到插件音源。
    """

    def __init__(self, plugins_dir: str = ""):
        self._plugins_dir = plugins_dir or str(Path(__file__).parent / "plugins")
        self._providers: dict[str, SearchProvider] = {}  # name -> provider instance
        self._provider_source: dict[str, str] = {}  # provider.name -> 插件文件名
        self._loaded: set[str] = set()  # 已尝试加载的插件文件名（避免重复 import）
        self._available: Optional[list[str]] = None  # discover() 进程级缓存
        self._available_mtime: Optional[tuple] = None  # R6-12: 目录签名，变化时失效缓存
        self._initialized = False  # R6-A5: 启动/配置后只自动加载一次
        self._empty_logged = False

    def discover(self) -> list[str]:
        """扫描插件目录，返回可用的插件名称列表（R6-12: 目录/文件变化时自动失效）"""
        plugins_path = Path(self._plugins_dir)
        try:
            exists = plugins_path.exists()
            dir_mtime = plugins_path.stat().st_mtime_ns if exists else 0
        except OSError:
            exists, dir_mtime = False, 0
        files = []
        if exists:
            try:
                files = [
                    p for p in plugins_path.glob("*.py")
                    if not p.name.startswith("_")
                ]
            except OSError:
                files = []
        # 目录 mtime 在部分文件系统上不可靠，签名同时纳入文件数与文件 mtime
        try:
            max_file_mtime = max((p.stat().st_mtime_ns for p in files), default=0)
        except OSError:
            max_file_mtime = 0
        signature = (dir_mtime, len(files), max_file_mtime)
        if self._available is not None and signature == self._available_mtime:
            return list(self._available)
        available = sorted(p.stem for p in files)
        self._available = available
        self._available_mtime = signature
        return list(available)

    def load_plugin(self, plugin_name: str) -> bool:
        """加载指定插件并注册到 app.search 注册中心

        Args:
            plugin_name: 插件文件名（不含 .py）

        Returns:
            True 至少加载一个 provider，False 失败
        """
        try:
            from app.search import BUILTIN_PROVIDER_NAMES, register_provider
            # 动态导入插件模块
            module_path = f"app.search.plugins.{plugin_name}"
            module = importlib.import_module(module_path)

            # R6-01: 只实例化插件模块自己定义的 Provider（避免 import 进来的基类/别名被重复实例化）
            loaded_any = False
            for attr_name in dir(module):
                attr = getattr(module, attr_name)
                if (isinstance(attr, type)
                        and issubclass(attr, SearchProvider)
                        and attr is not SearchProvider
                        and getattr(attr, "__module__", "") == module.__name__):
                    # 实例化 provider
                    try:
                        provider = attr()
                        # R6-01: 插件不得占用内置音源名，否则内置 kuwo/netease 会被顶掉
                        if provider.name in BUILTIN_PROVIDER_NAMES:
                            logger.warning(
                                "[Plugins] 插件 %s 使用内置音源名 %s，已忽略（请改用其他 name）",
                                plugin_name, provider.name,
                            )
                            continue
                        self._providers[provider.name] = provider
                        self._provider_source[provider.name] = plugin_name
                        # R5-A1: 关键一步——写入全局注册中心
                        register_provider(provider)
                        logger.info(f"[Plugins] 加载插件成功: {plugin_name} -> {provider.name}")
                        loaded_any = True
                    except Exception as e:
                        logger.warning(f"[Plugins] 插件实例化失败: {plugin_name} err={e}")

            if not loaded_any:
                logger.warning(f"[Plugins] 插件 {plugin_name} 未找到可用的 SearchProvider 子类")
                return False
            return True
        except Exception as e:
            logger.warning(f"[Plugins] 加载插件失败: {plugin_name} err={e}")
            return False

    def load_all(self, enabled_list: Optional[list[str]] = None) -> dict[str, SearchProvider]:
        """加载所有可用插件或指定列表（幂等，可被接口高频调用）

        Args:
            enabled_list: 启用的插件名列表；None 时读配置 search_sources
                          （为空表示启用全部插件）

        Returns:
            {name: provider} 字典
        """
        available = self.discover()
        if not available:
            # 只在首次打一条，避免每次搜索都刷日志（R5-06 日志噪音）
            if not self._empty_logged:
                logger.debug("[Plugins] 插件目录为空或不存在: %s", self._plugins_dir)
                self._empty_logged = True
            return {}

        if enabled_list is None:
            try:
                from app.config import config
                configured = config.get("search_sources", []) or []
            except Exception:
                configured = []
            to_load = [n for n in configured if n in available] if configured else available
        else:
            to_load = [n for n in enabled_list if n in available]
            # R6-12: search_sources 里可能同时写内置音源名（kuwo/netease）和插件文件名，
            # 内置名不是"缺失的插件"，不能再对它们打 WARNING。
            from app.search import BUILTIN_PROVIDER_NAMES
            unknown = [
                n for n in enabled_list
                if n not in available and n not in BUILTIN_PROVIDER_NAMES
            ]
            if unknown:
                logger.warning(f"[Plugins] 插件不在可用列表中: {unknown}（可用: {available}）")

        for plugin_name in to_load:
            if plugin_name in self._loaded:
                continue
            self._loaded.add(plugin_name)
            self.load_plugin(plugin_name)

        return self._providers

    def apply_enabled(self, enabled_list: Optional[list[str]]) -> None:
        """R5-A1: 配置变更后即时启停插件音源（未启用/被删除的插件从注册中心移除）

        enabled_list 为空表示"启用全部插件"；非空时只保留其中列出的插件文件。
        """
        from app.search import unregister_provider

        available = set(self.discover())
        enabled = set(enabled_list or []) or available
        for name in list(self._providers):
            source_file = self._provider_source.get(name, name)
            # R6-12: 插件文件被删除后也要回收，不能只处理 available & enabled
            if source_file not in available or source_file not in enabled:
                provider = self._providers.pop(name, None)
                self._provider_source.pop(name, None)
                unregister_provider(name)
                if provider is not None:
                    self._close_provider(provider, name)
                logger.info(f"[Plugins] 音源已停用: {name}")
        for plugin_name in available & enabled:
            self._loaded.discard(plugin_name)
        self._initialized = True
        self.load_all(list(enabled))

    def ensure_loaded(self) -> dict[str, SearchProvider]:
        """R6-A5: 幂等初始化入口（启动/首次读取注册中心时各只走一次）"""
        if self._initialized:
            return self._providers
        self._initialized = True
        return self.load_all()

    def get_provider(self, name: str) -> Optional[SearchProvider]:
        """获取指定音源的 provider"""
        return self._providers.get(name)

    def get_provider_source(self, name: str) -> str:
        """R6-A9: 返回 Provider 对应的插件文件名（内置音源返回空串）"""
        return self._provider_source.get(name, "")

    def _close_provider(self, provider: SearchProvider, name: str) -> None:
        """R6-A9: 音源停用/卸载时释放其持有的资源（close 可为同步或异步）"""
        close = getattr(provider, "close", None)
        if not callable(close):
            return
        try:
            result = close()
            if asyncio.iscoroutine(result):
                try:
                    loop = asyncio.get_running_loop()
                except RuntimeError:
                    # 无运行中的事件循环（如进程退出/同步测试）：直接关闭协程
                    result.close()
                    return

                async def _safe_close():
                    try:
                        await result
                    except Exception as e:
                        logger.debug("[Plugins] 关闭音源 %s 失败（忽略）: %s", name, e)

                loop.create_task(_safe_close())
        except Exception as e:
            logger.debug("[Plugins] 关闭音源 %s 失败（忽略）: %s", name, e)

    async def aclose_all(self) -> None:
        """R6-A9: 应用关闭时释放全部音源资源（内置 Provider 默认 no-op）"""
        for name, provider in list(self._providers.items()):
            try:
                await provider.close()
            except Exception as e:
                logger.debug("[Plugins] 关闭音源 %s 失败（忽略）: %s", name, e)

    def get_all_providers(self) -> dict[str, SearchProvider]:
        """获取所有已加载的 provider"""
        return self._providers

    def unload_plugin(self, name: str) -> None:
        """卸载插件（同时从全局注册中心移除）"""
        if name in self._providers:
            provider = self._providers.pop(name)
            self._provider_source.pop(name, None)
            try:
                from app.search import unregister_provider
                unregister_provider(name)
            except Exception:
                pass
            self._close_provider(provider, name)
            logger.info(f"[Plugins] 已卸载: {name}")


# 全局插件管理器实例
plugin_manager = PluginManager()


def ensure_plugins_loaded() -> None:
    """R5-A1/R6-A5: 启动期加载一次插件音源（失败降级为内置两源，不影响服务启动）"""
    try:
        plugin_manager.ensure_loaded()
    except Exception as e:
        logger.warning(f"[Plugins] 启动期加载失败（忽略）: {e}")
