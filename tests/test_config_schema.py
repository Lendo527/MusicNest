"""R6-A7: 配置 CONFIG_SCHEMA 派生与校验用例（v0.0.97）

覆盖：
  * DEFAULT_CONFIG / 脱敏 / 禁写 / 忽略 / 范围 / 枚举全部由 CONFIG_SCHEMA 派生；
  * 未知键（顶层与嵌套）拒绝、bool/int 严格区分、范围与枚举校验；
  * webhook_url 特殊校验、脱敏派生字段、嵌套合并与热更新入口。

全部为进程内用例，不访问网络、不写真实 /data/config.yaml。
"""

import asyncio

import pytest
from fastapi import HTTPException

import app.config as config_mod
import app.core as core
from app.routers import config as config_router


def run(coro):
    return asyncio.run(coro)


def _expect_400(fn, *args, **kwargs) -> str:
    with pytest.raises(HTTPException) as exc:
        fn(*args, **kwargs)
    assert exc.value.status_code == 400
    return str(exc.value.detail)


# ===== schema 派生一致性 =====

def test_default_config_is_derived_from_schema():
    expected = {}
    for key, spec in config_mod.CONFIG_SCHEMA.items():
        if "fields" in spec:
            expected[key] = {sub: sub_spec["default"] for sub, sub_spec in spec["fields"].items()}
        elif "default" in spec:
            expected[key] = spec["default"]
    assert core.DEFAULT_CONFIG == expected


def test_schema_metadata_points_to_existing_keys():
    for name in list(config_mod.CONFIG_NUM_RANGES) + list(config_mod.CONFIG_ENUM_VALUES) + list(config_mod.CONFIG_VALIDATORS):
        parent, _, child = name.partition(".")
        assert parent in config_mod.CONFIG_SCHEMA, f"元数据键 {name} 的父键不存在"
        if child:
            assert child in config_mod.CONFIG_SCHEMA[parent].get("fields", {}), f"元数据键 {name} 不存在"
        else:
            assert "default" in config_mod.CONFIG_SCHEMA[parent], f"元数据键 {name} 无默认值"


def test_redact_write_blocked_ignored_are_derived():
    schema = config_mod.CONFIG_SCHEMA
    assert core._REDACTED_CONFIG_KEYS == tuple(k for k, s in schema.items() if s.get("redact"))
    assert config_mod.CONFIG_WRITE_BLOCKED_KEYS == tuple(k for k, s in schema.items() if s.get("write_blocked"))
    assert config_mod.CONFIG_IGNORED_KEYS == tuple(k for k, s in schema.items() if s.get("ignore"))
    # 关键凭据必须脱敏；结构化业务数据必须禁写
    assert {"miot_token", "miot_ssecurity", "webhook_secret"} <= set(core._REDACTED_CONFIG_KEYS)
    assert {"voice_commands", "playlists", "alarms"} <= set(config_mod.CONFIG_WRITE_BLOCKED_KEYS)


# ===== 未知键 / 类型 =====

def test_unknown_top_level_key_rejected():
    detail = _expect_400(core._validate_config_updates, {"no_such_key": 1})
    assert "未知配置键" in detail


def test_unknown_nested_key_rejected():
    detail = _expect_400(core._validate_config_updates, {"download": {"ghost": 1}})
    assert "download.ghost" in detail


def test_bool_and_int_are_strictly_distinguished():
    assert _expect_400(core._validate_config_updates, {"debug_logging": 1})
    assert _expect_400(core._validate_config_updates, {"log_lines": True})
    core._validate_config_updates({"debug_logging": False, "log_lines": 300})


# ===== 范围 / 枚举 / 特殊校验 =====

def test_top_level_number_range_enforced():
    detail = _expect_400(core._validate_config_updates, {"sleep_fade_seconds": 61})
    assert "0-60" in detail
    core._validate_config_updates({"sleep_fade_seconds": 0})


def test_nested_number_range_enforced():
    detail = _expect_400(core._validate_config_updates, {"download": {"max_concurrent": 7}})
    assert "1-6" in detail


def test_top_level_enum_enforced():
    detail = _expect_400(core._validate_config_updates, {"native_guard_mode": "bogus"})
    assert "off/shadow/enforce" in detail


def test_nested_enum_enforced_from_schema():
    detail = _expect_400(
        core._validate_config_updates,
        {"download": {"naming_preset": "custom_template"}},
    )
    assert "download.naming_preset" in detail


def test_webhook_url_validator_moved_into_schema(monkeypatch):
    detail = _expect_400(core._validate_config_updates, {"webhook_url": "ftp://example.com/hook"})
    assert "webhook_url" in detail
    detail = _expect_400(
        core._validate_config_updates, {"webhook_url": "http://169.254.169.254/latest/meta-data"}
    )
    assert "link-local" in detail
    core._validate_config_updates({"webhook_url": "http://192.168.1.10:8123/hook"})


def test_ignored_keys_skip_validation():
    # GET 派生字段/历史键回传不应触发"未知配置键"
    core._validate_config_updates({
        "version": "0.0.97",
        "netease_cookie_set": True,
        "webhook_secret_set": True,
        "netease_cookie": "",
        "_device_autoselect_done": True,
    })


# ===== 脱敏 / 合并 / 热更新 =====

def test_redaction_hides_secret_and_exposes_flags():
    data = {
        "miot_token": "t", "miot_ssecurity": "s", "webhook_secret": "w",
        "netease": {"cookie": "MUSIC_U=x", "enabled": True},
    }
    out = core._redact_config(data)
    assert out["miot_token"] == "" and out["miot_ssecurity"] == "" and out["webhook_secret"] == ""
    assert out["netease"]["cookie"] == ""
    assert out["netease"]["enabled"] is True
    assert out["netease_cookie_set"] is True and out["webhook_secret_set"] is True


def test_merge_keeps_unmentioned_nested_fields():
    merged = core._merge_config_updates(
        {"download": {"flac_priority": True, "max_concurrent": 2}}, {"download": {"max_concurrent": 4}}
    )
    assert merged["download"] == {"flac_priority": True, "max_concurrent": 4}


def test_config_save_triggers_hot_reload(monkeypatch):
    calls = []

    async def _fake_side_effects(updates, old_music_path):
        calls.append((dict(updates), old_music_path))

    monkeypatch.setattr(config_router, "_apply_config_side_effects", _fake_side_effects)
    backup = core.config.get("log_lines", 200)
    try:
        res = run(config_router.api_config({"log_lines": 321}))
        assert res["code"] == 0
        assert core.config.get("log_lines") == 321
        assert calls and calls[0][0]["log_lines"] == 321
    finally:
        core.config.set("log_lines", backup)
