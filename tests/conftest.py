"""pytest 共享配置（A6：探针入库）

只做环境隔离与假 client fixture，不导入 app 模块，保证 CONFIG_PATH/DB_PATH
在任何 app 模块导入前生效（config/scanner 在导入期读取环境变量）。
"""

import os
import tempfile

_TMP = tempfile.mkdtemp(prefix="musicnest-pytest-")
os.environ.setdefault("CONFIG_PATH", os.path.join(_TMP, "config.yaml"))
os.environ.setdefault("DB_PATH", os.path.join(_TMP, "musicnest.db"))
os.environ.setdefault("SCANNER_CACHE_FILE", os.path.join(_TMP, "songs_cache.json"))
os.environ.setdefault("MUSIC_PATH", os.path.join(_TMP, "music"))
os.makedirs(os.environ["MUSIC_PATH"], exist_ok=True)
