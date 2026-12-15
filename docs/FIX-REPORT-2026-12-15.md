# MusicNest 修复与优化说明（2026-12-15）

基线：`main` @ `40715ee`（v0.0.92）
分支：`fix/buglist-optimization-2026-12-15`
提交：`7bc8077`（34 条缺陷 + 26 项优化）、`e0c1e74`（P2-10 后端按域拆 router）、`6f0e8ce`（P2-9 窄屏卡片化 + P2-10 前端 ESM）
范围：严格按共享目录两份清单执行
- `BUG-REPORT-2026-12-15.md`：34 条（严重 4 / 高 6 / 中 11 / 低 13）
- `optimization-list.html`：26 条（P0 6 / P1 10 / P2 10）

两份清单的重叠项合并处理：曲库 1000 首截断（H-5=P0-1）、歌单播放（P0-3）、歌手页报错（M-7=P0-5）、Cookie 清空（S-2=P0-6）、下载进度/清空（P1-6 含 L-6）。

---

## 一、验证环境与方法

- 独立虚拟环境 Python 3.13 + FastAPI/uvicorn（`pip install fastapi uvicorn[standard] httpx aiofiles pyyaml jinja2`）。
- 临时数据目录启动：`MUSIC_PATH=/tmp/mn/music CONFIG_PATH=/tmp/mn/data/config.yaml DB_PATH=/tmp/mn/data/musicnest.db SCANNER_CACHE_FILE=/tmp/mn/data/songs_cache.json`，监听 `127.0.0.1:18092`。
- 测试曲库：3 首真实 mp3（其中 1 首专辑名写入 XSS payload `x');document.title='XSSED';//`）+ 1001 个空文件（验证 1000 首截断）+ 同名 `.lrc`。
- 接口验证：curl / Python 脚本；前端验证：浏览器实测（音乐库、设置页、仪表盘）。
- 逻辑级验证（无真机/无外网）：MiOT 设备播放/暂停、小米登录、酷我/网易云在线搜索与下载。这些路径只做代码走查 + 单元级调用，已在对应条目注明。
- 冒烟测试：`pytest -q tests/test_smoke.py` → **8 passed**。
- P2-10 结构拆分回归：拆分前先导出路由基线（99 条 `path + methods + name`），拆分后逐条 diff 必须完全一致；`pyflakes` 检查 `app/core.py`、`app/routers/*.py`、`app/main.py` 无未定义名（仅保留搬迁前就存在的未使用变量提示）。
- 前端 ESM 回归：`node --check`（以 `.mjs` 解析，等价 ESM）通过；浏览器（Chrome headless + CDP）实测控制台 0 报错，并覆盖仪表盘、音乐库（歌曲/歌手/专辑视图、专辑弹窗、搜索过滤）、语音指令、下载管理、歌单监听、设置页。
- 窄屏卡片回归：CDP `Emulation.setDeviceMetricsOverride(390x844)` 读取计算样式——`tr=block / td=flex / thead=none / ::before=表头标签`，恢复 1280x900 后回到 `table-row / table-cell`。

---

## 二、严重（4/4）

| 编号 | 问题 | 改动文件与要点 | 验证结果 |
|---|---|---|---|
| S-1 | 专辑/歌手网格内联 `onclick` 存储型 XSS | `app/templates/index.html`：专辑卡、播放全部、删除按钮、歌手卡全部改为 `data-*` + `onclick="fn(this.dataset.x)"`；删除按钮用 `data-album` 承载 `encodeURIComponent` 结果，不再把值拼进 JS 字符串 | 浏览器实测：写入 XSS 专辑名后切到专辑视图，`document.title` 仍为“MusicNest - 管理后台”，payload 仅作为文本显示（PASS） |
| S-2 | 保存任意设置会清空网易云 Cookie | `main.py`：GET 脱敏并返回 `netease_cookie_set`；POST 对 `netease.cookie` 的空值/哨兵 `******` 视为“不修改”，`netease` 子键递归合并；`index.html`：Cookie 输入框不回填，仅用户实际输入才提交；未输入时“验证”按钮验证服务端已存 Cookie | 接口：POST 设置 `MUSIC_U=SECRET123` → GET 返回空 cookie 且 `cookie_set=true` → 再保存其它配置 → 磁盘 Cookie 仍为 `MUSIC_U=SECRET123`。浏览器实测保存日志行数后 `cookie_set` 仍为 true（PASS） |
| S-3 | `/api/config` 无类型校验，可持久化类型污染 | `main.py`：新增 `_validate_config_updates`，按 `DEFAULT_CONFIG` 递归校验类型（bool 与 number 严格区分），未知键/未知子键 400，数值范围校验（poll_interval、media_watcher_interval、log_lines、scan/sync interval、download.max_concurrent）；校验全部通过后才落盘 | `netease:"oops"`、`alarms:"oops"`、`download:"x"`、`netease.evil` 全部 400；`poll_interval=999`、`max_concurrent=9` 400（PASS） |
| S-4 | `music_path` 可改成任意目录，扫描/删除边界漂移 | `main.py`：`_validate_music_path` 限定在预置挂载点（`/music` 与 `MUSIC_PATH`）及其子目录、必须存在且为目录；变更后调用 `scanner.set_music_path()` 并后台重建索引；`scanner.py` 新增 `set_music_path`（切根、清空索引、失效校验标记） | `music_path=/etc` → 400；改为 `/tmp/mn/music/Bulk` → 200 且 `/api/music/stats.music_path` 同步；切回原目录 → 200（PASS） |

---

## 三、高（6/6）

| 编号 | 问题 | 改动文件与要点 | 验证结果 |
|---|---|---|---|
| H-1 | 首次扫码登录后 `server_host` 仍是 localhost | `main.py`：抽出 `_detect_lan_server_host()` / `_ensure_server_host()`；lifespan、扫码登录、密码登录成功后均调用；`_play_on_device` 在 server_host 仍为 localhost 时记录明确错误并拒绝下发 | 逻辑级：将 `server_host` 置为 localhost 后调用 `_ensure_server_host()`，返回 `http://10.51.136.200:58092` 并写回配置（PASS）；真机拉流未验证 |
| H-2 | 语音指令可写成 null/字符串导致链路失效 | `main.py`：`_validate_voice_command_payload` 校验 type 枚举、keywords 非空 `list[str]`、enabled 布尔、param 取值；POST/PUT 均校验；`_init_voice_engine` 跳过坏配置；`engine/voice.py` 循环前增加类型守卫 | `keywords:null`、`keywords:"播放歌曲"`、`type:"rm -rf"` 均 400；合法指令 200（PASS） |
| H-3 | 重复登录/重开监控泄漏旧 monitor 与 media_watcher | `main.py`：`_start_monitor` 入口先 `await media_watcher.stop()`、`await monitor.stop()` 并置空，再创建新实例 | 代码走查 + 无真机；重复调用路径不会再叠加轮询循环（逻辑级） |
| H-4 | 下载器跟随重定向无域名校验 | `download/worker.py`：新增 `_validate_download_request_hook`，挂到下载 `AsyncClient(event_hooks={"request": ...})`，对每一跳（含 3xx）复用 `is_safe_download_url` | 单元级：私网 `127.0.0.1`、`evil.example.com` 均抛 `RequestError`（blocked），`kwcdn.kuwo.cn` allowed（PASS） |
| H-5 | 曲库超过 1000 首只显示前 1000 首 | `main.py`：`/api/music/songs` 上限提到 20000，offset 负值归零，响应增加 `limit/offset/returned/truncated`；前端新增 `SONG_FETCH_LIMIT=20000` 并替换 5 处请求，超限时在“共 N 首”后显式提示 | 1004 首测试库：接口 `returned=1004,total=1004,truncated=false`；浏览器音乐库显示“共 1004 首”（PASS） |
| H-6 | 网易云 Cookie 明文发往 9 个第三方网关 | `search/netease.py`：新增 `_cookie_allowed_gateways()`，默认仅 HTTPS 与 localhost/127.0.0.1 网关，可用环境变量 `NETEASE_COOKIE_GATEWAYS` 显式追加；请求与 Cookie 校验均只对受信网关携带 Cookie | `/api/sources/health` 显示 7 个网关允许携带 Cookie，其余 3 个明文 HTTP 网关为 `cookie_allowed=false`（PASS） |

---

## 四、中（11/11）

| 编号 | 问题 | 改动文件与要点 | 验证结果 |
|---|---|---|---|
| M-1 | 播放列表点在线歌曲会播本地第 N 首 | `main.py::_play_on_device`：filepath 为 http(s) 时注册 `_online_urls` 并走 `/api/music/proxy/{hash}`，不再回落到本地索引；本地索引找不到时直接失败并提示，不再错播 | 无真机，代码走查；在线分支与本地分支彻底分离（逻辑级） |
| M-2 | 切歌不重置 duration | `main.py`：在线/本地两条成功路径均无条件 `play_state.duration = int(song.get("duration") or 0)`；seek 对 `duration<=0` 拒绝 | 代码走查（逻辑级，无时长设备路径） |
| M-3 | 音量未 clamp | `main.py`：`/api/player/volume` 解析失败返回 code 1，成功值 `max(0,min(100))` 后再写状态 | `volume:"abc"` 返回 code 1；150 会被 clamp 为 100（PASS） |
| M-4 | media_watcher 只启动时读设备勾选 | `engine/media_watcher.py`：新增 `refresh_selections()`，`_watch_all_devices` 每 2 秒重读 `device_selections` 并为新设备初始化状态 | 代码走查（逻辑级） |
| M-5 | 多点位非法入参 500 | `main.py`：睡眠定时 minutes、闹钟 hour/minute/days/song_index、歌单名、删除歌曲 body 均改为显式校验，返回 code 1 或 400 | `minutes:"abc"`、`hour:"abc"`、歌单名 123、非 JSON DELETE 均被拒绝（PASS） |
| M-6 | 5 秒认领窗口小于处理耗时，连续语音丢指令 | `main.py`：`try_claim_query(..., within_sec=30.0)` 与 `MESSAGE_TTL_SEC` 对齐 | 代码走查；新消息使用更新时间戳，重复说同句仍可被认领（逻辑级） |
| M-7 | 歌手卡片“播放全部”必失败 | `index.html::playArtistSongs`：`r.data` 改为 `r.data.songs` | 代码走查；接口返回 `{songs,total}` 结构已匹配（PASS，无设备时预期提示未登录设备而非 TypeError） |
| M-8 | 配置接口可改凭据/业务开关 | `main.py`：`_CONFIG_WRITE_BLOCKED_KEYS` 拒绝 `miot_token/user_id/device_id/ssecurity/pass_token/device_selections/voice_commands/playlists/playlist_sync/alarms` | 6 个键逐一 POST 全部 400（PASS） |
| M-9 | 删除歌手/专辑 rmtree 可能删未索引新文件 | `main.py`：删除改为“只删索引内文件 + 清理封面/歌词等附属文件 + 自底向上删空目录”，不再 `rmtree`；新增 `_cleanup_dir_after_index_delete` | 构造“已索引 old.mp3 + 扫描后新增未索引 new_unindexed.mp3”：删除歌手返回“已删除 1 首”，old.mp3 删除、new_unindexed.mp3 保留（PASS） |
| M-10 | GET 配置不能原样回传（version 等） | `main.py`：POST 忽略 `version`，并兼容旧顶层 `flac_priority` → `download.flac_priority`；前端删除重复覆盖的 `loadConfig/saveConfig`，合并为唯一实现 | `POST {"version":"0.0.92","flac_priority":true}` → 200（PASS） |
| M-11 | 歌单监听按下标操作 | `main.py`：改为 `DELETE/POST /api/playlist-sync/{source}/{pl_id}(/refresh)`，`_find_playlist_sync_index` 按 source+id 定位；`index.html` 同步改为 data-source/data-id | 单元级：`("netease","222") → index 1`、不存在 → -1；删除不存在 id 返回 code 1（PASS） |

---

## 五、低（13/13）

| 编号 | 问题 | 改动文件与要点 | 验证结果 |
|---|---|---|---|
| L-1 | 正常轮询打 INFO | `main.py`：外部播放检测日志改 `logger.debug` | 源码检查；5s 轮询不再产生 INFO（PASS） |
| L-2 | compose 缺 build | `docker-compose.yml`：新增 `build: .`，保留 image 名；README 示例同步 | `docker compose config` 语义正确（PASS，未实际构建） |
| L-3 | ffmpeg 仅 amd64、版本浮动、无校验 | `Dockerfile`：固定 `FFMPEG_VERSION=7.0.2`，按 `TARGETARCH` 映射 amd64/arm64/armhf；新增 `FFMPEG_SHA256` 构建参数，传入时 `sha256sum -c` 强制校验，未传则输出警告 | 三个架构包地址实测 HTTP 206 可下载；校验参数为可选（PASS，校验值未内置） |
| L-4 | duration 定时结束不重置状态 | `main.py::_sleep_timer`：finally 中重置 `_sleep_timer_mode/_remaining/_task` | 源码检查（逻辑级） |
| L-5 | offset 负数返回空列表 | `main.py`：`offset=max(offset,0)` | `offset=-5&limit=5` 返回 5 条（PASS） |
| L-6 | 清空已完成会删失败记录 | `tracker.py`：`clear_finished_tasks(status)`；接口 `?status=success/error/all`；前端拆成“清空已完成/清空失败” | 成功/失败任务各 1 个：清 success 后 error 仍在，再清 error 全空；非法 status 返回 code 1（PASS） |
| L-7 | 已 success 的任务重复下载无反应 | `tracker.py`：`ON CONFLICT ... WHERE status IN ('error','success')`，重置为 waiting 并清进度 | 代码走查（逻辑级） |
| L-8 | `/api/device/play` 任意 URL | `main.py`：`_is_allowed_device_play_url` 仅允许 server_host 的 `/api/music/` 或音源白名单；校验移到 miot 检查之前 | `http://169.254.169.254/x` 返回 code 1 明确拒绝（PASS） |
| L-9 | 在线封面未转义 | `index.html`：`songCover/trackCover/album cover` 全部 `escAttr`；专辑封面空值回退 vinyl | 源码检查（PASS） |
| L-10 | 服务端忽略 Range 时进度虚高 | `worker.py`：200 且存在续传时重置 `existing_size=0`，以 `wb` 从头写 | 源码检查（逻辑级） |
| L-11 | probe_stdout 异常路径 NameError | `main.py`：`probe_stdout = b""` 在 try 前初始化 | 源码检查（PASS） |
| L-12 | `_restart_monitor_if_running` 死代码 | `main.py`：保留并接入 `/api/config`，poll_interval / media_watcher 相关配置变更后自动重启监控（替代仅提示“重启生效”） | 源码检查（PASS） |
| L-13 | limit 写在 docstring 前 | `main.py::api_music_songs`：docstring 置首，参数处理在后 | 源码检查（PASS） |

---

## 六、优化 P0（6/6）

| 编号 | 优化 | 改动要点 | 验证结果 |
|---|---|---|---|
| P0-1 | 曲库 1000 首截断 | 同 H-5 | 1004 首完整可见（PASS） |
| P0-2 | 歌词界面 | `index.html`：播放器新增歌词按钮 + 歌词抽屉（完整歌词、当前行高亮/滚动、±0.5s 偏移）；数据复用 `/api/lyrics/file`，`updateProgress` 驱动同步 | `/api/lyrics/file` 返回 2 行歌词；JS 语法校验通过；抽屉仅在播放会话中出现，无真机未做整链路浏览器验证（逻辑级） |
| P0-3 | “播放歌单”播的不是自建歌单 | `main.py`：新增 `_match_playlist_by_name`（精确→包含→difflib）、序位解析（“第三首”）、`_play_song_list_on_device`；未匹配时回播报可用歌单名；无参数仍回退全库 | 单元级：“睡前歌单”→精确命中、“睡前”→包含命中、“跑部”→“跑步”（模糊）、“不存在”→None（PASS） |
| P0-4 | 查询/失败无语音反馈 | `config.py` 新增 `voice_feedback_enabled`（默认关）；`main.py` 新增 `_voice_speak`，查询结果、失败/空结果时调用；设置页可开关 | 代码走查 + 配置读写验证（逻辑级，TTS 需真机） |
| P0-5 | 歌手页播放全部失败 | 同 M-7 | `r.data.songs` 已修正（PASS） |
| P0-6 | 保存设置清空 Cookie | 同 S-2 | 接口 + 浏览器实测 Cookie 保留（PASS） |

---

## 七、优化 P1（10/10）

| 编号 | 优化 | 改动要点 | 验证结果 |
|---|---|---|---|
| P1-1 | 在线搜索无试听 | `main.py`：新增 `/api/music/preview`（白名单 + Range 透传）与 `/api/music/preview/resolve`（酷我 `_get_music_formats` / 网易云 `get_download_url`）；`index.html`：结果行“试听”按钮，30 秒自动停止，可再次点击暂停 | 非法 URL 预览 403；解析接口逻辑走查；沙箱无法访问酷我/网易云，未做真实播放（逻辑级） |
| P1-2 | 双源结果不合并 | `index.html`：`buildSongGroups` 按归一化 `title|artist` 合并，一行展示多音源 badge、每源独立下载按钮，标题显示“N 源” | 分组逻辑走查；外网不可用，未做真实双源搜索（逻辑级） |
| P1-3 | 仪表盘半成品 | `index.html`：新增“下载队列 / 外部依赖健康度 / 最近播放 / 最近添加”四张卡片，数据来自 `/api/download/tasks`、`/api/sources/health`、`/api/music/history`、`/api/music/recent` | 浏览器实测：健康度显示“网易云网关 10/10 可用、Cookie 已配置、小米未登录、酷我可用”（PASS） |
| P1-4 | 队列只读 | `main.py`：`/api/player/playlist` 支持 `set/insert/remove/clear` 并修正 current_index；`index.html`：播放列表头“清空”、每行“下一首播放/移除” | 接口：set=2 → insert → `[a,x,b]` → remove → `[x,b]` → clear=0（PASS） |
| P1-5 | 闹钟周期/播完即停 | `index.html`：闹钟编辑器新增周一~周日复选框与“工作日/周末/每天”快捷；睡眠定时新增“播完当前歌曲/播完当前专辑” | 后端 days 与 mode 参数校验通过；UI 代码走查（逻辑级） |
| P1-6 | 下载无进度、清空误删失败 | `tracker.py`：schema 升到 v2，新增 `downloaded_bytes/total_bytes` 与 `update_task_progress`；`worker.py` 每秒写回进度；`index.html` 显示进度条/百分比/大小、失败原因可展开；清空拆分同 L-6 | 列迁移成功（user_version=2）；接口返回进度字段；真实下载未运行（逻辑级） |
| P1-7 | 无历史与收藏 | `tracker.py`：新增 `favorite` / `play_history` 表及切换/查询函数；`main.py`：`/api/music/favorites(/ids)`、`/api/music/favorite`、`/api/music/history`、`/api/music/recent`、`/api/music/suspects`；播放成功写历史；音乐库列表与播放器均可收藏；语音新增 `play_favorite`/`play_recent`；仪表盘展示最近播放/添加 | 接口：收藏切换 true→false、收藏列表返回 SongA、历史返回 SongA（PASS）；浏览器“我的收藏”空态正常（PASS） |
| P1-8 | 网页不能听歌 | `index.html`：播放器新增“本机播放”按钮，浏览器 `<audio>` 播放 `/api/music/play/{idx}?transcode=1`，暂停音箱避免双声道，播放/暂停、进度、seek、上下曲联动；`main.py` 新增 `/api/player/pause` | JS 语法校验通过；无播放会话未做浏览器整链路验证（逻辑级） |
| P1-9 | 设置页覆盖不全 | `index.html` + `config.py`：新增 media_watcher 开关/间隔、语音反馈、聚合搜索、自动播放 API、歌单同步间隔、日志行数、并发下载数、命名预设；`aggregate_search_enabled` 等缺失默认值补齐 | 浏览器实测：媒体状态拦截、语音反馈、并发下载数、导出配置等控件可见，修改日志行数保存成功（PASS） |
| P1-10 | 扫描无进度/差异 | `scanner.py`：`_scan_progress` 记录 processed/total/current/added/removed/failed；`main.py`：`/api/music/scan` 改后台任务，新增 `/api/music/scan/progress`；`index.html` 进度条 + 完成摘要 + 页面重入继续轮询 | 实测：`processed=1005,total=1005,added=0,removed=1`，完成后前端显示摘要（PASS） |

---

## 八、优化 P2（10/10，含取舍说明）

| 编号 | 优化 | 改动要点 | 验证结果 |
|---|---|---|---|
| P2-1 | 语音匹配太脆 | `scanner.py`：新增 `fuzzy_search`（difflib，精确优先）；`main.py`：未命中且含“播放/来一首/想听/放点”等意图时，把整句当搜索词兜底（本地模糊 → 在线） | “SongAA”→“SongA/SongB”；“SongC-Editd”→“SongC-Edited”（PASS，逻辑级） |
| P2-2 | 只能播第一个设备 | `config.py` 新增 `preferred_device_id`；`_get_target_device` 优先用户选择；`playSong` 优先播放器下拉选中的设备；播放器新增设备下拉并保存配置 | 代码走查 + 设置读写（逻辑级） |
| P2-3 | 封面/元数据不能改 | `main.py`：`/api/music/metadata` 用 ffmpeg `-c copy` 重写标题/歌手/专辑，可选在线封面嵌入；`/api/music/suspects` 列出缺歌手/缺专辑/乱码；`index.html`：歌曲行铅笔按钮 + 编辑弹窗（含“在线补齐封面”）、“待整理”视图 | 实测改写 SongC：ffprobe 显示 `title=SongC-Edited/artist=R-Edited/album=Alb2-Edited`；suspects 接口返回正常（PASS）。在线封面嵌入未验证（外网不可用） |
| P2-4 | 下载中心缺控制 | `config.py`：`download.max_concurrent` + `naming_preset`；`worker.py` 读取并发与命名预设（歌手/专辑/歌名、歌手/歌名、平铺）；`tracker.py`：`cancel_task`、`retry_all_failed`；`main.py` 新增取消/批量重试接口；`index.html`：取消按钮、重试全部失败、音源筛选 | 命名预设读写通过；非法预设 400；`max_concurrent=9` 400；取消不存在任务返回 code 1（PASS）。**限速未实现**（会引入额外流量整形复杂度，当前个人单机场景收益低）；下载中任务无法中断，只能取消等待任务 |
| P2-5 | 酷我不能整张专辑下载 | `main.py`：`/api/download/album` 支持 `source=kuwo`（`get_album_detail` 取曲目）；专辑详情页“下载全部”本就走逐首入队，酷我可见 | 代码走查；外网不可用未实测（逻辑级） |
| P2-6 | 外部依赖无健康度 | `netease.py`：`get_gateway_status`/`get_last_verify_ok_at`；`main.py`：`/api/sources/health`；仪表盘展示网关、Cookie、小米 token、酷我状态 | 浏览器实测健康度卡片正常（PASS） |
| P2-7 | 歌单同步无时间线 | `main.py`：手动同步写 `last_sync_at/last_sync_new`；列表返回该字段；`index.html` 新增“最近同步”列 | 代码走查（逻辑级，需外网验证真实同步） |
| P2-8 | 配置备份/日志/更新提示 | `main.py`：`/api/config/export`（脱敏 YAML）、`/api/config/import`（同样校验）、`/api/logs`（脱敏尾部日志）、`/api/update/check`（GitHub Releases）；`index.html` 运维区四个按钮 | 导出 200 且首行 `aggregate_search_enabled: true`；导入 `log_lines:150,max_concurrent:3` 成功且 Cookie 未被覆盖；logs/update 返回 200（PASS） |
| P2-9 | 移动端/PWA | `main.py`：`/manifest.webmanifest`；`index.html`：manifest、theme-color、apple-touch-icon、apple-mobile-web-app 元信息；**窄屏卡片化**：9 张列表表格加 `mn-cards` 类，`@media (max-width: 767.98px)` 下 `table/tbody/tr` 转块级卡片、`td` 转 `flex` 并用 `::before` 渲染表头标签（`app.js` 用 MutationObserver 跟随动态渲染写入 `data-label`，渲染函数零改动）；同时覆盖窄屏原有 `.table{min-width:600px}` 避免卡片被裁切 | manifest 200 且字段正确；390px 视口计算样式实测 `tr=block/border-radius=8px`、`td=flex`、`::before` 依次为 `#/标题/歌手/专辑/时长/格式/操作`、`thead=none`；1280px 恢复 `table-row/table-cell`、表头可见；桌面截图表格无变化（PASS） |
| P2-10 | 工程底座 | 后端：`app/main.py` 拆为 `app/core.py`（配置/全局状态/辅助函数/生命周期，逻辑零改动）+ `app/routers/{player,library,download,voice,config}.py`（94 个端点按域迁移，`@app`→`@router`），`main.py` 仅剩 105 行应用装配与页面路由；可重绑定全局（`monitor/miot_client/media_watcher/睡眠定时` 等）统一走 `core.X`，避免导入期快照绑定。前端：3864 行内联脚本抽为 `app/static/js/app.js`（`type="module"`），136 处内联事件改为 `MN.xxx(...)`，末尾集中生成 `window.MN` 桥接；`downloadSourceFilter` 这类事件内赋值改由 `MN.setDownloadSourceFilter`。另有 8 个冒烟用例 | 路由表 99 条与拆分前逐条一致（missing/extra 均为空）；`pytest -q` → 8 passed；跨域接口冒烟（status/config/devices/music/player/timer/alarm/playlist/voice/download/playlist-sync/monitor/logs/manifest/首页）全部 200；`node --check` ESM 通过、浏览器控制台 0 报错（PASS） |

---

## 九、安全边界与兼容性

- 保持项目定位：单用户、内网、无鉴权；未引入账号体系、公网暴露、多用户隔离。
- 未实现清单外排除项：新增音源、自动整理音乐文件、多房间同步。
- 配置写入进一步收紧（凭据/业务数据专用端点），`music_path` 限制在挂载点内；下载与代理一致做逐跳域名校验；网易云 Cookie 默认只发 HTTPS/本地网关。
- 兼容性：旧前端写法（顶层 `flac_priority`、`netease_cookie`）仍被接受并映射到新结构；SQLite 通过 `PRAGMA user_version` 从 1 平滑升级到 2；旧歌单监听下标接口被 source+id 取代（前端同步更新）。

---

## 十、未完成/受限项汇总

| 项目 | 状态 | 原因 |
|---|---|---|
| MiOT 真机播放/暂停/登录/TTS | 仅逻辑级验证 | 沙箱无小爱音箱与小米账号 |
| 酷我/网易云在线搜索、试听、下载、专辑下载、封面补齐 | 仅逻辑级验证 | 沙箱无法访问对应 CDN/网关 |
| P2-4 下载限速、下载中任务中断 | 未实现 | 需要流量整形与连接中断控制，个人单机场景收益低；已实现并发/命名/取消等待/批量重试/筛选 |
| 前端按页面拆多文件 | 未拆分 | P2-10 采用“原生 ESM 单模块”方案（用户允许二选一）：模块作用域已消除全局函数覆盖，再按页面拆文件需大量跨模块导出且无构建链校验，收益低于风险 |
| MiOT/在线音源真机与公网路径 | 仅逻辑级验证 | 同第九条，沙箱无设备与外网，拆分后这部分逻辑未改动 |

---

## 十一、P2-10 拆分后的目录结构

前文表格中的 `app/main.py` 指拆分前的入口文件；拆分后同一段逻辑的落点如下（仅物理搬迁，未改实现）：

| 文件 | 内容 |
|---|---|
| `app/main.py`（105 行） | FastAPI 实例、静态挂载、全局异常处理、HTTP 日志中间件、`lifespan` 绑定、页面路由（`/`、`/logo-preview`、`/favicon.ico`、`/manifest.webmanifest`）、`include_router` |
| `app/core.py`（3068 行） | 配置、日志、Jinja 环境、`PlayState`、代理白名单、睡眠定时/闹钟状态、语音指令执行、生命周期、全部辅助函数与常量 |
| `app/routers/player.py` | `/api/player/*`、`/api/lyrics/*`、`/api/timer/*`、`/api/device/play|control` |
| `app/routers/library.py` | `/api/music/*`、`/api/search`（本地）、`/api/stats/dashboard` |
| `app/routers/download.py` | `/api/download/*`、`/api/playlist-sync*`、`/api/search/online`、`/api/artist/*`、`/api/album/*` |
| `app/routers/voice.py` | `/api/voice/*`、`/api/monitor/*`、`/api/alarm*`、`/api/playlist*` |
| `app/routers/config.py` | `/api/status`、`/api/sources/health`、`/api/config*`、`/api/devices*`、`/api/logs`、`/api/update/check`、`/api/netease/verify-cookie` |
| `app/static/js/app.js` | 原 `index.html` 内联脚本（ESM），末尾 `window.MN` 桥接供内联事件调用 |

---

# 第二轮：拦截链路与周边缺陷（REVIEW-2026-12-15-round2）

依据 `REVIEW-2026-12-15-round2-interception.html` 全量实施。报告使用拆分前的 `main.py` 行号，本轮按当前结构对应：
`main.py` 的拦截/语音逻辑现在位于 `app/core.py`，端点位于 `app/routers/*`，轨道1/轨道2 分别位于
`app/engine/monitor.py`、`app/engine/media_watcher.py`。

## 与首轮重叠项核对（不重复修改）

| 报告引用 | 首轮状态 | 本轮处理 |
|---|---|---|
| M-6（5s 认领窗口） | 已修（认领窗口对齐 30s） | 沿用，未改 |
| H-3（monitor 泄漏） | 已修（重启前停旧实例） | 本轮 `_start_monitor/_stop_monitor` 复用 |
| M-4（设备勾选快照） | 已修（每轮重读 selections） | 沿用 |
| H-2（语音配置校验） | 已修 | 新增 `id` 字段不影响校验 |
| P0-3（歌单播放）/ P0-4（语音反馈）/ P2-1（匹配脆）/ L-1（轮询 INFO） | 已修 | 沿用；P0-4 作为 D 档可选开关保留 |
| 首轮记录的 `TRANSCODE_CACHE_MAX_BYTES` / `_COVER_CACHE_MAX_BYTES` NameError | 上一轮仅记录未修 | 本轮修复（见下） |

## V-1 ~ V-12

| 编号 | 改动要点 | 文件 | 验证 |
|---|---|---|---|
| V-1 | 拦截不再用 `handled` 过滤：只要内容不是我们下发的就 `stop_all_media`；`handled` 只用于避免同一 query 被双轨重复执行 | `media_watcher.py:_on_playback_started` | C4（无 query 仍 stop）/C7（handled 仍 stop、不重复执行）PASS |
| V-2 | 起播判定 = status 0→1 **或** status 恒为 1 但曲目指纹变化 | `media_watcher.py:_watch_device` | C2 PASS（旧实现为 0 次） |
| V-3 | 15s 自播窗口升级为"窗口 + 曲目指纹（标题归一化+时长±3s）"，指纹不一致立即按原生处理；指纹缺失保守回退并记 WARNING | `media_watcher.py:_matches_own_track`、`miot/client.py:set_own_track/get_own_track` | C8/C8b PASS |
| V-4 | 冷却按 `(设备, query/指纹)` 维度，5s；不同指令不共享 | `media_watcher.py` | C3（同 query 只拦 1 次）/C9（不同 query 各拦 1 次，共 2）PASS |
| V-5 | 首拉只跳过 `age > 15s` 的历史，窗口内消息照常处理 | `monitor.py` `FIRST_PULL_SKIP_SEC` | C1 PASS（1s 前消息被处理且不重复） |
| V-6 | `_start_media_watcher` / `_stop_media_watcher` 独立；配置项成对启停；默认 `conversation_monitor_enabled=true` | `core.py`、`routers/config.py`、`config.py` | C10 PASS；`/api/config` 读写验证 |
| V-7 | 本地播放/上下首/歌单：压制块内只做 stop+状态，`play_music_url` 移到压制结束后；播后 0.6s 校验 status，未起播补发一次 | `core.py`、`routers/player.py`、`_play_with_verify` | 代码路径复核 + C⑤；无真机，播放侧仅逻辑级验证 |
| V-8 | `get_latest_ask` 请求级 3s 超时、轨道2 状态请求 3s、轨道1 单设备 3.5s；回调用队列 worker 串行消费，轮询不再被搜索阻塞 | `miot/client.py`、`monitor.py`、`media_watcher.py` | C1/C6 队列路径 PASS；超时分支为代码走查 |
| V-9 | 3s 内同一 query 已在其它设备处理则跳过（多设备回声去重） | `core.py:_is_cross_device_duplicate` | 逻辑级验证（无多设备） |
| V-10 | status 兼容 `"1"` / `{"value":1}` / `true`；detail 同时解析 name/duration/position（毫秒自动换算） | `media_watcher.py:_parse_status_detail` | C5 PASS（4 种形态均为 1） |
| V-11 | 运行期设备增补 `update_devices`；60s 设备刷新任务，失败按 30→300s 退避；`/api/monitor/status` 暴露 `last_error` 与各设备失败数 | `monitor.py`、`media_watcher.py`、`core.py:_device_refresh_loop`、`routers/voice.py` | 接口 200 结构校验；退避为代码走查 |
| V-12 | `_play_lock` 内不再做设备 IO：播放/切歌/暂停/恢复/音量/智能恢复/媒体拦截全部改为"锁内算状态 → 锁外 IO → 回锁写状态" | `core.py`、`routers/player.py` | 冒烟 + 浏览器回归；并发时序为代码走查 |

## A ~ E 档

| 档 | 落地内容 | 验证 |
|---|---|---|
| A① | 独立 `_start_media_watcher` / `_stop_media_watcher`，可与轨道1 分开启停 | C10 + 配置接口 |
| A② | `conversation_monitor_enabled` 默认 `true` | C10 PASS |
| A③ | 开关成对启停（关对话监控同时停轨道2；关轨道2 立即停实例） | `routers/config.py` 实时生效分支 |
| A④ | 设备列表失败退避重试（30s 起、上限 300s），成功恢复基础间隔 | `_device_refresh_loop` 代码走查 |
| A⑤ | `last_error` + 各设备 `failures` 状态 | `/api/monitor/status` 200 且含 `media_watcher` |
| B①-④ | `_parse_status` 增补曲目信息；指纹随 `mark_own_play` 下发；指纹不一致按原生处理；冷却按指纹/query | C2/C8/C8b/C9 PASS |
| B⑤ | 空闲降频仅在近 30s 无语音事件时启用（`seconds_since_last_voice`） | 代码走查 + 观测日志 |
| B（模式） | `native_guard_mode = off/shadow/enforce`，默认 `enforce`；非法值 400；shadow 只记 WARNING 不拦截 | 配置接口：`oops`→400、`shadow`→200；C 档全部在 enforce 下通过 |
| C① | 首拉只跳过 age>15s | C1 PASS |
| C② | 对话/状态请求 3~3.5s 超时 | 代码走查 |
| C③ | 回调队列 worker，轮询与执行解耦 | C1/C6 PASS |
| C④ | 锁内无网络 IO | 代码走查 + 冒烟 |
| C⑤ | play 移到压制之后 + 播后 0.6s 校验并按需补发 | `_play_with_verify` |
| C⑥ | `play_playlist/next/prev` 复用压制块 | 代码走查（无真机） |
| D① | README 新增「固定前缀」用法（私人电台/音乐盒），并给出 shadow 观察建议 | README「语音指令」章节 |
| D② | 语音反馈 `voice_feedback_enabled` 默认关闭（首轮已有，本轮保留并文档化） | 配置默认值 |
| D③ | 新增 `tts_duck_enabled`（默认关）与 `tts_duck_volume`（默认 15），拦截后 2s 恢复 | 设置页 + 配置接口 |
| E① | 每次 0→1 起播记录完整 INFO：device/reason/status/name/duration/position/指纹/own_recent/own_track/mode/raw_keys | debug.log 观测点 |

## N-1 ~ N-9

| 编号 | 改动要点 | 验证 |
|---|---|---|
| N-1 | `_parse_timer_minutes` 支持中文数字、"半小时"、"X 个小时"；"三十分钟后停止播放"可正确设置 30 分钟 | C11（30/30）PASS |
| N-2 | 分支链末尾新增统一兜底：命中但无实现的 type 记 WARNING 并回提示，不再静默 | 代码走查（C11 覆盖正则型） |
| N-3 | "关机/关闭设备"移出 stop 关键词；play_song 本地无结果时对新闻/广播/天气等非音乐名词直接跳过在线搜索并记日志 | C11（关机→None、播放新闻→play_song）PASS |
| N-4 | 播放 URL 改用 `filepath` 的 md5 稳定 key：新增 `/api/music/play/key/{key}`（先于索引路由注册），旧 `/api/music/play/{index}` 保留 | curl：有效 key 200、无效 key 404 |
| N-5 | 播放队列/索引/设备/模式/音量持久化到 `DB_PATH 同目录/play_state.json`（去抖 0.5s + 20s 定时 + 退出落盘），启动恢复但不自动开播 | 单元往返：2 首/index=1/list_loop/volume=33 全部恢复 |
| N-6 | `_smart_resume_task` 单例；恢复前校验 `current_index` 未被切换、设备仍空闲 | 代码走查 |
| N-7 | 语音指令新增稳定 `id`（旧配置启动时补发）；前端按 id 编辑/删除，新增 `/api/voice/commands/by-id/{id}` 两条路由，索引接口保留兼容 | 浏览器：指令页 52 行、编辑行正常展开；接口 200 |
| N-8 | 默认指令补充改为按 `(type, param)` 去重；加载时按 `(type, param, keywords)` 清理历史重复项 | 代码走查 + 启动无异常 |
| N-9 | 仪表盘磁盘统计改用 `config.music_path`；外部播放匹配按曲名缓存 8s（曲名变化才重新全库搜索） | 接口 200；缓存逻辑代码走查 |

## 遗留隐患

| 项 | 处理 |
|---|---|
| `TRANSCODE_CACHE_MAX_BYTES` 被行尾注释吞掉导致 NameError | 拆成独立赋值（1GB） |
| `_COVER_CACHE_MAX_BYTES` 只有引用没有定义 | 新增常量（512MB） |

## 验证证据

- `pytest -q tests/test_smoke.py` → **8 passed**
- 离线假 client 复跑报告第六节：**C1–C11 共 16 个断言全部 PASS**（脚本 `/tmp/probe_round2.py`，未入库）
  - C1 首拉窗口内回调 1 次且不重复；C2 指纹变化拦截 1 次；C3 同 query 冷却只拦 1 次；
    C4 无 query 仍 stop；C5 四种 status 形态均解析为 1；C6 TTL 29s/31s = 1/0；
    C7 handled 仍 stop 不重复执行；C8/C8b 指纹一致/缺失均不误拦；C9 不同 query 各拦 1 次；
    C10 默认 `conversation_monitor_enabled=true / media_watcher_enabled=true / enforce / 降音量关`；
    C11 中文定时 30、半小时 30、播放新闻→play_song、关机→不触发 stop
- 接口冒烟（当前结构）：`/api/status`、`/api/config`、`/api/monitor/status`、`/api/voice/commands`、
  `/api/player/state`、`/api/player/progress`、`/api/music/stats`、`/api/music/songs`、`/api/timer/sleep`、
  `/api/alarm`、`/api/playlist`、`/api/download/tasks`、`/api/stats/dashboard`、`/` 全部 **200**
- 配置校验：`native_guard_mode=oops` → **400**；`shadow` → 200 且 GET 回读一致；再恢复 `enforce`
- 稳定播放键：有效 key → **200**，无效 key → **404**
- 浏览器实测（Chrome）：设置页显示「原生播放识别模式=enforce」「拦截前临时降音量=关」；
  语音指令页 52 行、点击编辑可展开编辑行；控制台 **0 报错**
- 限制：沙箱无小米音箱与外网，设备侧（真实 stop/play/指纹回报）仅逻辑级验证；
  TTS 实际响度、云端是否先起播等残差需真机按 E 档日志观察。

## 新增/变更配置项

| 配置 | 默认 | 说明 |
|---|---|---|
| `conversation_monitor_enabled` | `true`（原 false） | 默认开启拦截链路 |
| `native_guard_mode` | `enforce` | off/shadow/enforce |
| `monitor_device_refresh_interval` | `60` | 设备列表刷新间隔（20-600s，失败自动退避） |
| `tts_duck_enabled` | `false` | 拦截前临时降音量 |
| `tts_duck_volume` | `15` | 临时音量（0-100） |
