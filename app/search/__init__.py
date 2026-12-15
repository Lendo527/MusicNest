"""音乐搜索模块 - Provider 注册中心

统一入口：
    from app.search import get_provider, get_all_providers

    provider = get_provider("kuwo")
    results = await provider.search("周杰伦")
"""

from typing import Optional
import logging

from app.search.base import SearchProvider, SearchResult, MusicFormat

logger = logging.getLogger("musicnest.search")

_PROVIDERS: dict[str, SearchProvider] = {}


def register_provider(provider: SearchProvider) -> None:
    """注册一个搜索提供者（幂等：同名覆盖）"""
    _PROVIDERS[provider.name] = provider


def unregister_provider(name: str) -> None:
    """R5-A1: 卸载插件音源时从注册中心移除（不影响内置 kuwo/netease）"""
    if name in ("kuwo", "netease"):
        return
    _PROVIDERS.pop(name, None)


def get_provider(name: str) -> Optional[SearchProvider]:
    """按名称获取搜索提供者"""
    return _PROVIDERS.get(name)


def get_all_providers() -> dict[str, SearchProvider]:
    """获取所有已注册的提供者（A2：首次调用时自动初始化内置 Provider）"""
    _ensure_init()
    return dict(_PROVIDERS)


def _init_default_providers() -> None:
    """懒加载注册默认 Provider（避免循环导入）"""
    if _PROVIDERS:
        return
    try:
        from app.search.kuwo import KuwoProvider
        register_provider(KuwoProvider())
    except Exception as e:
        logger.warning(f"Provider kuwo 注册失败: {e}")
    try:
        from app.search.netease import NeteaseProvider
        register_provider(NeteaseProvider())
    except Exception as e:
        logger.warning(f"Provider netease 注册失败: {e}")


# 首次访问时自动初始化
def _ensure_init():
    if not _PROVIDERS:
        _init_default_providers()


__all__ = [
    "SearchProvider", "SearchResult", "MusicFormat",
    "register_provider", "unregister_provider", "get_provider", "get_all_providers",
]
