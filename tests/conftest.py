"""pytest 共享配置（A6：探针入库）

R6-13: 路径只在这里定义一次（不再用 setdefault，也禁止各测试文件自行覆盖），
保证 CONFIG_PATH/DB_PATH 在任何 app 模块导入前生效，且跨文件共享同一套临时目录。
"""

import os
import tempfile

import pytest

_TMP = tempfile.mkdtemp(prefix="musicnest-pytest-")
TEST_ENV = {
    "CONFIG_PATH": os.path.join(_TMP, "config.yaml"),
    "DB_PATH": os.path.join(_TMP, "musicnest.db"),
    "SCANNER_CACHE_FILE": os.path.join(_TMP, "songs_cache.json"),
    "MUSIC_PATH": os.path.join(_TMP, "music"),
}
for _key, _value in TEST_ENV.items():
    os.environ[_key] = _value
os.makedirs(TEST_ENV["MUSIC_PATH"], exist_ok=True)


@pytest.fixture(scope="session", autouse=True)
def _isolate_test_env():
    """R6-13: 禁止其它测试文件在收集期覆盖统一路径（发现即失败）"""
    for key, value in TEST_ENV.items():
        assert os.environ.get(key) == value, (
            f"{key} 被其它测试文件覆盖为 {os.environ.get(key)!r}，"
            f"请改用 conftest 的统一临时目录"
        )
    yield
