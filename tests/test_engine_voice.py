"""A6：语音指令引擎单测（无需真机/网络）

覆盖最长关键词优先、开头优先、未命中环形缓冲、指令增删。
"""

import pytest

from app.engine.voice import VoiceCommand, VoiceEngine


@pytest.fixture()
def engine():
    return VoiceEngine()


@pytest.mark.parametrize("query,expected_type,expected_arg", [
    ("播放晴天", "play_song", "晴天"),
    ("下一首", "next", ""),
    ("随机播放", "set_play_mode", ""),
    ("音量调到30", "set_volume", "30"),
    ("快进30秒", "seek_forward", "30秒"),
    ("停止播放", "stop", ""),
])
def test_basic_match(engine, query, expected_type, expected_arg):
    result = engine.handle_message(query)
    assert result is not None, f"应命中: {query}"
    assert result.command.type == expected_type
    assert result.argument == expected_arg


def test_longest_keyword_wins(engine):
    # "播放歌单" 比 "播放" 长，且都在开头，应命中 play_playlist
    result = engine.handle_message("播放歌单 我喜欢的音乐")
    assert result is not None
    assert result.command.type == "play_playlist"
    assert "我喜欢的音乐" in result.argument


def test_leading_keyword_beats_middle(engine):
    # "我想听" 在开头，优先于中间的 "播放"
    result = engine.handle_message("我想听播放列表")
    assert result is not None
    assert result.command.type == "play_song"


def test_no_match_records_miss(engine):
    assert engine.handle_message("今天天气怎么样") is None
    misses = engine.get_recent_misses()
    assert len(misses) == 1
    assert misses[0]["query"] == "今天天气怎么样"


def test_miss_buffer_is_bounded(engine):
    for i in range(30):
        engine.handle_message(f"完全不匹配的句子{i}")
    misses = engine.get_recent_misses()
    assert len(misses) == 20
    # 最新在前
    assert misses[0]["query"] == "完全不匹配的句子29"


def test_add_and_remove_command(engine):
    before = len(engine.commands)
    engine.add_command(VoiceCommand(type="next", keywords=["测试专用关键词"], enabled=True))
    assert len(engine.commands) == before + 1
    assert engine.handle_message("测试专用关键词").command.type == "next"
    engine.remove_command(len(engine.commands) - 1)
    assert len(engine.commands) == before
    assert engine.handle_message("测试专用关键词") is None


def test_disabled_command_not_matched(engine):
    engine.add_command(VoiceCommand(type="next", keywords=["停用关键词"], enabled=False))
    assert engine.handle_message("停用关键词") is None


def test_match_command_alias(engine):
    assert engine.match_command("下一首").command.type == "next"


def test_enabled_toggle(engine):
    engine.enabled = False
    assert engine.enabled is False
    engine.enabled = True
    assert engine.enabled is True
