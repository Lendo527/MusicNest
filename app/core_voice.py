"""语音指令：指令表初始化、文本解析、正则前置命中与消息分发

R6-A10：由 app/core.py 拆分而来，只做物理搬迁，逻辑未改动。
拆分模块统一通过 `_core.<name>` 晚绑定访问 core 提供的符号（函数/常量/可变全局），
使 `core.X = ...` 的 monkeypatch 与全局重绑定语义与拆分前一致。
"""

import asyncio
import logging
import re
import time
import uuid
from typing import Optional

from app.config import config

logger = logging.getLogger("musicnest")

from app import core as _core  # noqa: E402  循环导入：只做运行期属性访问

__all__ = [
    "_init_voice_engine",
    "_serialize_commands",
    "_is_voice_cmd_enabled",
    "_CN_DIGITS",
    "_parse_cn_number",
    "_MUTE_WORDS",
    "_volume_from_command",
    "_parse_volume_argument",
    "_match_playlist_by_name",
    "_playlist_songs_from_config",
    "_ARTIST_BLACKLIST",
    "_probe_sleep_timer",
    "_probe_sleep_timer_end_song",
    "_probe_sleep_timer_end_album",
    "_probe_cancel_timer",
    "_probe_create_alarm",
    "_probe_query_current_song",
    "_probe_seek_forward",
    "_probe_seek_backward",
    "_probe_seek_start",
    "_probe_play_artist",
    "_STYLE_KEYWORDS",
    "_DECADE_CN",
    "_QUERY_PREFIX_RE",
    "_album_tracks",
    "_decade_range",
    "_style_tracks",
    "_probe_play_album",
    "_probe_play_style",
    "_run_voice_regex_handlers",
    "_on_voice_message",
    "_on_native_playback_intercept",
    "_smart_resume_playback",
    "_voice_dedup",
    "_smart_resume_task",
    "_schedule_smart_resume",
    "_is_cross_device_duplicate",
    "VOICE_TYPE_META",
    "_KNOWN_VOICE_TYPES",
    "_VOICE_MODE_PARAMS",
    "_VOICE_VOLUME_PARAMS",
]


# ===== 语音指令管理 =====
def _init_voice_engine() -> None:
    """从配置恢复语音指令"""
    saved = config.get("voice_commands", [])
    if saved and isinstance(saved, list):
        commands = []
        for item in saved:
            try:
                cmd_type = item.get("type", "play_song")
                keywords = item.get("keywords", [])
                # H-2: 跳过坏配置（null/字符串 keywords 会让语音链路整体失效）
                if not isinstance(keywords, list) or not keywords \
                        or not all(isinstance(k, str) and k.strip() for k in keywords):
                    raise ValueError("keywords 非法")
                cmd = _core.VoiceCommand(
                    type=cmd_type,
                    keywords=keywords,
                    param=item.get("param"),
                    enabled=item.get("enabled", True),
                    id=item.get("id"),
                )
                # 兼容旧配置：set_play_mode/set_volume 缺 param 时补默认值
                if not cmd.param:
                    _default_params = {
                        "set_play_mode": "random",
                        "set_volume": "absolute",
                    }
                    if cmd_type in _default_params:
                        cmd.param = _default_params[cmd_type]
                commands.append(cmd)
            except Exception as e:
                logger.warning(f"[VoiceCmd] 跳过格式错误的指令配置: {item}, err={e}")
                continue
        if commands:
            # N-7: 为每条指令补稳定 id（旧配置没有 id），前端按 id 编辑/删除
            for cmd in commands:
                if not cmd.id:
                    cmd.id = uuid.uuid4().hex[:12]
            # N-8: 按 (type, param, keywords) 去重，清理历史重复项（保留第一条）
            seen: set[tuple] = set()
            deduped = []
            for cmd in commands:
                key = (cmd.type, cmd.param or "", tuple(cmd.keywords))
                if key in seen:
                    logger.info(f"[VoiceCmd] 清理重复指令: type={cmd.type} param={cmd.param} keywords={cmd.keywords}")
                    continue
                seen.add(key)
                deduped.append(cmd)
            commands = deduped
            # 确保 play_song 包含 "播放" 关键词
            for cmd in commands:
                if cmd.type == "play_song" and "播放" not in cmd.keywords:
                    cmd.keywords.append("播放")
                    logger.info("[VoiceCmd] 已补全 play_song 关键词: 添加\"播放\"")
            # 版本升级：自动补充旧配置中缺失的新增指令（按 type+param 去重，不覆盖用户同类型的变体）
            existing_keys = {(cmd.type, cmd.param or "") for cmd in commands}
            added = []
            for default_cmd in _core._default_commands():
                if (default_cmd.type, default_cmd.param or "") not in existing_keys:
                    default_cmd.id = uuid.uuid4().hex[:12]
                    commands.append(default_cmd)
                    added.append(default_cmd.type)
                    logger.info(f"[VoiceCmd] 自动补充新增指令: type={default_cmd.type} param={default_cmd.param}")
            _core.voice_engine.set_commands(commands)
            # 补充了新指令则立即持久化，避免每次启动重复补充
            if added:
                config.set("voice_commands", _core._serialize_commands())
        else:
            _core.voice_engine.set_commands(_core._default_commands())
    else:
        _core.voice_engine.set_commands(_core._default_commands())

    _core.voice_engine.enabled = config.get("voice_engine_enabled", True)
    logger.info(f"[VoiceEngine] 初始化完成: {len(_core.voice_engine.commands)} 条指令, enabled={_core.voice_engine.enabled}")


def _serialize_commands() -> list[dict]:
    """把当前指令序列化到配置（N-7：缺 id 的指令补一个稳定 id 并写回内存对象）"""
    for _cmd in _core.voice_engine.commands:
        if not getattr(_cmd, "id", None):
            _cmd.id = uuid.uuid4().hex[:12]
    return [
        {
            "type": cmd.type,
            "keywords": cmd.keywords,
            "param": cmd.param,
            "enabled": cmd.enabled,
            "id": cmd.id or "",
        }
        for cmd in _core.voice_engine.commands
    ]


def _is_voice_cmd_enabled(cmd_type: str) -> bool:
    """检查某类语音指令是否启用（正则指令的 enabled 检查）。

    正则指令（F5睡眠定时/F14 seek/歌手播放等）在 main.py 中用正则直接匹配，
    不经过 VoiceEngine 关键词匹配。用户可在前端管理界面禁用对应 type，
    此函数查询 voice_engine.commands 中该 type 的 enabled 状态。
    """
    for cmd in _core.voice_engine.commands:
        if cmd.type == cmd_type:
            return cmd.enabled
    return True  # 未找到配置，默认启用


# 中文数字映射（用于音量语音指令解析）
_CN_DIGITS = {'零': 0, '一': 1, '二': 2, '两': 2, '三': 3, '四': 4, '五': 5,
              '六': 6, '七': 7, '八': 8, '九': 9}


def _parse_cn_number(text: str) -> Optional[int]:
    """解析中文数字，支持 '三十' '二十三' '五十' '一百' '一百零五' '两百' 等"""
    text = text.strip()
    if not text:
        return None
    # 百分之前缀
    text = text.replace('百分之', '').replace('%', '').strip()
    # 先尝试阿拉伯数字
    nums = re.findall(r'\d+', text)
    if nums:
        return int(nums[0])
    if text == '半':
        return 50
    # 标准中文数字解析：数字 + 十/百单位逐段累加
    # 例：一百零五 → 1*100 + 5 = 105；两百 → 2*100 = 200；二十三 → 2*10 + 3 = 23
    result = 0      # 已累计值
    current = 0     # 当前段数字（单位前的乘数）
    has_cn = False
    for ch in text:
        if ch in _core._CN_DIGITS:
            has_cn = True
            current = _core._CN_DIGITS[ch]
        elif ch == '十':
            has_cn = True
            result += (current or 1) * 10
            current = 0
        elif ch == '百':
            has_cn = True
            result += (current or 1) * 100
            current = 0
    result += current
    return result if has_cn else None


# R5-16: 静音/关掉类说法映射到 0 音量（此前无法解析，试说显示"命中"但实际不执行）
_MUTE_WORDS = ("静音", "关掉", "关闭", "关了", "别出声", "没声音")


def _volume_from_command(arg: str, keyword: str = "") -> Optional[int]:
    """R6-10: 从指令参数/命中关键词解析目标音量

    单独说"静音"时 argument 为空，需要回退到关键词本身才能映射到 0。
    """
    return _core._parse_volume_argument(arg if (arg or "").strip() else keyword)


def _parse_volume_argument(arg: str) -> Optional[int]:
    """把音量指令参数解析成整数（可能超出 0-100，由调用方 clamp/提示）

    供语音执行链与 /api/voice/test 的"可执行性"判断共用，避免 dry-run
    说"命中"、真机却不动作。
    """
    text = (arg or "").strip()
    if not text:
        return None
    if any(w in text for w in _core._MUTE_WORDS):
        return 0
    if any(w in text for w in ("最大", "最响")):
        return 100
    val = _core._parse_cn_number(text)
    if val is None:
        nums = re.findall(r"\d+", text)
        val = int(nums[0]) if nums else None
    return val


def _match_playlist_by_name(name: str) -> Optional[dict]:
    """P0-3: 按名称匹配 Web 歌单（精确 → 包含 → difflib 近似）"""
    name = (name or "").strip()
    playlists = config.get("playlists", []) or []
    if not name or not playlists:
        return None

    def _norm(s: str) -> str:
        return re.sub(r"[\s\"'“”‘’]+", "", s or "").lower()

    target = _norm(name)
    if not target:
        return None
    for pl in playlists:
        if _norm(pl.get("name", "")) == target:
            return pl
    for pl in playlists:
        pn = _norm(pl.get("name", ""))
        if pn and (pn in target or target in pn):
            return pl
    import difflib
    by_norm = {_norm(pl.get("name", "")): pl for pl in playlists}
    close = difflib.get_close_matches(target, list(by_norm.keys()), n=1, cutoff=0.5)
    if close:
        return by_norm[close[0]]
    return None


def _playlist_songs_from_config(pl: dict) -> list[dict]:
    """把歌单里的 filepath 列表还原为歌曲字典（丢弃已不存在的文件）"""
    songs = []
    for fp in (pl.get("songs") or []):
        song = _core.scanner.get_song_by_filepath(fp)
        if song:
            songs.append(song)
    return songs


# 按歌手播放时排除代词/形容词，避免"播放我的歌"等误匹配
_ARTIST_BLACKLIST = frozenset({
    "我", "你", "他", "她", "它", "这", "那", "一些", "点", "首", "首儿",
    "这首", "那首", "这些", "那些", "哪些", "大家", "全部", "所有", "各种",
})


# ── 正则前置指令：probe 返回 None 表示未命中/已停用，非 None 时交给 handler ──
def _probe_sleep_timer(query: str):
    if not _core._is_voice_cmd_enabled("sleep_timer"):
        return None
    return _core._parse_timer_minutes(query)


def _probe_sleep_timer_end_song(query: str):
    if not _core._is_voice_cmd_enabled("sleep_timer_end_song"):
        return None
    if re.search(r'播完.{0,4}(这首|这首歌|当前.{0,2}歌).{0,4}(停|停止|关闭|结束)', query):
        return "end_of_song"
    return None


def _probe_sleep_timer_end_album(query: str):
    if not _core._is_voice_cmd_enabled("sleep_timer_end_album"):
        return None
    if re.search(r'播完.{0,4}(这张专辑|这个专辑|当前.{0,2}专辑|整张专辑).{0,4}(停|停止|关闭|结束)', query):
        return "end_of_album"
    return None


def _probe_cancel_timer(query: str):
    if not _core._is_voice_cmd_enabled("cancel_timer"):
        return None
    return True if re.search(r'取消(?:睡眠)?定时|关掉定时|停掉定时', query) else None


def _probe_create_alarm(query: str):
    if not _core._is_voice_cmd_enabled("create_alarm"):
        return None
    return _core._parse_alarm_from_query(query)


def _probe_query_current_song(query: str):
    if not _core._is_voice_cmd_enabled("query_current_song"):
        return None
    matched = re.search(
        r'(什么|啥|哪).{0,4}(歌|曲子|音乐)|现在.{0,4}放.{0,4}啥|当前.{0,4}歌曲', query
    )
    return True if matched else None


def _probe_seek_forward(query: str):
    if not _core._is_voice_cmd_enabled("seek_forward"):
        return None
    matched = re.search(r'(快进|前进|向前)(\d+)(秒|s)', query)
    if not matched:
        return None
    return ("forward", int(matched.group(2)))


def _probe_seek_backward(query: str):
    if not _core._is_voice_cmd_enabled("seek_backward"):
        return None
    matched = re.search(r'(后退|倒退|回退|向后)(\d+)(秒|s)', query)
    if not matched:
        return None
    return ("backward", int(matched.group(2)))


def _probe_seek_start(query: str):
    if not _core._is_voice_cmd_enabled("seek_start"):
        return None
    return ("start", 0) if re.search(r'回到开头|从头.{0,2}(开始|播放)|重新开始', query) else None


def _probe_play_artist(query: str):
    if not _core._is_voice_cmd_enabled("play_artist"):
        return None
    matched = re.search(r'播放(.+?)的(?:歌|歌曲|音乐|曲子)', query)
    if not matched:
        return None
    artist_name = matched.group(1).strip()
    if len(artist_name) >= 2 and artist_name not in _core._ARTIST_BLACKLIST:
        return artist_name
    return None


# 年代/风格关键词（命中后按 title/album/artist 文本匹配；曲库无 genre/year tag 时只能文本推断）
# ===== R6-B7: 按专辑 / 按年代风格播放（走 A6 注册表，不再复制 if/elif） =====
_STYLE_KEYWORDS = (
    "摇滚", "民谣", "流行", "爵士", "古典", "电子", "说唱", "嘻哈", "轻音乐", "纯音乐",
    "儿歌", "钢琴曲", "钢琴", "粤语", "国语", "英文", "日语", "韩语", "古风", "金属",
    "朋克", "乡村", "蓝调", "R&B", "DJ", "舞曲", "怀旧", "经典老歌",
)


_DECADE_CN = {
    "五十": 1950, "六十": 1960, "七十": 1970, "八十": 1980,
    "九十": 1990, "零零": 2000, "一零": 2010, "二零": 2020,
}


_QUERY_PREFIX_RE = re.compile(
    r'^(?:请|帮我|麻烦)?\s*(?:播放|放一首|放首|来一首|来首|来点|听点|放点|整点|放)\s*'
)


def _album_tracks(album_name: str, artist_name: str = "") -> list[dict]:
    """按专辑名（可选歌手）在本地曲库取曲目；专辑名支持包含匹配"""
    album_kw = (album_name or "").strip().lower()
    artist_kw = (artist_name or "").strip().lower()
    if not album_kw:
        return []
    songs = _core.scanner.get_songs(limit=20000)
    out = []
    for s in songs:
        album = (s.get("album") or "").lower()
        if album_kw not in album:
            continue
        if artist_kw and artist_kw not in (s.get("artist") or "").lower():
            continue
        out.append(s)
    return out


def _decade_range(word: str) -> Optional[tuple[int, int]]:
    """把 "80年代"/"1980年代"/"八十年代" 解析成 (start_year, end_year)"""
    word = word.strip()
    m = re.search(r'(\d{4})\s*年代', word)
    if m:
        start = int(m.group(1))
        return start, start + 9
    m = re.search(r'(\d{2})\s*年代', word)
    if m:
        two = int(m.group(1))
        start = 1900 + two if two >= 30 else 2000 + two
        return start, start + 9
    for cn, start in _core._DECADE_CN.items():
        if f"{cn}年代" in word:
            return start, start + 9
    return None


def _style_tracks(keyword: str) -> list[dict]:
    """按年代/风格取本地曲目（文本推断：专辑/标题/歌手包含关键词或年份）"""
    songs = _core.scanner.get_songs(limit=20000)
    decade = _core._decade_range(keyword)
    if decade:
        start, end = decade
        out = []
        for s in songs:
            text = f"{s.get('album') or ''} {s.get('title') or ''}"
            years = [int(y) for y in re.findall(r'(19\d{2}|20\d{2})', text)]
            if any(start <= y <= end for y in years):
                out.append(s)
        return out
    kw = (keyword or "").strip().lower()
    if not kw:
        return []
    return [
        s for s in songs
        if kw in (s.get("album") or "").lower()
        or kw in (s.get("title") or "").lower()
        or kw in (s.get("artist") or "").lower()
    ]


def _probe_play_album(query: str):
    """识别"播放专辑 X" / "播放周杰伦的范特西"（后者要求专辑名在曲库真实存在）"""
    if not _core._is_voice_cmd_enabled("play_album"):
        return None
    # 1) 显式带"专辑/唱片"：播放专辑 范特西 / 播放周杰伦的专辑 范特西
    m = re.search(r'(?:播放|放)(?:一下|一张|整张)?\s*(?:专辑|唱片)\s*(.+)$', query)
    if m:
        name = m.group(1).strip()
        if name and _core._album_tracks(name):
            return {"album": name, "artist": ""}
        return None
    m = re.search(r'(?:播放|放)(.+?)的(?:专辑|唱片)\s*(.*)$', query)
    if m:
        artist = m.group(1).strip()
        name = m.group(2).strip()
        if name and _core._album_tracks(name, artist):
            return {"album": name, "artist": artist}
        return None
    # 2) "播放A的B"：仅当 B 命中曲库专辑名时才认为是专辑，否则交给 play_song
    m = re.search(r'^(?:请|帮我|麻烦)?\s*(?:播放|放)\s*(.+?)的(.+)$', query)
    if m:
        artist = m.group(1).strip()
        name = m.group(2).strip()
        if name and artist and _core._album_tracks(name, artist):
            return {"album": name, "artist": artist}
    return None


def _probe_play_style(query: str):
    """识别"播放80年代的歌" / "来点摇滚"（命中不到曲目时返回 None 继续走后续指令）"""
    if not _core._is_voice_cmd_enabled("play_style"):
        return None
    tail = _core._QUERY_PREFIX_RE.sub("", query).strip()
    if not tail:
        return None
    # 去掉尾部的"的歌/歌曲/的音乐/的"
    core_tail = re.sub(r'的?(?:歌曲|歌|音乐|曲子)$', '', tail).strip()
    if not core_tail:
        return None
    if re.search(r'\d{2,4}\s*年代', core_tail) or any(
        f"{cn}年代" in core_tail for cn in _core._DECADE_CN
    ):
        if _core._style_tracks(core_tail):
            return {"keyword": core_tail, "kind": "decade"}
        return None
    for kw in _core._STYLE_KEYWORDS:
        if kw.lower() in core_tail.lower():
            if _core._style_tracks(kw):
                return {"keyword": kw, "kind": "style"}
            return None
    return None


async def _run_voice_regex_handlers(device_id: str, query: str) -> bool:
    """按注册顺序跑正则前置指令；命中一条即返回 True（与旧 if/elif 的 return 语义一致）"""
    for cmd_type, probe, handler in _core._VOICE_REGEX_HANDLERS:
        payload = probe(query)
        if payload is None:
            continue
        await handler(device_id, query, payload)
        return True
    return False


async def _on_voice_message(device_id: str, msg: dict, _claimed: bool = False) -> None:
    """语音消息回调：VoiceEngine 匹配 → 执行播放控制 + 睡眠定时/闹钟

    R6-A6: 执行链不再是 785 行 if/elif，改为"正则前置注册表 + 引擎指令注册表"分发；
    本函数只保留去重/认领、统一异常处理与结果收尾。

    _claimed=True 表示调用方（轨道2拦截路径）已通过 try_claim_query 原子认领，
    此处不再重复认领。
    """
    # 检查设备是否已勾选
    selections: dict = config.get("device_selections", {})
    if not selections.get(device_id, False):
        logger.info(f"[VoiceCmd] 设备未勾选，跳过: device={device_id[:12]}...")
        return
    query = msg.get("query", "")
    if not query:
        return

    # C1: 每次执行前清空上一次结果，避免 /api/voice/intent 返回陈旧文案
    _core._last_voice_result = ""

    # V-9: 多设备回声去重——同一句话 3 秒内已在其它设备处理过则跳过
    # R-7: 用消息自身 timestamp（说话时刻）而非处理时刻计时
    _msg_ts = msg.get("timestamp_ms")
    if _core._is_cross_device_duplicate(
        device_id, query, (_msg_ts / 1000.0) if isinstance(_msg_ts, (int, float)) else None
    ):
        logger.info(
            "[VoiceCmd] 多设备重复指令，跳过: device=%s query=%r",
            device_id[:12], query[:40]
        )
        return

    # 去重：原子认领。双轨道（对话监控/媒体拦截）并发到达同一 query 时
    # 只有先到者认领成功，消除"检查→数秒处理→标记"窗口内另一轨道重复执行
    # （重复执行曾导致重复创建闹钟/孤儿睡眠定时器/播放互相打断）
    # Q-1/R-6: 认领窗口不再按"消息时间戳"过滤（within_sec=0）。
    # 回调队列串行消费，前几条在线点播各耗时 5~10s 时，第 4 条出队时距其
    # timestamp 已超过 30s，按消息时间过滤会静默丢弃指令。
    # 入队处（monitor._poll_device）已按 MESSAGE_TTL_SEC 做过 age 过滤，足够防止重放。
    if not _claimed and _core.monitor and not _core.monitor.try_claim_query(
        device_id, query, within_sec=0, message_ts=_msg_ts if isinstance(_msg_ts, int) else None
    ):
        logger.debug(f"[VoiceCmd] query 已被处理，跳过: device={device_id[:12]}... query={query[:40]!r}")
        return

    # === 正则前置指令（睡眠定时 / 闹钟 / 查询 / seek / 按歌手）===
    # 各指令可通过前端管理界面禁用（probe 内检查 _is_voice_cmd_enabled）
    if await _core._run_voice_regex_handlers(device_id, query):
        return

    # === 通用语音引擎 ===
    result = _core.voice_engine.handle_message(query)
    if not result:
        # P2-1: 未命中任何指令，但含明确播放意图时，把整句当搜索词兜底一次
        if _core.miot_client and device_id and re.search(r'播放|放一首|放首|来一首|来首|想听|放点|放个', query):
            fuzzy_kw = re.sub(
                r'^(请|帮我|麻烦)?\s*(播放|放一首|放首|来一首|来首|想听|放点|放个)\s*', '', query
            ).strip() or query
            logger.info(f"[VoiceCmd] 未命中指令，按播放意图兜底搜索: {fuzzy_kw!r}")
            stop_task = _core._create_background_task(_core.miot_client.stop_all_media(device_id), "stop_all_media")
            async with _core._suppress_native(device_id) as suppressor:
                local_results = []
                if not config.get("online_only_voice", False):
                    local_results = await asyncio.to_thread(_core.scanner.fuzzy_search, fuzzy_kw)
                if local_results:
                    try:
                        await asyncio.wait_for(stop_task, timeout=3.5)
                    except Exception:
                        pass
                    if _core.monitor:
                        _core.monitor.mark_query_handled(device_id, query)
                    # R5-02: 下发 play 前先结束压制，避免 stop 晚到把自己停掉
                    await suppressor.stop()
                    ok = await _core._play_song_list_on_device(device_id, local_results, 0)
                    logger.info(f"[VoiceCmd] 兜底本地播放: {fuzzy_kw} ok={ok}")
                    return
                ok, song, song_data = await _core._play_online_song(
                    device_id, fuzzy_kw, stop_task=stop_task,
                    mark_query_handled=True, original_query=query,
                    suppress=suppressor,
                )
                if song and ok:
                    async with _core._play_lock:
                        _core.play_state.playlist = [song]
                        _core.play_state.current_index = 0
                        _core.play_state.device_id = device_id
                        _core.play_state.duration = int(song_data.get("duration", 0) or 0)
                        _core.play_state.is_playing = True
                        _core.play_state._play_start_time = time.monotonic()
                    logger.info(f"[VoiceCmd] 兜底在线播放: {song.get('artist')} - {song.get('title')}")
                    return

        # 未匹配任何指令：用户与小爱聊天（如问天气）打断了音乐
        # 触发 smart_resume：等待 TTS 结束后自动恢复播放
        if _core.play_state.is_playing and _core.play_state.current_song() and _core.miot_client:
            _core._schedule_smart_resume(device_id)
            logger.info(f"[SmartResume] 检测到播放被打断，启动智能恢复任务: query={query[:40]!r}")
        return
    logger.info(f"[VoiceCmd] 命中: type={result.command.type} keyword={result.keyword} arg={result.argument}")

    result_text = ""

    try:
        handler = _core._VOICE_EXEC_HANDLERS.get(result.command.type)
        if handler is None:
            # N-2: 命中关键词但该 type 没有执行分支（内置指令未实现/配置里手工新增了未知 type），
            # 以前会静默什么都不做（用户以为"小爱没反应"），这里显式告警并回一句提示。
            logger.warning(
                "[VoiceCmd] 未实现的指令类型: type=%r keyword=%r query=%r",
                result.command.type, result.keyword, query[:60],
            )
            result_text = f"指令 {result.command.type} 暂未实现"
        else:
            result_text = await handler(device_id, query, result)
            if result_text is None:
                # play_song 分支自行 mark_query_handled 并收尾（与拆分前 return 语义一致）
                return

    except Exception as e:
        logger.error(f"[VoiceCmd] 指令执行异常: {e}", exc_info=True)
        if not result_text:
            result_text = "指令执行失败"

    # 全局标记 query 为已处理
    # 防止 MediaWatcher 检测到播放状态变化后反查到未处理的 query 并重复触发拦截
    if _core.monitor and query:
        _core.monitor.mark_query_handled(device_id, query)

    # 仅记录日志，不再 TTS 播报（TTS 已移除）
    # C1: 记录最近一次执行结果，供通用文本意图 API 返回
    _core._last_voice_result = result_text or ""

    # O6: 搜索无结果/URL 无效时记录明确提示，便于用户在 Web UI 日志中定位问题
    if result_text:
        logger.info(f"[VoiceCmd] 结果: {result_text}")
        # P0-4: 失败/无结果类提示开启语音反馈时播报一句，避免"小爱没反应"的误解
        if any(k in result_text for k in ("失败", "没有", "未找到", "无法", "不存在", "为空")):
            await _core._voice_speak(device_id, result_text)
    elif not _core.play_state.is_playing:
        # 搜索无结果且未播放时，记录提示
        logger.warning(f"[VoiceCmd] 语音指令 '{query}' 未能触发播放（可能搜索无结果或 URL 无效）")


async def _on_native_playback_intercept(device_id: str, query: Optional[str]) -> None:
    """轨道2（media_watcher）检测到原生播放时的拦截回调

    Args:
        device_id: 设备 ID
        query: 反查到的最近对话 query（可能为 None）
    """
    if not query:
        return

    # A9: 拦截事件（Webhook 可订阅；默认关闭时只进内存事件表）
    try:
        from app.events import emit
        emit("intercept", device_id=device_id, query=query)
    except Exception:
        pass

    # 复用 _on_voice_message 的逻辑（_claimed=True：media_watcher 已原子认领该 query）
    logger.info(f"[MediaWatcher] 触发拦截: device={device_id[:12]}... query={query!r}")
    await _core._on_voice_message(device_id, {"query": query, "answer": ""}, _claimed=True)


async def _smart_resume_playback(device_id: str, timeout: int = 30) -> None:
    """语音打断后智能恢复播放

    场景：用户问"今天天气"等非音乐问题，小爱 TTS 回答打断了音乐。
    逻辑（参考 songloft-plugin-miot 的 smart_resume）:
    1. 等待 3 秒让 TTS 开始
    2. 轮询设备状态每 2 秒
    3. 检测 status != 1（设备空闲）→ 重新推送当前歌曲 URL
    4. 超时但设备仍在播放 → 说明已自动恢复，不重发 URL
    """
    if not _core.play_state.is_playing or not _core.play_state.current_song():
        return
    # N-6: 记录发起时的曲目，恢复前若已被切歌则放弃本次恢复
    scheduled_index = _core.play_state.current_index
    client = await _core._check_miot()
    if not client:
        return

    # 等待 3 秒让 TTS 开始播报
    await asyncio.sleep(3)
    if not _core.play_state.is_playing:
        return

    poll_interval = 2.0
    start_time = time.monotonic()
    device_became_idle = False

    while time.monotonic() - start_time < timeout:
        if not _core.play_state.is_playing:
            return
        try:
            # R-12: 状态查询加 3s 超时，避免接口抖动把恢复任务卡在单次请求上
            raw = await asyncio.wait_for(client.get_player_status(device_id), timeout=3.0)
            info = _core._parse_player_info(raw)
        except Exception as e:
            logger.debug(f"[SmartResume] 状态轮询失败: {e}")
            await asyncio.sleep(poll_interval)
            continue
        # status != 1 表示设备空闲（TTS 结束）
        if info["status"] != 1:
            device_became_idle = True
            break
        await asyncio.sleep(poll_interval)

    if not _core.play_state.is_playing:
        return

    if not device_became_idle:
        # 超时：设备一直在播放，说明已自动恢复，无需重发
        logger.info("[SmartResume] 设备仍在播放，跳过恢复")
        return

    # 设备空闲（TTS 结束），重新推送当前歌曲 URL
    if _core.play_state.current_index is None:
        return
    song = _core.play_state.current_song()
    if not song:
        return
    logger.info(f"[SmartResume] 检测到设备空闲，恢复播放: {song.get('title', '')}")
    # V-12: 设备 IO 放到锁外；N-6: 期间已被切歌则放弃恢复
    async with _core._play_lock:
        resume_index = _core.play_state.current_index
        if resume_index != scheduled_index:
            logger.info("[SmartResume] 期间已切歌，放弃本次恢复")
            return
    ok = await _core._play_on_device(device_id, resume_index)
    async with _core._play_lock:
        if ok:
            _core.play_state._play_start_time = time.monotonic()
            _core.play_state.is_playing = True
            logger.info("[SmartResume] 播放已恢复")


# V-9: 同一句话可能在多台设备上同时被识别（回声/AI 服务多设备同步）
_voice_dedup: dict[str, tuple[float, str]] = {}


# N-6: smart_resume 单例（多次打断只保留一个恢复任务，避免并发重播互相打断）
_smart_resume_task: Optional[asyncio.Task] = None


def _schedule_smart_resume(device_id: str) -> None:
    """N-6: 智能恢复任务单例化"""
    if _core._smart_resume_task is not None and not _core._smart_resume_task.done():
        logger.info("[SmartResume] 已有恢复任务在运行，跳过重复创建")
        return
    try:
        _core._smart_resume_task = asyncio.create_task(_core._smart_resume_playback(device_id))
    except RuntimeError:
        pass


def _is_cross_device_duplicate(device_id: str, query: str, msg_ts: Optional[float] = None) -> bool:
    """V-9: 同一句语音在 3 秒内已在其它设备处理过则视为重复

    R-7: 去重时间取消息自身的 timestamp（说话时刻），而不是"处理时刻"。
    回调队列化后一条指令可能排队数秒，按处理时刻计时会让双设备都执行。
    """
    q = (query or "").strip()
    if not q:
        return False
    now = time.time()
    stamp = msg_ts if (isinstance(msg_ts, (int, float)) and msg_ts > 0) else now
    for k, (ts, _dev) in list(_core._voice_dedup.items()):
        if now - ts > 60:
            _core._voice_dedup.pop(k, None)
    prev = _core._voice_dedup.get(q)
    if prev and abs(stamp - prev[0]) <= 3.0 and prev[1] != device_id:
        return True
    # 保留更早（说话时刻）的时间戳，避免后处理的设备覆盖前一条
    if not prev or stamp <= prev[0] or prev[1] == device_id:
        _core._voice_dedup[q] = (stamp, device_id)
    return False


# H-2: 允许的指令类型（来自 VoiceEngine 优先级表）与参数取值
# A4: 语音指令类型注册表（label/param 元数据）——校验白名单、/api/voice/types、
# 前端下拉都从这里派生，新增类型只改这一处 + 执行链一个分支
VOICE_TYPE_META: dict[str, dict] = {
    "play_song": {"label": "播放歌曲", "params": []},
    "play_playlist": {"label": "播放歌单", "params": []},
    "set_play_mode": {"label": "设置播放模式", "params": ["random", "single", "loop", "order"]},
    "set_volume": {"label": "设置音量", "params": ["absolute", "up", "down"]},
    "next": {"label": "下一首", "params": []},
    "previous": {"label": "上一首", "params": []},
    "stop": {"label": "停止播放", "params": []},
    "download_current": {"label": "下载当前歌曲", "params": []},
    "download": {"label": "下载指定歌曲", "params": []},
    "create_alarm": {"label": "设置闹钟", "params": []},
    "sleep_timer": {"label": "睡眠定时(正则)", "params": []},
    "sleep_timer_end_song": {"label": "播完这首歌停(正则)", "params": ["end_of_song"]},
    "sleep_timer_end_album": {"label": "播完专辑停(正则)", "params": ["end_of_album"]},
    "cancel_timer": {"label": "取消定时(正则)", "params": []},
    "query_current_song": {"label": "查询当前歌曲(正则)", "params": []},
    "seek_forward": {"label": "快进(正则)", "params": []},
    "seek_backward": {"label": "后退(正则)", "params": []},
    "seek_start": {"label": "回到开头(正则)", "params": []},
    "play_artist": {"label": "按歌手播放(正则)", "params": []},
    "play_album": {"label": "按专辑播放(正则)", "params": []},
    "play_style": {"label": "按年代/风格播放(正则)", "params": []},
    "play_favorite": {"label": "播放我喜欢的", "params": []},
    "play_recent": {"label": "播放最近播放", "params": []},
    # R6-B9: 全屋语音（默认无关键词，需在语音指令页自行添加；多房间未开启时只提示）
    "multiroom_play": {"label": "全屋播放(多房间)", "params": []},
    "multiroom_stop": {"label": "全屋停止(多房间)", "params": []},
}


_KNOWN_VOICE_TYPES = set(VOICE_TYPE_META)


_VOICE_MODE_PARAMS = {"random", "single", "loop", "order"}


_VOICE_VOLUME_PARAMS = {"absolute", "up", "down"}
