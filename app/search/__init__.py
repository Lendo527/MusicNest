"""音乐搜索模块 - Provider 注册中心

统一入口：
    from app.search import get_provider, get_all_providers

    provider = get_provider("kuwo")
    results = await provider.search("周杰伦")
"""

import importlib
from typing import Optional
import logging

from app.search.base import SearchProvider, SearchResult, MusicFormat

logger = logging.getLogger("musicnest.search")

# R6-01: 内置音源名单（插件不得同名覆盖，否则内置 kuwo/netease 会在插件先加载时丢失）
BUILTIN_PROVIDER_NAMES = frozenset({"kuwo", "netease"})

# 内置音源类路径：(注册名, 模块, 类名)
_BUILTIN_SPECS = (
    ("kuwo", "app.search.kuwo", "KuwoProvider"),
    ("netease", "app.search.netease", "NeteaseProvider"),
)

_PROVIDERS: dict[str, SearchProvider] = {}
# R6-01: 内置 Provider 实例身份表，用于识别"谁才是内置实现"
_BUILTIN_INSTANCES: dict[str, SearchProvider] = {}


def register_provider(provider: SearchProvider) -> None:
    """注册一个搜索提供者（同名覆盖幂等），但内置音源名受保护

    R6-01: 插件先加载 / 插件把 name 写成 kuwo / 卸载内置音源三条路径都可能
    让内置实现消失。这里用实例身份判断：内置名只允许内置实例注册。
    """
    name = getattr(provider, "name", "") or ""
    if not name:
        logger.warning("[Search] 拒绝注册无名 Provider: %r", provider)
        return
    if name in BUILTIN_PROVIDER_NAMES and _BUILTIN_INSTANCES.get(name) is not provider:
        logger.warning(
            "[Search] 拒绝覆盖内置音源 %s（来自 %s），请为插件使用其他 name",
            name, type(provider).__module__,
        )
        return
    _PROVIDERS[name] = provider


def unregister_provider(name: str) -> None:
    """R5-A1/R6-01: 卸载插件音源时从注册中心移除（内置 kuwo/netease 不可卸载）"""
    if name in BUILTIN_PROVIDER_NAMES:
        return
    _PROVIDERS.pop(name, None)


def get_provider(name: str) -> Optional[SearchProvider]:
    """按名称获取搜索提供者（R6-01: 首次访问同样补齐内置音源）"""
    _ensure_init()
    return _PROVIDERS.get(name)


def get_all_providers() -> dict[str, SearchProvider]:
    """获取所有已注册的提供者（A2/R6-A5：内置 Provider + 插件音源统一在此初始化）"""
    _ensure_init()
    _ensure_plugins()
    return dict(_PROVIDERS)


def _ensure_plugins() -> None:
    """R6-A5: 插件加载收敛到注册中心入口，调用方不再各自 load_all()

    失败降级为内置音源；ensure_loaded 幂等，不会每个请求都重新扫描插件目录。
    """
    try:
        from app.search.plugin_manager import plugin_manager
        plugin_manager.ensure_loaded()
    except Exception as e:
        logger.debug("[Search] 插件音源初始化失败（忽略）: %s", e)


def _init_default_providers() -> None:
    """懒加载注册默认 Provider（缺谁补谁，避免循环导入）

    R6-01: 不再用 `if _PROVIDERS: return` 短路——插件先加载会让内置音源被跳过。
    已有同名实例（含测试注入的替身）时保留现状，只在"缺失"时补齐。
    """
    for name, module_name, class_name in _BUILTIN_SPECS:
        if name in _PROVIDERS:
            continue
        try:
            module = importlib.import_module(module_name)
            provider = getattr(module, class_name)()
            # 先登记身份再注册，register_provider 才能识别它是内置实例
            _BUILTIN_INSTANCES[name] = provider
            register_provider(provider)
        except Exception as e:
            logger.warning(f"Provider {name} 注册失败: {e}")


# 首次访问时自动初始化
def _ensure_init():
    if all(name in _PROVIDERS for name in BUILTIN_PROVIDER_NAMES):
        return
    _init_default_providers()


__all__ = [
    "SearchProvider", "SearchResult", "MusicFormat",
    "BUILTIN_PROVIDER_NAMES",
    "register_provider", "unregister_provider", "get_provider", "get_all_providers",
]
