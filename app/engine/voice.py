"""
语音指令匹配引擎 — 规则匹配路径
==================================

从 TypeScript 源码移植: songloft-plugin-miot/src/voicecmd/engine.ts

仅负责将用户语音文本匹配到预定义的语音指令，不执行播放逻辑。
播放执行逻辑在 player.py 中实现。

核心策略：跨优先级最长关键词匹配（包含匹配），关键词后的文本作为 argument。
"""

from __future__ import annotations

import logging
import time
from collections import deque
from dataclasses import dataclass
from typing import Optional

logger = logging.getLogger("musicnest.voice")


# ===== 类型定义 =====

@dataclass
class VoiceCommand:
    """语音指令定义

    Attributes:
        type: 指令类型（play_song / play_playlist / set_play_mode / set_volume /
              next / previous / stop / download_current / download / create_alarm）
        keywords: 触发关键词列表
        param: 附加参数（如 set_play_mode 的 random/single/loop/order，set_volume 的 absolute/up/down）
        enabled: 是否启用
        id: 稳定标识（N-7：前端按 id 编辑/删除，避免数组下标漂移）
    """
    type: str
    keywords: list[str]
    param: Optional[str] = None
    enabled: bool = True
    id: Optional[str] = None


@dataclass
class MatchResult:
    """口令匹配结果

    Attributes:
        command: 匹配到的语音指令
        keyword: 实际匹配到的关键词
        argument: 关键词之后的文本（去除首尾空白）
    """
    command: VoiceCommand
    keyword: str
    argument: str


# ===== 优先级映射（数字越小优先级越高）=====

_COMMAND_PRIORITY: dict[str, int] = {
    "play_song": 1,
    "play_playlist": 2,
    "set_play_mode": 3,
    "set_volume": 4,
    "next": 5,
    "previous": 6,
    "stop": 7,
    "download_current": 8,
    "download": 9,
    "create_alarm": 10,
    # 以下指令由 main.py 正则直接匹配，VoiceEngine 通常不会命中（正则优先处理），
    # 但仍需注册优先级，以便用户禁用时 VoiceEngine 也跳过
    "sleep_timer": 11,
    "sleep_timer_end_song": 12,
    "sleep_timer_end_album": 13,
    "cancel_timer": 14,
    "query_current_song": 15,
    "seek_forward": 16,
    "seek_backward": 17,
    "seek_start": 18,
    "play_artist": 19,
    "play_favorite": 20,
    "play_recent": 21,
    # R6-B9: 全屋语音（用户自行添加关键词；未开启多房间时 handler 只回提示）
    "multiroom_play": 2,
    "multiroom_stop": 3,
}


# ===== 默认语音指令（24 条规则：15 条精确匹配 + 9 条正则展示）=====

def _default_commands() -> list[VoiceCommand]:
    """获取默认语音口令配置（24 条）

    前 15 条由 VoiceEngine 精确关键词匹配，后 9 条由 main.py 正则直接匹配（模糊匹配）。
    正则指令的关键词仅用于前端展示和 enabled 开关，实际匹配走 main.py 硬编码正则。

    翻译自 Go 源码: plugins/songloft-plugin-xiaomi/config/manager.go GetDefaultVoiceCommands()
    """
    return [
        VoiceCommand(
            type="play_playlist",
            keywords=["播放歌单", "放歌单", "播放列表"],
            enabled=True,
        ),
        VoiceCommand(
            type="play_song",
            keywords=["播放歌曲", "放歌曲", "我想听", "播放"],
            enabled=True,
        ),
        VoiceCommand(
            type="set_play_mode",
            keywords=["随机播放", "随机模式"],
            param="random",
            enabled=True,
        ),
        VoiceCommand(
            type="set_play_mode",
            keywords=["单曲循环", "循环播放这首"],
            param="single",
            enabled=True,
        ),
        VoiceCommand(
            type="set_play_mode",
            keywords=["列表循环", "循环播放"],
            param="loop",
            enabled=True,
        ),
        VoiceCommand(
            type="set_play_mode",
            keywords=["顺序播放"],
            param="order",
            enabled=True,
        ),
        VoiceCommand(
            type="set_volume",
            keywords=["静音", "静音模式", "别出声", "关闭音量", "关掉音量", "关掉声音"],
            param="absolute",
            enabled=True,
        ),
        VoiceCommand(
            type="set_volume",
            keywords=["设置音量", "音量调到", "音量", "声音", "声音调到"],
            param="absolute",
            enabled=True,
        ),
        VoiceCommand(
            type="set_volume",
            keywords=["大声一点", "声音大一点", "音量大一点",
                      "音量调大", "调大音量", "大点声", "大声点", "声音调大",
                      "增大音量", "音量增大", "声音大点"],
            param="up",
            enabled=True,
        ),
        VoiceCommand(
            type="set_volume",
            keywords=["小声一点", "声音小一点", "音量小一点",
                      "音量调小", "调小音量", "小点声", "小声点", "声音调小",
                      "减小音量", "音量减小", "声音小点"],
            param="down",
            enabled=True,
        ),
        VoiceCommand(
            type="next",
            keywords=["下一首", "切歌", "换一首", "下一曲"],
            enabled=True,
        ),
        VoiceCommand(
            type="previous",
            keywords=["上一首", "上一曲"],
            enabled=True,
        ),
        VoiceCommand(
            type="stop",
            keywords=["停止播放", "停止", "别播了", "关掉音乐", "关闭音乐"],
            enabled=True,
        ),
        VoiceCommand(
            type="download_current",
            keywords=["下载当前歌曲", "下载这首歌", "下载当前", "下载此歌"],
            enabled=True,
        ),
        VoiceCommand(
            type="download",
            keywords=["下载歌曲", "下载"],
            enabled=True,
        ),
        VoiceCommand(
            type="create_alarm",
            keywords=["设置闹钟", "新建闹钟", "添加闹钟"],
            enabled=True,
        ),
        # ===== 正则指令（main.py 正则直接匹配，关键词仅用于展示和 enabled 开关）=====
        VoiceCommand(
            type="sleep_timer",
            keywords=["分钟后停止", "分钟停止", "定时分钟"],
            enabled=True,
        ),
        VoiceCommand(
            type="sleep_timer_end_song",
            keywords=["播完这首停", "播完这首歌停"],
            param="end_of_song",
            enabled=True,
        ),
        VoiceCommand(
            type="sleep_timer_end_album",
            keywords=["播完专辑停", "播完这张专辑停"],
            param="end_of_album",
            enabled=True,
        ),
        VoiceCommand(
            type="cancel_timer",
            keywords=["取消定时", "取消睡眠定时", "关掉定时"],
            enabled=True,
        ),
        VoiceCommand(
            type="query_current_song",
            keywords=["什么歌", "啥歌", "现在放什么"],
            enabled=True,
        ),
        VoiceCommand(
            type="seek_forward",
            keywords=["快进", "前进"],
            enabled=True,
        ),
        VoiceCommand(
            type="seek_backward",
            keywords=["后退", "倒退"],
            enabled=True,
        ),
        VoiceCommand(
            type="seek_start",
            keywords=["回到开头", "从头开始", "重新开始"],
            enabled=True,
        ),
        VoiceCommand(
            type="play_artist",
            keywords=["播放的歌"],
            enabled=True,
        ),
        # P1-7: 收藏 / 最近播放语音入口
        VoiceCommand(
            type="play_favorite",
            keywords=["播放我喜欢的", "播放收藏", "我的收藏", "我喜欢的歌"],
            enabled=True,
        ),
        VoiceCommand(
            type="play_recent",
            keywords=["播放最近播放", "最近听的歌", "播放最近添加"],
            enabled=True,
        ),
    ]


# ===== VoiceEngine =====

class VoiceEngine:
    """语音指令匹配引擎

    接收用户语音文本，按优先级和关键词长度进行跨优先级最长关键词匹配。

    Usage::

        engine = VoiceEngine()
        result = engine.handle_message("播放歌单 我喜欢的音乐")
        if result:
            print(f"Matched: {result.command.type} arg={result.argument}")
    """

    def __init__(
        self,
        commands: Optional[list[VoiceCommand]] = None,
    ) -> None:
        """初始化引擎

        Args:
            commands: 自定义语音指令列表。若为 None，使用默认 15 条规则。
        """
        self._commands: list[VoiceCommand] = list(
            commands if commands is not None else _default_commands()
        )
        self._enabled: bool = True
        # R4-12: 最近 20 条未命中 query（内存环形缓冲，供语音页"未命中"列表调词）
        self._recent_misses: deque = deque(maxlen=20)

    def record_miss(self, query: str) -> None:
        """R4-12: 记录一条未命中文本（去重后按最新时间排队）"""
        text = (query or "").strip()
        if not text:
            return
        self._recent_misses.append({"query": text[:100], "at": time.time()})

    def get_recent_misses(self) -> list[dict]:
        """R4-12: 返回最近未命中（最新在前）"""
        return list(reversed(self._recent_misses))

    # ---- 公开属性 ----

    @property
    def enabled(self) -> bool:
        """引擎是否启用"""
        return self._enabled

    @enabled.setter
    def enabled(self, value: bool) -> None:
        """设置引擎启用状态"""
        self._enabled = value
        state = "启用" if value else "停用"
        logger.info(f"[VoiceEngine] 语音引擎已{state}")

    # ---- 指令管理 ----

    @property
    def commands(self) -> list[VoiceCommand]:
        """返回当前所有指令（只读副本）"""
        return list(self._commands)

    def add_command(self, command: VoiceCommand) -> None:
        """添加一条语音指令"""
        self._commands.append(command)

    def remove_command(self, index: int) -> Optional[VoiceCommand]:
        """移除指定索引的语音指令，返回被移除的指令或 None"""
        if 0 <= index < len(self._commands):
            return self._commands.pop(index)
        return None

    def set_commands(self, commands: list[VoiceCommand]) -> None:
        """整体替换指令列表"""
        self._commands = list(commands)

    # ---- 核心方法 ----

    def handle_message(self, query: str) -> Optional[MatchResult]:
        """处理用户语音消息，返回匹配结果或 None

        开头优先 + 最长关键词匹配策略：

        1. 遍历所有已启用的语音指令
        2. 对每条指令的所有关键词，在 query 中做包含匹配（str.find）
        3. 在所有命中里，优先取 **idx 更小**者（query 开头的关键词优先，避免误判）
        4. idx 相同时，取关键词**字符数最长**者
        5. idx 和长度都相同时，取**优先级高**（数字小）者

        防止短关键词（如"播放"）窃取更长关键词（如"播放歌单"）的匹配，
        同时避免 query 中间出现的关键词误命中。

        Args:
            query: 用户语音文本

        Returns:
            MatchResult 或 None（未匹配到任何指令）
        """
        if not self._enabled:
            logger.debug("[VoiceEngine] 引擎未启用，跳过匹配")
            return None

        if not query or not query.strip():
            return None

        enabled_commands = [
            (cmd, _COMMAND_PRIORITY.get(cmd.type, 99))
            for cmd in self._commands
            if cmd.enabled
        ]

        if not enabled_commands:
            logger.debug("[VoiceEngine] 无已启用的指令")
            return None

        logger.debug(
            "[VoiceEngine] 开始匹配: query=%r, enabled_commands=%d",
            query, len(enabled_commands)
        )

        best_match: Optional[MatchResult] = None
        best_idx: int = len(query) + 1  # 不可能的高值，首次命中必胜
        best_kw_len: int = 0
        best_priority: int = 99

        for cmd, priority in enabled_commands:
            # H-2: 容忍历史坏配置（keywords 非 list），避免整条链路 TypeError
            if not isinstance(cmd.keywords, list):
                continue
            for keyword in cmd.keywords:
                if not isinstance(keyword, str) or not keyword:
                    continue
                idx = query.find(keyword)
                if idx >= 0:
                    kw_len = len(keyword)  # 字符数（Python len 返回码点计数）
                    logger.debug(
                        "[VoiceEngine] 命中: type=%s keyword=%r idx=%d kw_len=%d priority=%d",
                        cmd.type, keyword, idx, kw_len, priority
                    )
                    # 优先 idx 更小（开头匹配优先），其次关键词更长，最后优先级更高
                    if (idx < best_idx
                        or (idx == best_idx and kw_len > best_kw_len)
                        or (idx == best_idx and kw_len == best_kw_len and priority < best_priority)):
                        best_idx = idx
                        best_kw_len = kw_len
                        best_priority = priority
                        best_match = MatchResult(
                            command=cmd,
                            keyword=keyword,
                            argument=query[idx + len(keyword):].strip(),
                        )
                else:
                    logger.debug(
                        "[VoiceEngine] 未命中: type=%s keyword=%r",
                        cmd.type, keyword
                    )

        if best_match:
            logger.info(
                "[VoiceEngine] [Rule] → 命中: type=%s keyword=%r argument=%r",
                best_match.command.type,
                best_match.keyword,
                best_match.argument,
            )
            logger.debug(
                "[VoiceEngine] best_match详情: type=%s idx=%d priority=%d kw_len=%d",
                best_match.command.type, best_idx, best_priority, best_kw_len
            )
        else:
            # R4-12: 未命中时记录到环形缓冲，语音页可据此"一键加关键词"
            self.record_miss(query)

        return best_match

    def match_command(self, query: str) -> Optional[MatchResult]:
        """match_command 是 handle_message 的别名（保持与 TS 版命名一致）"""
        return self.handle_message(query)
