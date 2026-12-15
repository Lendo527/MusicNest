"""A6：对话监控（轨道1）单测——用假 client 验证去重/认领/设备增补，无需真机。"""

import asyncio
import time

import pytest

from app.engine.monitor import ConversationMonitor


class FakeMonitorClient:
    """最小假 client：只实现监控器用到的 get_latest_ask"""

    def __init__(self, messages=None):
        self.messages = list(messages or [])
        self.calls = 0

    async def get_latest_ask(self, device_id, hardware="", limit=5):
        self.calls += 1
        return list(self.messages)


def _msg(query, ts=None):
    return {"query": query, "answer": "", "timestamp_ms": ts or int(time.time() * 1000)}


def _run(coro):
    return asyncio.run(coro)


def test_first_pull_processes_recent_message():
    client = FakeMonitorClient([_msg("播放晴天")])
    monitor = ConversationMonitor(client, poll_interval=0.1)
    monitor.update_devices([{"deviceID": "dev1", "name": "客厅"}])
    _run(monitor._poll_device("dev1"))
    # 15s 窗口内的消息应入回调队列
    assert monitor._callback_queue.qsize() == 1
    assert monitor.get_last_query("dev1", within_sec=30) == "播放晴天"


def test_second_pull_does_not_duplicate():
    client = FakeMonitorClient([_msg("播放晴天")])
    monitor = ConversationMonitor(client, poll_interval=0.1)
    monitor.update_devices([{"deviceID": "dev1"}])
    _run(monitor._poll_device("dev1"))
    _run(monitor._poll_device("dev1"))
    assert monitor._callback_queue.qsize() == 1


def test_stale_message_not_dispatched():
    old_ts = int((time.time() - 120) * 1000)
    client = FakeMonitorClient([_msg("很久以前说的话", ts=old_ts)])
    monitor = ConversationMonitor(client, poll_interval=0.1)
    monitor.update_devices([{"deviceID": "dev1"}])
    _run(monitor._poll_device("dev1"))
    assert monitor._callback_queue.qsize() == 0
    # 但游标应推进，避免重复扫描
    assert monitor._last_timestamps["dev1"] == old_ts


def test_try_claim_query_atomic():
    client = FakeMonitorClient([_msg("下一首")])
    monitor = ConversationMonitor(client, poll_interval=0.1)
    monitor.update_devices([{"deviceID": "dev1"}])
    _run(monitor._poll_device("dev1"))
    assert monitor.try_claim_query("dev1", "下一首") is True
    assert monitor.try_claim_query("dev1", "下一首") is False
    monitor.unmark_query("dev1", "下一首")
    assert monitor.try_claim_query("dev1", "下一首") is True


def test_try_claim_within_sec_zero_ignores_age():
    # Q-1/R-6：within_sec=0 时不再按消息时间过滤（队列排队场景）
    old_ts = int((time.time() - 300) * 1000)
    monitor = ConversationMonitor(FakeMonitorClient(), poll_interval=0.1)
    monitor.update_devices([{"deviceID": "dev1"}])
    # 直接构造一条"很旧但仍在缓冲区"的消息（模拟回调队列排队 5 分钟后才消费）
    monitor._message_buffer.append({
        "device_id": "dev1", "device_name": "", "timestamp_ms": old_ts,
        "query": "播放周杰伦", "answer": "", "handled": False,
    })
    assert monitor.try_claim_query("dev1", "播放周杰伦", within_sec=30) is False
    assert monitor.try_claim_query("dev1", "播放周杰伦", within_sec=0) is True


def test_unhandled_query_skips_handled():
    client = FakeMonitorClient([_msg("停止播放")])
    monitor = ConversationMonitor(client, poll_interval=0.1)
    monitor.update_devices([{"deviceID": "dev1"}])
    _run(monitor._poll_device("dev1"))
    assert monitor.get_last_unhandled_query("dev1") == "停止播放"
    monitor.mark_query_handled("dev1", "停止播放")
    assert monitor.get_last_unhandled_query("dev1") is None
    assert monitor.get_last_query_any("dev1") == "停止播放"


def test_update_devices_add_and_remove():
    monitor = ConversationMonitor(FakeMonitorClient(), poll_interval=0.1)
    added = monitor.update_devices([
        {"deviceID": "dev1", "name": "客厅"},
        {"deviceID": "dev2", "name": "卧室"},
    ])
    assert set(added) == {"dev1", "dev2"}
    added2 = monitor.update_devices([{"deviceID": "dev1", "name": "客厅"}])
    assert added2 == []
    assert "dev2" not in monitor._last_timestamps
    assert monitor.get_status()["device_count"] == 1


def test_status_shape():
    monitor = ConversationMonitor(FakeMonitorClient(), poll_interval=0.1)
    monitor.update_devices([{"deviceID": "dev1", "name": "客厅"}])
    status = monitor.get_status()
    for key in ("is_running", "device_count", "message_count", "callback_queue",
                "last_error", "last_voice_ago", "devices"):
        assert key in status
    assert status["is_running"] is False


def test_get_messages_limit_and_since():
    client = FakeMonitorClient([
        _msg("第一句", ts=int(time.time() * 1000) - 5000),
        _msg("第二句", ts=int(time.time() * 1000)),
    ])
    monitor = ConversationMonitor(client, poll_interval=0.1)
    monitor.update_devices([{"deviceID": "dev1"}])
    _run(monitor._poll_device("dev1"))
    assert len(monitor.get_messages(limit=1)) == 1
    assert monitor.get_messages(limit=1)[0]["query"] == "第二句"
