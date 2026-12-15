"""MusicNest 冒烟测试（P2-10）

目标：为「无自动化测试」补上最小的接口级回归保护，覆盖本次修复中
最容易回归的契约（配置脱敏/校验、曲库分页、语音指令校验、路径边界）。

运行：
    pip install pytest
    pytest -q tests/test_smoke.py

说明：测试使用临时目录作为 /data 与音乐库，不会触碰真实配置。
"""

import os
import tempfile

import pytest
from fastapi.testclient import TestClient

# 必须在导入 app.main 之前设置环境变量（config/scanner 在导入期读取）
_TMP = tempfile.mkdtemp(prefix="musicnest-test-")
os.environ["CONFIG_PATH"] = os.path.join(_TMP, "config.yaml")
os.environ["DB_PATH"] = os.path.join(_TMP, "test.db")
os.environ["SCANNER_CACHE_FILE"] = os.path.join(_TMP, "songs_cache.json")
os.environ["MUSIC_PATH"] = os.path.join(_TMP, "music")
os.makedirs(os.environ["MUSIC_PATH"], exist_ok=True)

from app.main import app  # noqa: E402


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def test_status(client):
    r = client.get("/api/status")
    assert r.status_code == 200
    assert r.json()["status"] == "running"


def test_config_redacts_credentials(client):
    client.post("/api/config", json={"netease": {"cookie": "MUSIC_U=SECRET"}})
    data = client.get("/api/config").json()["data"]
    assert data["netease"]["cookie"] == ""
    assert data["netease_cookie_set"] is True


def test_config_rejects_bad_types(client):
    assert client.post("/api/config", json={"netease": "oops"}).status_code == 400
    assert client.post("/api/config", json={"alarms": "oops"}).status_code == 400
    assert client.post("/api/config", json={"poll_interval": 999}).status_code == 400


def test_config_preserves_cookie_on_empty_save(client):
    client.post("/api/config", json={"netease": {"cookie": "MUSIC_U=KEEP"}})
    client.post("/api/config", json={"debug_logging": True, "netease": {"cookie": ""}})
    # 空 Cookie 不应覆盖已保存值：再次 GET 仍标记为已配置
    assert client.get("/api/config").json()["data"]["netease_cookie_set"] is True


def test_music_path_boundary(client):
    assert client.post("/api/config", json={"music_path": "/etc"}).status_code == 400


def test_songs_pagination_contract(client):
    data = client.get("/api/music/songs?limit=10&offset=-5").json()["data"]
    for key in ("songs", "total", "limit", "offset", "returned", "truncated"):
        assert key in data
    assert data["offset"] == 0


def test_voice_command_validation(client):
    assert client.post(
        "/api/voice/commands", json={"type": "play_song", "keywords": "x"}
    ).status_code == 400
    assert client.post(
        "/api/voice/commands", json={"type": "unknown", "keywords": ["x"]}
    ).status_code == 400
    assert client.post(
        "/api/voice/commands", json={"type": "play_song", "keywords": ["测试关键词"]}
    ).status_code == 200


def test_manifest_and_sources_health(client):
    assert client.get("/manifest.webmanifest").status_code == 200
    health = client.get("/api/sources/health").json()["data"]
    assert "netease" in health and "miot" in health
