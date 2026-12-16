"""搜索接口抽象层 - 统一结果结构 + Provider ABC"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Optional


@dataclass
class MusicFormat:
    """音质格式"""
    name: str       # "FLAC", "320K", "128K"
    bitrate: int    # kbps, e.g. 2000, 320, 128
    type: str       # "flac", "mp3", "wav"
    url: Optional[str] = None  # 下载 URL（可能为空，需实时获取）


class ProviderUnavailable(Exception):
    """R5-02(优化): 音源本身不可用（网关全失败 / 缺 Cookie），用于区分"真 0 条"

    调用方捕获后可给出"音源坏了"的原因，而不是误报"未找到匹配结果"。
    """

    def __init__(self, source: str, reason: str = ""):
        self.source = source
        self.reason = reason or f"{source} 不可用"
        super().__init__(self.reason)


@dataclass
class SearchResult:
    """统一搜索结果"""
    id: str                 # 唯一标识，格式: "kuwo_12345" / "netease_12345"
    title: str
    artist: str
    album: str
    cover: Optional[str] = None
    source: str = "kuwo"    # "kuwo" | "netease"
    duration: int = 0       # 秒
    formats: list[MusicFormat] = field(default_factory=list)
    artist_id: str = ""      # 歌手 ID
    album_id: str = ""       # 专辑 ID

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "title": self.title,
            "artist": self.artist,
            "album": self.album,
            "cover": self.cover,
            "source": self.source,
            "duration": self.duration,
            "artist_id": self.artist_id,
            "album_id": self.album_id,
            "formats": [
                {"name": f.name, "bitrate": f.bitrate, "type": f.type, "url": f.url}
                for f in self.formats
            ],
        }


class SearchProvider(ABC):
    """音源搜索提供者抽象基类

    各音源（酷我/网易云）实现此接口，统一被 main.py 调用，
    便于后续扩展新音源（如 QQ 音乐）只需新增一个 Provider 子类。
    """

    @property
    @abstractmethod
    def name(self) -> str:
        """音源名称，如 kuwo / netease"""

    @property
    def label(self) -> str:
        """R6-A9: 前端展示名（插件未覆盖时回退为 name）"""
        return self.name

    @property
    def color(self) -> str:
        """R6-A9: 前端徽标颜色（Bootstrap 语义色名，默认 secondary）"""
        return "secondary"

    async def health(self) -> dict:
        """R6-A9: 音源健康度（默认 unknown，内置音源按各自网关状态覆盖）

        返回 {"state": "ok|stale|failed|unknown", ...}，供 /api/sources/health
        与设置页音源列表展示；未知插件不需要实现。
        """
        return {"state": "unknown"}

    async def close(self) -> None:
        """R6-A9: 释放音源持有的连接/客户端（默认无资源可释放）"""
        return None

    @property
    def capabilities(self) -> dict:
        """A2: 音源能力表（前端音质下拉/来源徽标/下载入口据此渲染）

        formats: 支持的音质档位；lyrics/playlist/album/artist: 是否支持该能力；
        needs_cookie: 是否依赖 Cookie 才能获取完整结果。
        """
        return {
            "formats": [],
            "lyrics": False,
            "playlist": False,
            "album": True,
            "artist": True,
            "needs_cookie": False,
        }

    @abstractmethod
    async def search(self, keyword: str, limit: int = 10,
                     search_type: str = "music",
                     skip_formats: bool = False,
                     cookie: str = "") -> list[SearchResult]:
        """关键词搜索

        Args:
            keyword: 搜索关键词
            limit: 返回结果数量上限
            search_type: "music"(歌曲) | "artist"(歌手) | "album"(专辑)
            skip_formats: True 时跳过格式信息获取（加速搜索）
            cookie: 部分音源需要（如网易云）
        """

    @abstractmethod
    async def get_artist_detail(self, artist_id: str) -> dict:
        """获取歌手详情（基本信息 + 热门歌曲 + 专辑列表）"""

    @abstractmethod
    async def get_album_detail(self, album_id: str) -> dict:
        """获取专辑详情（基本信息 + 曲目列表）"""

    # ===== R5-A3: 下载/歌词/歌单扩展方法（带默认实现，新增音源可不实现）=====
    async def get_download_url(self, music_id: str, quality: str = "flac",
                               cookie: str = "") -> Optional[str]:
        """按音质解析可下载/可播放的直链（默认不支持，返回 None）"""
        return None

    async def get_lyrics(self, music_id: str, cookie: str = "") -> Optional[str]:
        """按歌曲 ID 获取 LRC 歌词原文（默认不支持，返回 None）"""
        return None

    async def playlist_tracks(self, playlist_id: str, cookie: str = "") -> list[SearchResult]:
        """获取歌单曲目（默认不支持，返回空列表）"""
        return []
