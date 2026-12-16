<div align="center">

# MusicNest

<p align="center">
  <img src="app/static/musicnest-logo.svg" alt="MusicNest Logo" width="180" height="180">
</p>

**小米音箱本地音乐播放服务 · 让小爱同学播放你 NAS 上的私人音乐库**

[功能](#-核心功能) · [架构](#-架构总览) · [快速开始](#-快速开始) · [语音指令](#️-语音指令) · [API](#-api-一览) · [更新日志](#-更新日志)

> 本项目为纯 AI 开发项目，全部代码由 AI 编写，未经过人工编写。

</div>

---

## 📝 项目简介

MusicNest 是一个运行在 NAS / 服务器上的 Docker 化音乐管理服务，把你的本地音乐库（按 `歌手/专辑/歌曲` 多层目录组织）接入小米生态：通过**小爱同学语音指令**或**Web 管理界面**即可在小爱音箱上播放 NAS 上的音乐，并支持**在线搜索下载**（酷我 / 网易云）以补充曲库。

- **后端**：FastAPI + uvicorn + asyncio（Python 3.11+）
- **前端**：单页 HTML + Bootstrap 5 + 原生 ESM 模块（无构建步骤，零依赖）；Bootstrap CSS/JS/Icons 已内置到 `app/static/vendor/`，NAS 断外网也能正常布局与弹窗
- **设备侧**：小米 MiOT / MiNA HTTP API（设备控制、播放、UBus 请求）
- **运行**：Docker / docker compose（含静态编译 ffmpeg）

---

## ✨ 核心功能

### 🎵 本地音乐库
- **多层目录扫描**：支持 `Artist/Album/song.mp3`、`Artist - Album/01 - song.flac`、`Disc 1/...` 等常见结构
- **多音乐根目录（R6-B8）**：`music_paths` 可挂载多个 NAS 目录，按 realpath 去重、播放键稳定；设置页可增删根目录
- **ffprobe 元数据**：自动读取 tag（标题/歌手/专辑/时长），路径作为 fallback
- **歌词关联**：自动匹配同名 `.lrc` / `.txt` 歌词文件
- **封面提取**：从音频文件中提取封面图缓存到 `/data`，无封面回退黑胶唱片 SVG（并用 `.nocover` 标记，避免每次请求重跑 ffmpeg）
- **原子缓存**：扫描结果持久化为 `songs_cache.json`（原子写入 + schema 校验），启动秒级恢复
- **增量扫描**：新增歌曲无需全库重扫，`scan_new` 增量合并
- **流式转码**：`wav/flac/ogg/m4a/wma/aac` → `mp3` 实时转码播放，边转边播不占内存

### 🎤 语音控制（小爱同学）
- **双轨拦截引擎**：
  - **轨道 1**：对话轮询（0.2s 间隔）捕获小爱接收的指令
  - **轨道 2**：媒体状态高频轮询兜底（防止轨道 1 漏拦）
- **时间窗口防漏拦**：30s 时间窗内未处理的对话查询会被兜底处理
- **per-device 追踪**：`_last_own_play_at` 按设备记录本服务触发的播放，避免自拦截
- **预热防误拦**：服务重启后首轮只记录状态不触发拦截
- **指令类型**：播放歌单/歌曲、**按专辑/年代风格播放**、随机/单曲循环/列表循环/顺序模式、音量控制、上下一切歌、停止、**下载当前/指定歌曲**、创建闹钟

### 🔍 在线搜索 & 下载
- **双源搜索**：酷我音乐 + 网易云音乐，支持 `offset/limit` 分页与「加载更多」
- **歌手/专辑详情**：在线浏览歌手热门歌曲和专辑列表
- **下载队列**：SQLite 持久化任务队列，支持并发下载、失败重试、状态追踪
- **最佳音质**：默认优先下载 FLAC（可在配置中切换 mp3），自动回退
- **完整元数据**：自动下载封面图 + 歌词 + ID3 标签写入
- **文件名清理**：自动清理非法字符，防止路径越界
- **歌单同步**：支持网易云歌单自动同步（按间隔拉取并下载缺失歌曲）
- **cookie 配置**：网易云 cookie 支持，解锁 FLAC / Hi-Res 下载
- **重复歌曲检测**：按 歌名+歌手+时长 分组，给出保留建议，**不自动删除**

### ⏰ 定时 & 闹钟
- **睡眠定时**：N 分钟后自动停止播放（可淡出）
- **闹钟**：指定时间播放指定歌曲/歌单，支持重复周期、音量、渐入、一次性日期

### 🎛️ Web 管理界面
- **播放器**：当前歌曲、进度条、音量、播放模式（单曲/单曲循环/列表/列表循环/随机）
- **音乐库浏览**：歌曲列表 / 歌手视图 / 专辑视图，支持搜索筛选、重复歌曲视图
- **歌单管理**：创建/重命名/删除/编辑自定义歌单；**智能歌单**（规则实时选歌）
- **收藏**：歌曲 / 专辑 / 歌手三类收藏
- **在线搜索**：搜索 → 试听 → 下载，支持整专辑下载与分页加载更多
- **下载管理**：任务列表、状态统计、重试/删除/清空
- **设备管理**：扫码登录小米账号、勾选参与的设备
- **语音指令配置**：可视化编辑关键词、启用/禁用、新增自定义指令
- **歌单同步配置**：添加网易云歌单同步源
- **备份恢复**：一键导出/恢复 zip（配置 + 数据库 + 歌单），恢复前校验与自动备份
- **系统设置**：轮询间隔、调试日志、自动扫描间隔、事件 TTS 播报等

### 🔌 集成（可选）
- **Webhook / SSE / HA**：事件表 + HMAC 签名 Webhook + SSE 实时流，见 [docs/HA-INTEGRATION.md](docs/HA-INTEGRATION.md)
- **MQTT 双向（R6-C6）**：默认关闭；连接**内网 broker** 发布播放/闹钟/下载/事件状态，
  订阅 `musicnest/command/#` 执行 播放/暂停/切歌/音量/扫描/查询状态。
  `paho-mqtt` 是可选依赖，未安装时功能禁用并记一条 warning，不影响主功能。
- **多房间同步（R6-B9，实验，默认关闭）**：`multiroom_enabled=true` 后按分组（zone）同步
  play/pause/stop/seek/volume，每台设备独立播放队列/进度/音量/模式与拦截状态；
  关闭时保持单设备行为完全不变。真机同步时序需按 README 手工回归。

### 🔐 安全 & 健壮性
- **路径校验**：所有文件操作通过 `_is_safe_path` 校验，防路径遍历；多根目录仍逐项限制在
  `/music`、`MUSIC_PATH`（及已配置根）白名单内，不扩大允许目录
- **原子写入**：配置和缓存均使用 tmp + `os.replace` 原子替换
- **线程安全**：`RLock` 保护扫描器内部状态，`asyncio.Lock` 保护异步临界区
- **连接池管理**：httpx 客户端复用 + 关闭时统一释放
- **后台任务管理**：`_create_background_task` 统一异常回调，shutdown 时取消所有任务
- **token 自动刷新**：401 触发重新登录，刷新后通知所有 client 更新

---

## 🏗️ 架构总览

```
┌─────────────────────────────────────────────────────────────────┐
│                        Web 浏览器 (index.html)                  │
└────────────────────────────────┬────────────────────────────────┘
                                 │ HTTP API
┌────────────────────────────────▼────────────────────────────────┐
│                         FastAPI (main.py)                       │
│  ┌──────────┐  ┌──────────┐  ┌──────────┐  ┌──────────────┐    │
│  │ 播放控制 │  │ 音乐库   │  │ 下载队列 │  │  语音指令    │    │
│  │ /player  │  │ /music   │  │ /download│  │  /voice      │    │
│  └────┬─────┘  └────┬─────┘  └────┬─────┘  └──────┬───────┘    │
└───────┼─────────────┼─────────────┼────────────────┼───────────┘
        │             │             │                │
        ▼             ▼             ▼                ▼
┌───────────────┐ ┌───────────┐ ┌────────────┐ ┌────────────────┐
│ MinaHTTPClient│ │MusicScanner│ │  Worker    │ │ VoiceEngine    │
│ (MiOT/MiNA)   │ │ (ffprobe)  │ │ (下载线程) │ │ (指令匹配)     │
└───────┬───────┘ └─────┬─────┘ └─────┬──────┘ └────────────────┘
        │               │             │
        │         ┌─────▼─────┐  ┌────▼─────┐
        │         │  Scanner  │  │ Tracker  │
        │         │  缓存文件  │  │ (SQLite) │
        │         └───────────┘  └──────────┘
        ▼
┌─────────────────────────────────────────────────────────────────┐
│                小爱音箱 (MiNA / MiOT HTTP API)                   │
│   设备列表 / 播放 / 暂停 / 音量 / UBus 请求 / 媒体状态          │
└─────────────────────────────────────────────────────────────────┘
        ▲
        │ 双轨监控
┌───────┴───────────────────────────────────────────────────────┐
│  ConversationMonitor (0.2s 对话轮询)                          │
│  MediaWatcher        (0.2s 媒体状态高频轮询兜底)               │
└───────────────────────────────────────────────────────────────┘
```

### 双轨监控设计

- **轨道 1（ConversationMonitor）**：轮询小爱的对话记录，捕获"播放 XX"等指令
- **轨道 2（MediaWatcher）**：高频轮询媒体播放状态，检测到外部播放立即拦截
- **协同**：轨道 2 拦截后调用 `try_claim_query` 原子认领，通知轨道 1 避免重复处理
- **解耦**：两条轨道都只负责"检出 + 入队"，stop 与语音执行放在独立 worker，
  任一设备拦截（在线搜索最长 10s+）不会阻塞其它设备的状态轮询
- **保守判定**：设备未回报曲名/时长（部分机型 `status=1` 时 detail 尚未填充）时按"自己播放"处理，
  避免自己的播放被误杀；标题需近似相等（SequenceMatcher≥0.7），同名但时长明显不同判为原生
- **重启不重放**：对话游标落盘到 `/data/monitor_state.json`，容器重启不会重放最近 15s 的指令
- **开关成对**：关闭「对话监控」后不再自动拉起轨道 2（避免 monitor=None 时只 stop 不执行指令）

---

## 🚀 快速开始

### 1. 准备音乐库

将音乐按 `歌手/专辑/歌曲.mp3` 结构放到 NAS 某个目录，例如 `/volume1/music`。

### 2. 配置 docker-compose.yml

```yaml
services:
  musicnest:
    build: .                    # 首次构建/更新代码后重新构建镜像
    image: musicnest:latest
    container_name: musicnest
    restart: unless-stopped
    ports:
      - "58092:58092"
    volumes:
      - ./data:/data              # 配置/缓存/数据库/日志（持久化）
      - /volume1/music:/music     # 你的音乐库（需读写权限：支持删除歌曲/下载新歌）
    environment:
      - TZ=Asia/Shanghai
```

### 3. 构建并启动

```bash
docker compose up -d --build
```

镜像内置静态编译的 ffmpeg + ffprobe（约 70MB），无需额外安装。

### 4. 首次配置

1. 浏览器访问 `http://NAS_IP:58092`
2. 进入「设备管理」→ 使用**小米账号扫码登录**（获取 MiOT token）
3. 勾选要参与播放的小爱音箱
4. 进入「系统设置」→ 启用「对话监控」（媒体状态轮询自动启用，无需单独配置）
5. 对小爱说"**播放歌单**"或"**播放周杰伦的歌**"即可开始

---

## 🗣️ 语音指令

所有指令可在 Web 界面「语音指令」页可视化编辑（关键词、启用/禁用、自定义新增）。

| 指令类型 | 触发关键词示例 | 说明 |
|---------|---------------|------|
| `play_playlist` | 播放歌单 / 放歌单 | 播放自定义歌单 |
| `play_song` | 播放歌曲 / 放歌曲 / 我想听 / 播放 | 搜索本地库播放（含在线 fallback） |
| `set_play_mode` | 随机播放 / 单曲循环 / 列表循环 / 顺序播放 | 切换播放模式 |
| `set_volume` | 设置音量 / 大声一点 / 小声一点 | 绝对/相对音量调节（支持中文数字） |
| `next` | 下一首 / 切歌 / 换一首 | 下一曲 |
| `previous` | 上一首 / 上一曲 | 上一曲 |
| `stop` | 停止播放 / 别播了 / 关闭音乐 | 停止播放（"关机/关闭设备"已移出，避免误停音乐） |
| `download_current` | 下载当前歌曲 / 下载这首歌 | 下载当前播放歌曲（本地则跳过） |
| `download` | 下载歌曲 / 下载 XX 的 XX | 酷我搜索首个匹配并下载 |
| `create_alarm` | 设置闹钟 每天早上8点 | 创建定时闹钟（可指定歌曲） |

### 建议使用「小爱不识别的前缀」（第二轮 D 档）

小爱云端对「播放 XX」有内置意图，会在我们拦截前先回一句语气词甚至先起播 0~1s
云端音频。把关键词改成小爱不认识的固定前缀，可把这段残差压到接近 0：

- 推荐句式：**「私人电台，播放周杰伦」**、**「音乐盒，播放歌单 睡前」**、**「音乐盒，下一首」**
- 做法：Web「语音指令」页把 `play_song` / `play_playlist` 的关键词改成带前缀的整句
  （如 `私人电台播放`、`音乐盒播放`），或直接在对话里固定说这个前缀
- 代价：小爱可能回一句「没听懂」，且用户需要记住前缀；不启用时保持默认关键词即可

### 可选开关（默认关闭）

| 配置项 | 默认 | 作用 |
|---|---|---|
| `voice_feedback_enabled` | `false` | 查询/失败类指令用一句 ≤10 字 TTS 反馈 |
| `tts_duck_enabled` | `false` | 检测到小爱原生起播时先临时降音量，拦截完成后自动恢复 |
| `tts_duck_volume` | `15` | 上面的临时音量值（0-100） |
| `native_guard_mode` | `enforce` | 原生播放识别：`enforce` 指纹校验并拦截 / `shadow` 只告警不拦截 / `off` 关闭指纹校验，仍按 15s 自播窗口拦截（不是"完全关闭"） |

> 首次部署建议先跑 `shadow` 观察 1~3 天：`/data/debug.log` 过滤 `[MediaWatcher]`
> 可见「起播观测」与「指纹不一致」记录，确认无误杀后再切回 `enforce`。

### 下载指令说明

- **"下载当前歌曲"**：检测当前播放是否本地歌曲，非本地则用 `歌手 + 标题` 搜索酷我并下载（含封面+歌词+最佳音质）
- **"下载 周杰伦 青花瓷"**：argument 作为搜索词，酷我搜索首个匹配并下载
- 复用 worker 下载流程：FLAC 优先（可配置）+ 封面 + 歌词 + ID3 标签

---

## 🔌 API 一览

完整 70+ 端点，主要分组：

| 模块 | 端点示例 | 说明 |
|------|---------|------|
| 系统 | `GET /api/status` `GET /healthz` `GET /api/events` `GET /api/events/stream` `POST /api/events/test` `GET /api/config` `POST /api/config` | 服务状态/容器探活/事件表（支持 `type`/`since` 过滤）/SSE 实时流/Webhook 自测/配置读写 |
| 设备 | `GET /api/devices` `POST /api/devices/select` `POST /api/devices/alias` `POST /api/devices/test_play` `POST /api/devices/auth` | 设备列表/勾选/别名/试播/扫码登录（首次登录或换账号自动启用首台设备） |
| 音乐库 | `GET /api/music/songs` `GET /api/music/artists` `GET /api/music/albums` `POST /api/music/scan` `POST /api/music/scan/cancel` | 扫描/浏览本地音乐（`GET /api/music/scan` 只读返回进度） |
| 播放控制 | `POST /api/player/play` `POST /api/player/next` `POST /api/player/volume` `GET /api/player/state` | 播放/切歌/音量/状态（state 默认只返回当前索引附近 60 首，`playlist_limit=0` 只要状态） |
| 多房间 | `GET /api/multiroom/status` `POST /api/multiroom/groups` `POST /api/multiroom/play` `POST /api/multiroom/pause` `POST /api/multiroom/stop` `POST /api/multiroom/seek` `POST /api/multiroom/volume` | R6-B9：分组（zone）与组内同步播控（默认关闭；关闭时全部返回“未开启”） |
| 播放列表 | `POST /api/player/playlist` `GET /api/player/playlist` `GET /api/player/progress` `POST /api/player/seek` | 列表（`action=move_next` 去重移动，当前播放曲不会被移走）/完整队列/进度/拖动 |
| 流媒体 | `GET /api/music/play/{idx}` `GET /api/music/play/key/{key}` `GET /api/music/proxy/{hash}` `GET /api/music/cover/{idx}` | 流式播放（稳定 key 路由 O(1) 反查）/代理/封面（`no-cache` + mtime 失效） |
| 在线搜索 | `GET /api/search/online` `GET /api/search/providers` `GET /api/search/plugins` `GET /api/artist/{src}/{id}` `GET /api/album/{src}/{id}` | 酷我/网易云/插件音源搜索，返回 `errors`（`level=error/info`）与音源能力表；`providers` 含 `label/color/kind`，`plugins` 供设置页启停与健康展示 |
| 下载 | `POST /api/download/song` `POST /api/download/album` `GET /api/download/tasks` | 下载歌曲/专辑/任务管理（终态含 `skipped`/`upgraded`） |
| 歌单 | `GET /api/playlist` `POST /api/playlist` `POST /api/playlist/import` `GET /api/playlist/{id}/export.m3u` | 本地歌单 CRUD + M3U 导入/导出 |
| 歌单同步 | `GET /api/playlist-sync` `POST /api/playlist-sync` `POST /api/playlist-sync/{idx}/refresh` | 网易云歌单同步 |
| 定时 | `POST /api/timer/sleep` `POST /api/alarm` `DELETE /api/alarm` | 睡眠定时/闹钟 |
| 语音 | `GET /api/voice/commands` `POST /api/voice/test` `POST /api/voice/intent` `GET /api/voice/types` `GET /api/voice/misses` | 指令管理/试说/通用文本意图/类型枚举/未命中 |
| 历史 | `GET /api/music/history` `GET /api/music/history/top` | 播放时间线（含设备/来源）与榜单 |
| 监控 | `GET /api/monitor/status` `GET /api/monitor/messages` | 双轨监控状态 |
| 网易云 | `POST /api/netease/verify-cookie` `GET /api/sources/health` | Cookie 校验 / 音源健康度（实测成功才算可用） |

---

## ⚙️ 配置说明

配置文件持久化到 `/data/config.yaml`，支持 Web 界面修改或直接编辑。

### 关键配置项

```yaml
# 小米账号（扫码登录后自动填充）
miot_token: ""
miot_user_id: ""
miot_device_id: ""
miot_ssecurity: ""

# 音乐库
music_path: "/music"                # 主音乐根（下载落盘/磁盘统计以它为准）
music_paths: []                     # R6-B8: 多个音乐根，如 ["/music/A", "/music/B"]；
                                    # 非空时 music_path 自动同步为第一项，空=单根
auto_scan_interval: 0              # 自动扫描间隔（秒），0=禁用

# 监控
conversation_monitor_enabled: false  # 对话轮询开关（轨道1，Web 界面可切换）
media_watcher_enabled: true           # 媒体状态轮询（轨道2，默认启用，无独立 UI 开关）
media_watcher_interval: 0.2          # 轨道2 轮询间隔（秒）
poll_interval: 0.2                   # 轨道1 对话轮询间隔

# 下载
download:
  flac_priority: true               # 优先 FLAC

# 网易云
netease:
  cookie: ""                         # 解锁 FLAC / Hi-Res
  enabled: true

# 歌单同步
playlist_sync: []                    # [{source, id, name, enabled}]
playlist_sync_interval: 1800         # 同步间隔（秒）

# 设备勾选
device_selections: {}                # deviceID -> bool
device_aliases: {}                   # deviceID -> 本地别名（不写回 MiOT）

# 多房间同步（R6-B9，实验，默认关闭；关闭时单设备状态/接口/拦截/语音完全不变）
multiroom_enabled: false
multiroom_groups: []                 # [{id, name, devices:[deviceID]}]；只走 /api/multiroom/groups
multiroom_sync_interval: 5           # 多房间设备状态轮询间隔（秒，2-60）

# 歌词（R4-15）
online_lyrics_enabled: false         # 无 .lrc 时在线取歌词（默认关，命中后缓存到 /data/lyrics）

# 事件 Webhook（A9/C2，可选）
webhook_enabled: false
webhook_url: ""                      # 仅 http/https，禁止 link-local/云元数据/loopback
webhook_secret: ""                   # 配置后附带 X-MusicNest-Signature: sha256=<hmac>；
                                     # GET /api/config 与导出只回传 webhook_secret_set 标志
webhook_events: []                   # 事件白名单（空=全部）；如 play/download_start/device_offline/test
webhook_allow_loopback: false        # 默认拒绝 127.0.0.1/::1，确有本机接收端才打开

# 闹钟/睡眠定时（B1/B2）
sleep_fade_seconds: 10               # 睡眠定时到点淡出时长（0=直接停止）

# 事件 → 音箱 TTS 播报（R6-C4，默认关闭）
event_tts_enabled: false
event_tts_events: []                 # 白名单（空=全部）如 download/device_offline/cookie_invalid
event_tts_min_priority: normal       # low/normal/high；低于阈值不播报
event_tts_quiet_hours: ""            # 静音时段，如 "23:00-08:00"（支持跨午夜）
event_tts_target_device: ""          # 留空=当前播放/首个勾选设备
event_tts_cooldown: 20               # 两条播报最小间隔（秒）
event_tts_skip_when_playing: true    # 播放中跳过普通播报（high 可穿透）

# MQTT 双向（R6-C6，默认关闭；paho-mqtt 为可选依赖 mqtt extra）
# 只连内网 broker，不做公网暴露/鉴权体系；匿名控制面等于把 /api/player/* 的开权限搬到 MQTT
mqtt_enabled: false
mqtt_host: ""                        # 内网 broker，如 192.168.1.10
mqtt_port: 1883                      # TLS 时通常 8883
mqtt_tls: false
mqtt_topic_prefix: "musicnest"       # 发布 <prefix>/state、<prefix>/event[/<type>]
                                     # 订阅 <prefix>/command/#（JSON: {"action": "volume", "volume": 30}）
mqtt_username: ""
mqtt_password: ""                    # GET/导出只回传空值，不会清空已存密码

# 智能歌单（R6-B5，结构化数据，只走 /api/smart-playlists）
smart_playlists: []                  # [{id, name, rules:{artists,albums,formats,...}}]

# 插件音源（R5-A1/R6-A9，空=自动启用 app/search/plugins 下全部插件；
# 设置页「音源状态与插件启停」可勾选；只保留内置音源时写入 ["kuwo", "netease"]）
search_sources: []

# 调试日志
debug_logging: true                  # 输出到 /data/debug.log（20MB × 5 轮转）
```

### MQTT（可选，R6-C6）

`paho-mqtt` 不在默认依赖里：需要该功能时在镜像内安装（或自行构建时加装），未安装时
`mqtt_enabled: true` 也只会记一条 warning 并禁用，不影响扫描/播放/下载。

```bash
# Docker 部署（容器内安装；重建镜像后需重装，或自行在 Dockerfile 加 paho-mqtt）
docker exec -it musicnest pip install paho-mqtt
# 本地开发
pip install ".[mqtt]"
```

| 方向 | Topic | 说明 |
|---|---|---|
| 发布 | `<prefix>/state`（retain） | 播放状态、音量、模式、设备、闹钟数、音乐根、版本 |
| 发布 | `<prefix>/event` / `<prefix>/event/<type>` | 播放/音量/闹钟/下载/设备离线/错误等事件（与 `/api/events` 同源） |
| 订阅 | `<prefix>/command/#` | JSON 命令，执行结果回发 `<prefix>/command/result` |

命令示例（`action` 映射到现有内部函数，不复制业务逻辑）：

```json
{"action": "play", "song_index": 0}
{"action": "pause"}
{"action": "toggle"}
{"action": "next"}
{"action": "prev"}
{"action": "volume", "volume": 30}
{"action": "scan"}
{"action": "state"}
```

> 安全边界：MQTT 与 Web/HTTP 是同权限的另一种调用形式。**只连内网 broker**，
> 不要端口映射到公网、不要用公网 broker 转发；本项目不提供 MQTT 鉴权体系，
> broker 侧请自行开启账号/ACL 并限制局域网访问。

### 数据目录

```
/data
├── config.yaml           # 配置
├── songs_cache.json      # 音乐库缓存
├── downloads.db          # 下载任务 / 播放历史 / 收藏（SQLite，schema v4）
├── *.pre-restore-*       # 恢复备份前的自动快照（config/DB，人工回滚用）
├── debug.log             # 调试日志（20MB × 5 轮转）
├── lyrics/               # 在线歌词缓存（R4-15，命中才写入）
└── covers/               # 封面缓存
```

---

## 🛠️ 开发

### 项目结构

```
musicnest/
├── app/
│   ├── main.py              # FastAPI 装配/中间件/页面路由
│   ├── core.py              # 共享状态 + PlayState + 兼容导出层（R6-A10 拆分后 758 行）
│   ├── core_proxy.py        # 在线音频代理与下发 URL 白名单（SSRF 防御）
│   ├── core_tasks.py        # 后台任务管理 + 小爱原生播放压制器
│   ├── core_timers.py       # 睡眠定时（含淡出）与闹钟调度
│   ├── core_voice.py        # 语音指令解析、正则前置命中与消息分发
│   ├── core_voice_exec.py   # 语音执行层 handler（播放/传输/模式/音量/闹钟/下载）
│   ├── core_playback.py     # 设备起播下发、状态校验重试与状态解析
│   ├── core_lifecycle.py    # 生命周期：小米客户端、轨道1/2 启停、设备列表
│   ├── core_media.py        # 转码缓存与封面缓存
│   ├── core_files.py        # 路径校验、删除歌曲/目录与标签重写
│   ├── core_config.py       # 配置校验与脱敏
│   ├── core_utils.py        # 通用辅助（日志脱敏/曲库下标映射等）
│   ├── routers/             # 按域拆分的 API：player/library/download/voice/config
│   ├── events.py            # 事件表 + Webhook（签名/白名单/自测）+ SSE 广播
│   ├── notify.py            # 事件 → 音箱 TTS 播报（开关/优先级/静音时段/冷却）
│   ├── mqtt.py              # R6-C6: MQTT 双向（状态发布 + 命令订阅，可选依赖/默认关闭）
│   ├── config.py            # 线程安全配置管理器（原子写入）
│   ├── version.py           # 版本号（唯一真相源）
│   ├── music/
│   │   ├── scanner.py       # 音乐库扫描器（ffprobe + 缓存）
│   │   ├── smart_playlist.py# 智能歌单规则引擎（纯函数）
│   │   └── index.py
│   ├── miot/
│   │   ├── auth.py          # 小米账号认证（扫码登录）
│   │   ├── client.py        # MiOT/MiNA HTTP 客户端
│   │   ├── token_refresh.py # Token 自动刷新
│   │   └── hardware.py      # 设备型号判断
│   ├── engine/
│   │   ├── monitor.py       # 对话监控（轨道1）
│   │   ├── media_watcher.py # 媒体监控（轨道2）
│   │   ├── player.py        # 播放引擎
│   │   └── voice.py         # 语音指令匹配
│   ├── search/
│   │   ├── base.py          # SearchProvider ABC（含下载直链/歌词/歌单扩展接口）
│   │   ├── kuwo.py          # 酷我音乐
│   │   ├── netease.py       # 网易云音乐（网关三态健康度）
│   │   ├── plugin_manager.py# 插件音源加载 + 注册中心接入
│   │   └── plugins/         # 第三方音源插件（_template.py 为模板）
│   ├── download/
│   │   ├── worker.py        # 下载 worker（封面+歌词+ID3）
│   │   └── tracker.py       # SQLite 任务追踪
│   ├── templates/
│   │   └── index.html       # 单页前端（9 个视图 section，内联事件走 window.MN）
│   └── static/
│       ├── js/
│       │   ├── app.js       # 前端入口（模块装配 + init）
│       │   ├── bridge.js    # window.MN 内联事件桥接（键集合与拆分前一致）
│       │   ├── core/        # 基础设施：api / ui / events(SSE) / views(注册表)
│       │   └── views/       # 按页面与功能拆分的 ESM 视图模块
│       ├── vendor/          # Bootstrap CSS/JS/Icons + 字体（离线内置，无 CDN 依赖）
│       ├── musicnest-logo.svg
│       ├── musicnest-logo.png
│       └── vinyl.svg        # 默认封面
├── tests/                   # 离线测试（引擎探针/回归护栏，无需真机与外网）
├── Dockerfile               # 三阶段构建（ffmpeg + deps + 运行）
├── docker-compose.yml
└── pyproject.toml
```

### 本地开发

```bash
# 安装依赖
pip install -e .

# 启动开发服务器
uvicorn app.main:app --reload --port 58092

# 需要本地 ffmpeg + ffprobe
```

### 版本管理

- 版本号定义在 `app/version.py` 的 `__version__`
- `pyproject.toml` 通过 hatchling dynamic version 从该文件读取
- 前端通过 `/api/config` API 动态获取版本号
- 每次发版只需修改 `__version__` 并在版本历史注释中追加说明

---

## 📦 部署

### Docker（推荐）

```bash
docker compose up -d --build
```

三阶段构建：
1. **Stage 1**（alpine）：下载静态编译 ffmpeg + ffprobe（~70MB）
2. **Stage 2**（python:3.11-slim）：安装 pip 依赖（带层缓存）
3. **Stage 3**（python:3.11-slim）：最终运行镜像

最终镜像约 463MB（含 ffmpeg + Python + 依赖）。

Stage 1 的 ffmpeg 下载带自动重试（`curl --retry 3 --retry-all-errors`），网络抖动不会直接中断构建；
如需强制校验完整性，构建时传 `--build-arg FFMPEG_SHA256=<sha256>`（不传则跳过校验并打印 WARN）：

```bash
docker build --build-arg FFMPEG_SHA256=<sha256> -t musicnest:latest .
```

### CI 自动构建（GitHub Actions）

[.github/workflows/docker-build.yml](.github/workflows/docker-build.yml) 在每次改动后自动构建镜像，push / tag / PR 均会触发：

| 事件 | 范围 | 行为 |
|------|------|------|
| `push` | 任意分支 | 构建并推送镜像 |
| `push` | `v*` tag | 构建并推送镜像（沿用原有发版行为） |
| `pull_request` | 任意 PR | 只构建校验，不登录、不推送 |
| `workflow_dispatch` | Web 手动触发 | 按当前分支/标签的规则构建并推送 |

工作流先跑 `test` job（`pyflakes` 阻断未定义名称/语法错误 + `pytest` 全量离线探针），
通过后才进入 `build`；tag 发版额外构建 `linux/amd64,linux/arm64` 双架构（含 QEMU），
分支/PR 只构建 `linux/amd64` 以缩短反馈时间。

推送目标为 GitHub Container Registry：`ghcr.io/lendo527/musicnest`（owner 自动转小写）。
工作流使用仓库自带的 `GITHUB_TOKEN`，权限声明为 `contents: read` + `packages: write`，
并启用 `gha` 构建缓存（`cache-from/cache-to: type=gha`）加速重复构建。

镜像 tag 规则：

| 构建来源 | 生成 tag | 示例 |
|---------|---------|------|
| main 分支 | `latest` | `ghcr.io/lendo527/musicnest:latest` |
| 其他分支 | 分支名（`/` 转 `-`） | `feat/login` → `:feat-login` |
| `v*` tag | 版本号 + 主次版本 + `latest` | `v0.0.92` → `:0.0.92`、`:0.0`、`:latest` |
| 所有构建 | `sha-<短提交>` | `:sha-6d606a6` |

在 NAS 上直接使用 CI 产出的镜像（可替代本地构建）：

```bash
docker pull ghcr.io/lendo527/musicnest:latest
```

将 `docker-compose.yml` 中的 `build: .` 换成 `image: ghcr.io/lendo527/musicnest:latest` 即可，
多台设备无需各自编译；私有库镜像需先 `docker login ghcr.io`。

本地构建（与 CI 构建步骤一致，不推送）：

```bash
# 仅构建镜像
docker build -t musicnest:latest .

# 或构建并启动
docker compose up -d --build
```

### 升级

```bash
git pull
docker compose up -d --build
```

配置/缓存/数据库持久化在 `./data` 卷，升级不丢失。

---

## 🔧 故障排查

### 日志

- **应用日志**：`docker logs musicnest`
- **调试日志**：`./data/debug.log`（包含 DEBUG 级别全量日志）

### 常见问题

| 现象 | 排查 |
|------|------|
| 扫码登录失败 | 检查 `./data/debug.log` 中 `[Auth]` 相关日志 |
| 小爱不响应语音 | 确认「对话监控」已启用，设备已勾选（媒体状态轮询默认启用） |
| 下载失败 | 检查网易云 cookie 是否过期，酷我搜索是否可访问 |
| 播放卡顿 | 本地 flac 转码可能较慢，考虑预转 mp3 |
| 进度条不更新 | 检查 `/api/player/progress` 响应，UBus 可能未返回 media_data |
| 重复触发 | 确认 `_last_own_play_at` per-device 追踪生效，预热首轮不拦截 |
| 断外网页面样式/弹窗崩 | 第三轮起 Bootstrap 已内置到 `app/static/vendor/`，如仍异常请确认镜像包含该目录 |
| 手机端控件点不到 | 390px 下播放器改为"一层核心控制 + 更多面板"，音量/设备/定时/队列/歌词在「更多」里 |
| 点了播放没声音 | 设备页确认该音箱已启用；设置页用「自动检测」核对 `server_host`，并检查 `[Player]` 日志 |

---

## 🔧 第三轮修复说明（2026-12-15）

本轮合并三份复审报告（缺陷 N-1~N-18、拦截 R-1~R-20、体验 R3-01~R3-26），要点：

- **拦截链路**：设备曲目详情缺失不再误杀自己的播放；拦截执行移到独立 worker（多设备不互相阻塞）；
  在线播放先结束压制再下发并按 0.6s 状态校验补发；关闭对话监控后不再单独拉起轨道 2；
  stop 失败按 3 次退避重试；指纹判定改为近似相等；shadow 置 NATIVE 保持 0.2s 采样；
  冷却字典与设备列表定期裁剪；`last_error` 按设备记录。
- **队列与重启**：认领窗口不再因排队过期；多设备去重按说话时刻计时；对话游标落盘，重启不重放指令。
- **配置与接口**：`netease_cookie_set` 等派生字段可原样回传；歌单/闹钟/设备勾选/删除入参类型校验；
  睡眠定时非法 `mode` 明确报错；下载 canceled 成为可统计/可清空的终态，取消 loading 任务不再假成功；
  下载并发数修改后即时生效；播放键路由改为 O(1) 索引（不再 1 万首截断）；
  下载音质显式选择优先（`flac/320k/192k/128k`），`flac_priority` 只决定未指定时的默认值。
- **封面与静态资源**：修复拆分后默认封面 404；无封面打 `.nocover` 标记，避免每请求跑 ffmpeg。
- **前端体验**：Bootstrap 本地化；390px 播放器分层；首次登录自动启用首台设备并在 0 台时给出横幅；
  "下一首播放"插到当前播放之后；搜索空态与计数；收藏状态五视图一致；设置页分组 + sticky 保存；
  拦截诊断卡；健康度区分"未验证"；设备页全选与说明；歌词/音乐库头部移动端适配；
  在线搜索"已在库"；统一设备解析与批量播放；语音指令页可搜索并补全类型；下载时间线与搜索。

**本轮未做（超出个人内网自用边界或收益偏低）**：重复歌曲检测视图、全屏歌词、账号鉴权体系。
~~service worker/PWA 离线壳、在线歌词抓取~~ 已在第四轮补齐（见下文）。以上如需可单独立项。

> ⚠️ 全站仍无鉴权，仅限内网单用户使用，请勿将 58092 端口映射到公网。

---

## 🔧 第四轮汇总修复（2026-12-15）

本轮合并三份报告（缺陷 Q-1~Q-17、优化 R4-01~R4-15、可拓展 A1~A10/B/C），要点：

### 缺陷修复
- **语音/拦截**：认领窗口不再按消息时间过滤（排队 5 分钟后第 4 条指令不再丢失）；
  拦截队列满时回滚冷却并安排下一轮重试；seek 动作补 3s 超时；轨道2 轮询异常写入 `last_error`。
- **设备**：换账号/登出后复位"自动勾选"标记并清空旧勾选；勾选接口校验设备归属；
  设备刷新间隔改为每轮重读配置（保存即生效）；设备列表附加别名与最近在线时间。
- **封面/播放**：封面缓存以"源文件 mtime+size"签名失效，元数据/重下后不再返回旧图；
  `.nocover` 标记 7 天过期回收；`/api/player/state` 默认只返回当前索引附近 200 首；
  进度/状态接口加 2.5s 超时；切歌插入默认位置修正；`music_id` 拼 URL 前做编码；
  闹钟播放移出播放锁（不再阻塞状态接口 15s）。
- **配置/扫描**：`POST /api/config` 与 `/api/config/import` 共用热更新入口（导入配置立即生效）；
  扫描 `running` 改为排队计数（消除"假完成"窗口），支持取消并保留原索引；
  布尔值不再被当作整数写入 `volume/seek/minutes` 等参数。

### 体验优化
- **在线搜索**：单源并发竞速 + 8s 总预算 + 5 分钟关键词缓存 + 可取消；
  "全部音源"拆成两个请求，酷我先渲染、网易云超时不再拖住整体；失败原因明确
  （未配置 Cookie / 网关全不可用 / 超时），并显示在搜索结果上方。
- **健康度**：只有"最近 10 分钟实测成功"才算可用；全部失败显示 `0/N`，不再假绿灯。
- **搜索结果**：标题+歌手+专辑 才合并，同源只展示最佳版本，其余折叠"更多版本"；
  操作列加宽，试听固定 128K（单次最多透传 3MB）。
- **音质升级**：已存在文件按目标音质校验（128K→320K 会覆盖升级），
  新增 `skipped`/`upgraded` 终态与筛选/提示。
- **播放器/队列**：本机播放图标与进度以浏览器为准，时长修复小数显示；
  "下一首播放"改为去重移动（`action=move_next`）。
- **扫描**：`POST /api/music/scan`（GET 只读）、取消按钮、速度与剩余时间。
- **配置/设备/语音**：危险配置二次确认；设备试播 3 秒/停止/重命名；
  语音试说（dry-run）+ 最近未命中 + 一键加关键词。
- **下载/设置/歌词**：下载空态 CTA、危险操作收进下拉并确认；
  失败请求给出中文原因与"重试"条（GET/播放类幂等请求）；
  曲库行可直接查看歌词（可选在线获取并缓存）。
- **移动端**：曲库列表改为紧凑卡片（单封面 + 一行副信息，390px 一屏 ≥8 首）。

### 可拓展（本轮落地）
- **A6**：引擎探针入库——`tests/test_engine_voice.py`、`test_engine_monitor.py`、
  `test_engine_watcher.py`、`test_scan_progress.py`，共 50+ 用例，全部离线（无需真机/网络）。
- **A7/A10**：CI 新增 `test` job（pyflakes 阻断 undefined name + `pytest`），
  build 依赖 test；tag 发版构建 `linux/amd64,linux/arm64`（含 QEMU），分支/PR 只构建 amd64。
- **A1/A2**：`/api/search/online`、`/api/artist`、`/api/album` 统一走 Provider 注册中心，
  新增 `/api/search/providers` 能力表（音质档位/歌词/歌单/专辑/歌手/Cookie 依赖）。
- **A8**：`/healthz` 容器探活（Dockerfile 已加 `HEALTHCHECK`）；`/data/debug.log` 20MB × 5 轮转。
- **C1**：`POST /api/voice/intent` 通用文本意图接口（限 200 字、30 次/分钟，复用完整执行链）。
- **C2/A9**：进程内事件表 `GET /api/events` + 可选 Webhook（有界队列、3s 超时、最多重试 1 次、
  SSRF 校验），事件覆盖拦截/下载终态/未捕获异常。
- **A4**：`GET /api/voice/types` 类型注册表，前端下拉由后端驱动。
- **B2**：播放历史 schema v3（设备/来源/时长），新增时间线与 `/api/music/history/top` 榜单接口。
- **B4**：歌单 M3U 导入/导出（路径越界与缺失条目自动跳过）。
- **B6**：PWA 图标（192/512/maskable）+ `/sw.js` 离线壳（network-first，API 一律直连）。

### 本轮未做（需立项/真机回归，未硬做）
- **A5 语音执行链拆分**：属报告"第二迭代"，拆分后必须真机回归播放/音量/定时全链路，
  本轮已用 A6 测试锁定匹配层，执行链拆分留待有真机时单独做。
- **A1 完整版**：下载 URL/歌词解析仍未迁入 Provider（现有酷我/网易云分支涉及签名与真实源联调），
  本轮完成搜索/歌手/专辑接线；Worker 改写需真实音源回归后再做。
- **A3 配置三表合并**：需要一次性改配置/校验/脱敏三处并迁移，收益低于回归风险，未做。
- **B1/B3/B5、A11/A12、C4/C5**：涉及多用户账号、插件市场/沙箱、全量下载迁移等，超出个人内网边界。

### iOS 快捷指令示例（C6）

`快捷指令 → 获取 URL 内容`：`POST http://<NAS-IP>:58092/api/voice/intent`，
请求体 `{"text":"下一首"}`，返回 JSON 的 `data.result_text` 可直接朗读。Home Assistant 同理。

> ⚠️ 全站仍无鉴权，仅限内网单用户使用，请勿将 58092 端口映射到公网。

---

## 🔧 第五轮汇总修复（2026-12-15）

本轮合并缺陷报告 21 条、优化报告 17 条与可拓展报告"建议本版 13 条"。三份报告原文中的
"未做项"仍按个人内网自用边界保留，不做多用户/插件市场/公网鉴权。

### P0 / P1（优先修复）
- **封面全量失败（P0）**：封面提取的临时文件改为 `*.jpg.part` 并显式 `-f image2`。
  旧实现用 `*.part`，ffmpeg 无法从后缀推断 muxer，所有封面提取必然失败、且每个请求
  都会写一条 `.nocover` 把歌曲"毒化"为无封面。
- **旧 `.nocover` 清理（P0）**：缓存签名加版本前缀 `v2:`；启动时清理无版本前缀的
  `.meta`/`.nocover`，修复后升级即恢复出图，无需手动删缓存。
- **闹钟/切歌被自己停掉（P1）**：`_suppress_native` 块内的 `play` 改到
  `await suppressor.stop()` 之后执行（stop 幂等，`__aexit__` 不会重复发 stop）。
  涉及闹钟单曲/歌单/默认队列、语音本地/在线播放、`set_play_mode` 本地分支。
- **CI 卡死（P1）**：`set -o pipefail` + `pyflakes | tee` 把 63 条 unused import 当成
  失败，test job 永远红、build 永不执行。改为"先落盘、只阻断 undefined name/syntax
  error"，并清理全部 unused import/f-string/no-op global（本地 `pyflakes` 输出为 0 行）。

### 其余缺陷（R5-04 ~ R5-21）
- 设备自动勾选账号记录落盘（`_device_autoselect_user_id`），进程重启不再重复勾选；
  登出只清凭据，同账号重登保留多设备勾选，换账号才复位并裁剪旧设备。
- `move_next` 对"当前播放曲"直接返回 `moved=false`，不再把 `current_index` 移成 `null`。
- 插件 Provider 加载后写入 `app.search` 注册中心；启动期加载一次，`search_sources`
  可启停；插件目录为空只记一条 debug 日志。
- 搜索缓存只缓存成功结果，键带"Cookie 长度/启停"指纹；保存配置即清缓存。
- 队列面板不再被 60 首窗口覆盖（面板已加载完整队列且长度未变时只更新高亮）。
- `playlist_limit` 负数钳到 0、显式 0 只返回状态；`int` 参数统一拒绝 bool。
- `hidden`/`music_id` 拼 URL 前 `quote`；在线歌词整体 4s 预算，不再拖垮前端 8s 超时。
- M3U 导入把越界/不存在的行也计入 `skipped`。
- 进度轮询在 `stale` 时降到 2.5s，恢复后回到 500ms/8s。
- `/api/devices` 复用已取到的设备列表做自动勾选，不再二次拉取。
- 同一句话的两条回调按消息时间戳各认领一次，不再"第二条被当成已处理"。
- Webhook 默认拒绝 loopback（可 `webhook_allow_loopback` 显式放行），保留 link-local/
  云元数据拒绝。
- `/api/voice/test` 文本超 200 字返回错误，不再静默截断。

### 体验优化（17 条）
- **下载**：ID3 临时文件保留音频后缀并显式 muxer；ID3 失败不再阻断"已在库"终态；
  `skipped` 语义修正，终态统计新增"已升级/已跳过/已取消"三张卡片。
- **在线搜索**：音源失败给出可操作原因（未配 Cookie / 网关全不可用 / 超时），
  红色（不可用）与灰色（真 0 条）分色，并提供"改用酷我"；音质档位改由
  `/api/search/providers` 能力表驱动；网易云网关按健康度分波（首波≤3 个），
  单次搜索不再固定打 10 个网关。
- **健康度**：三态 `ok/stale/failed` 与 `last_probe_at`，仪表盘显示"N/M 可用 ·
  K 个未验证"，不再把"从未探测"当绿。
- **本机播放**：开启后播放/切歌不再要求设备在线，队列异步同步给后端；
  `next/prev/seek/pause` 都作用在浏览器音频。
- **移动端**：在线搜索结果隐藏专辑列、压缩封面/音质/操作列；音乐库统计两行紧凑显示；
  音质下拉固定宽度不再被压成省略号。
- **歌词**：偏移按歌曲持久化到 localStorage（最多 300 首），切歌/刷新后保持；
  在线歌词缓存上限 200 个文件（LRU 清理）。
- **错误提示**：后台轮询失败不计入"连续失败"，任一请求成功自动收起重试条；
  调用方主动取消不再打印 `console.error`。
- **试听**：`music_id` 同时接受 `228908` 与 `kuwo_228908`，非法字符明确拒绝；
  Range 头与实际发送字节自洽（206 重算 `content-range`，200 截断后不带 range）。
- **语音试说**：显示"命中但不可执行"原因（音量无法解析/未解析出时间/分钟数）；
  音量支持"静音/关掉/关闭/最大"映射。

### 可拓展（本版 13 条）
- **R5-A1 插件音源接注册中心**：插件 Provider 注册/注销幂等，`search_sources`
  启停即时生效，内置 kuwo/netease 不可被插件卸载。往 `app/search/plugins/` 放一个
  实现 `SearchProvider` 的 `.py` 文件即可出现在能力表与在线搜索中；在
  `search_sources` 里只列内置两源即可停用插件。
- **R5-A2/O13 能力表驱动前端**：音质下拉、`needs_cookie` 徽标来自
  `/api/search/providers`，接口失败回退内置 4 档。
- **R5-A8 + C2 事件面**：补齐 `play`/`download_start`/`device_offline`/`test` 事件；
  `GET /api/events?type=&since=`、`POST /api/events/test`、HMAC-SHA256 签名头
  `X-MusicNest-Signature`、事件白名单。
- **R5-A6 测试护栏**：新增 `tests/test_round5_regressions.py`（27 例），覆盖封面提取、
  压制块 play 顺序（AST + FakeMiotClient 调用序列）、认领去重、move_next、缓存失效、
  Webhook 安全、能力表契约、插件文件→注册中心→搜索→停用全链路等；
  `pytest` 共 85 例全通过。
- **R5-A3 Provider 扩展接口**：`SearchProvider` 新增 `get_download_url`/`get_lyrics`/
  `playlist_tracks` 默认实现，酷我/网易云已实现；下载器歌词获取改为优先走 Provider。
- **R5-A8/C3 SSE**：`GET /api/events/stream` 有界订阅队列 + keep-alive，断连清理。
- **R5-B1 闹钟升级**：支持 `playlist_id`、`volume`(0-100)、`fade_in`(0-300s)、
  一次性 `date`(YYYY-MM-DD)，触发后自动关闭。
- **R5-B2 睡眠定时**：`sleep_fade_seconds` 淡出后停止（0=直接停）。
- **R5-B4a 歌词**：偏移按歌曲记忆 + 在线缓存上限。
- **R5-A11/A12 CI**：test job 增加 `node --check`、覆盖率报告、清空 pyflakes；
  移除未使用的 `websocket-client` 依赖。
- **R5-C1 Home Assistant**：契约与示例见 [docs/HA-INTEGRATION.md](docs/HA-INTEGRATION.md)
  （rest_command / REST 传感器 / Webhook automation / 签名校验 / SSE）。

### Home Assistant / 自动化示例（C1/C2/C3）

```yaml
# configuration.yaml
rest_command:
  musicnest_next:
    url: "http://192.168.1.10:58092/api/voice/intent"
    method: POST
    content_type: "application/json"
    payload: '{"text":"下一首"}'
automation:
  - alias: "MusicNest 设备离线告警"
    trigger:
      - platform: webhook
        webhook_id: musicnest
        allowed_methods: [POST]
        local_only: true
    condition: "{{ trigger.json.event == 'device_offline' }}"
    action:
      - service: notify.notify
        data: {message: "小爱音箱离线: {{ trigger.json.device_id }}"}
```

Webhook 配置：`webhook_enabled: true`、`webhook_url`、可选 `webhook_secret`
（接收端用 HMAC-SHA256 校验 `X-MusicNest-Signature`）、`webhook_events` 白名单。
保存后在设置页点"发送测试"（或 `POST /api/events/test`）即可验证连通性。
需要免轮询实时事件时用 `GET /api/events/stream`（SSE）。

### 本轮手工验证步骤
1. `pytest -q tests`（85 passed）、`pyflakes app tests`（0 行）、
   `node --check app/static/js/app.js`。
2. 启动服务后 `GET /api/status`、`GET /api/player/state`、`GET /api/search/providers`、
   `GET /api/events?limit=5` 冒烟。
3. 播放一首带内嵌封面的歌 → 曲库/播放器出图；`/tmp/musicnest_cover` 无 `.nocover` 增长。
4. 设置闹钟 1 分钟后 → 到点起播后不会被立即停止；语音"下一首"连续两次各生效一次。
5. 断网/停酷我网关 → 搜索报"音源不可用（原因）"，恢复后同一关键词立即出结果（失败不缓存）。
6. 开启本机播放 → 关闭/离线音箱也能播放与切歌。

> ⚠️ 全站仍无鉴权，仅限内网单用户使用，请勿将 58092 端口映射到公网。

---

## 🔧 第六轮汇总修复（2026-12-15，v0.0.95）

第六轮（末轮）合并缺陷报告 13 条、优化报告 15 条与可拓展报告"本轮建议 5 条"。
只做个人内网自用边界内的修复，不引入多用户/鉴权/公网暴露。

### 缺陷修复（R6-01 ~ R6-05 必改项）

- **R6-01 内置音源初始化 + 同名覆盖护栏**（同时对应可拓展 A1）：
  - `app/search/__init__.py` 引入 `BUILTIN_PROVIDER_NAMES` 与内置实例身份表，
    `_ensure_init()` 由"注册表为空才初始化"改为"缺谁补谁"，插件先加载也不会丢内置两源；
    `get_provider()` 也会触发初始化（旧实现不初始化，插件路径下会拿不到内置源）。
  - `register_provider()` 用实例身份拒绝"插件用 `name="kuwo"` 覆盖内置实现"，
    `unregister_provider()` 只按实例身份保护内置名。
  - `PluginManager.load_plugin()` 只实例化**插件模块自身定义**的 Provider（避免 import
    进来的基类被重复实例化），并显式拒绝内置同名音源（不注册、不写 `_providers`）。
  - 启动顺序改为"先注册内置 → 再加载插件"，配置启停（`apply_enabled`）不会误删内置源。
- **R6-02 `webhook_secret` 脱敏**：加入 `_REDACTED_CONFIG_KEYS`，`GET /api/config` 只返回
  `webhook_secret_set`；`POST /api/config` 与 `/api/config/import` 收到空值/`******`
  视为"不修改"；导出文件不含派生标志，避免脱敏配置回传时把签名密钥清空。
- **R6-03 健康度全 stale 展示**：网关"从未探测"（全部 stale）时前端显示灰色
  `未验证 N 个`，不再误报红色 `0/N 可用`；`netease.enabled=false` 显示"已停用"；
  后端 `last_probe_at` 改取网关 `last_probe_at`（只看 `last_ok/last_fail` 会一直是空）。
- **R6-04/R6-13 状态接口默认窗口 60**：`GET /api/player/state` 未传参时与
  `PlayState.get_state_dict()` 对齐为 60 首（旧实现默认 200，2 万首队列轮询体量翻 3 倍）；
  显式 `?playlist_limit=200` 仍返回 200 首。
- **R6-05 测试护栏**：
  - AST 压制护栏扩展到 `_play_with_verify` / `_play_online_song` / `_play_song_list_on_device`，
    且 stop 只认 `suppressor.stop`（其它对象的 `.stop` 不再"放行"）；
  - 插件端到端用例改用 `tmp_path` + 独立 `PluginManager`，不再往仓库写插件文件；
  - 封面用例缺 ffmpeg/libmp3lame 由 `skip` 改为 `pytest.fail`，CI 增加 ffmpeg 安装步骤。
- **R6-06 本机播放状态回写**：新增 `POST /api/player/local-state`，前端本机播放/切歌/暂停时
  上报 `song_index/is_playing/volume`，后端按 `_idx`/`filepath` 定位并回写
  `current_index/is_playing/duration/volume`；轮询不再把封面与高亮清空。
- R6-07 ~ R6-13（需要真机/大改的项）按报告结论本轮不做，保持现状并在下一版单独立项。

### 体验优化（P1 4 条 + 顺手项）

- **移动端搜索结果紧凑（≤110px/条）**：`mn-search-table` 在 ≤576px 改为 flex 紧凑卡：
  封面 30px + 标题一行，歌手/音源/音质/操作并排第二行，不再每个字段各占一行。
- **曲库首屏**：设备启用横幅只在仪表盘显示；移动端扫描统计卡压成一行 chip
  （统计 + 扫描按钮），头部间距收紧，390px 宽一屏多出 1~2 行歌曲。
- **酷我歌词 `[0.0]` 归一化**：新增 `format_lrc_timestamp()`，酷我 H5 接口的纯秒数
  统一写成 `[mm:ss.xx]`；`parse_lrc()` 也兼容纯秒数标签（旧实况下整首歌词会被丢弃）。
  下载器回退路径同步修改。
- **本机播放音量**：音量条在本机播放时直接写 `audio.volume`（并持久化
  `musicnest_localVolume`），同时回写后端状态；刷新/重开浏览器音量不丢。
- 顺手项：搜索失败原因脱敏（去 URL/换行，≤40 字，前端最多两行 + title）；
  `netease.enabled=false` 时聚合搜索跳过该源、显式请求给出"已停用"、能力表返回
  `enabled` 供下拉标注"已停用"并禁用；Webhook 投递可观测性见下。

### 可拓展（本轮 5 条 + 第二迭代评估）

- **A1 内置 Provider 初始化 + 同名护栏**：见 R6-01。
- **A2 语音执行层 FakeMiot 测试**：新增 `tests/test_voice_exec.py`（8 条：next/previous/
  stop/set_volume 绝对与 +10/查询当前歌/睡眠定时/未知指令类型兜底）。
- **A3 Provider 调用点迁移（前 5 组）**：下载 worker（插件源走
  `get_download_url`）、歌单同步 worker、歌单添加/手动刷新、整张专辑下载、
  试听解析（未知音源走 `get_download_url`）统一走 Provider 扩展接口；
  内置 kuwo/netease 保留原有音质降级逻辑，避免行为回退。
- **B1 闹钟高级字段前端**：新增歌单下拉（`/api/playlist`）、音量、渐入秒数、
  一次性日期输入，列表展示高级字段；后端校验（0-100/0-300/YYYY-MM-DD/歌单存在）此前已就绪。
- **A4 配置键一致性测试**：AST 扫描 `config.get("...")` 字面量，必须存在于
  `DEFAULT_CONFIG`（历史/派生键白名单外）；并校验 `GET /api/config` 的派生字段
  可原样 POST 回去。
- **第二迭代（评估后落地/未做）**：
  - 落地：A12（CI 增加 `--cov-fail-under=30` 与关键路由契约用例）、
    C3（`app/events.py` 记录 `queued/delivered/failed/dropped/last_error/last_delivery_at`，
    新增 `GET /api/events/status`）。
  - 未做：A5（`load_all()` 已是幂等 + `_loaded` 缓存，移除会破坏设置页即时启停，不改）、
    C1（前端 EventSource 实时事件：现有 5s 轮询 + SSE 接口并存，改造收益低且需真机联调）、
    B2（静音淡出/duck 仲裁：需要真机验证音量曲线与 TTS 抢占，避免把闹钟淡出做成哑音）。
  - 后续：以上 A5/C1/B2 已在第七轮第一批（v0.0.96）以"收敛加载 / 前端 SSE / 逻辑级仲裁"落地。

### 本轮手工验证步骤

1. `pytest -q tests`（114 passed）、`pyflakes app tests`（0 行）、
   `node --check app/static/js/app.js`。
2. 启动服务后冒烟：`GET /api/status`、`GET /api/player/state`（默认 60 首）、
   `GET /api/search/providers`（含 `enabled`）、`GET /api/config`（`webhook_secret` 为空、
   有 `webhook_secret_set`）、`GET /api/sources/health`、`GET /api/events/status`。
3. 插件场景：插件目录放一个 `name="kuwo"` 的插件 → 日志出现"拒绝覆盖内置音源"，
   `/api/search/providers` 仍只有内置 kuwo/netease；插件用自有 name 时可搜索/下载/歌单同步。
4. 设置页保存空 `webhook_secret` → 原密钥仍在（`/api/events/test` 仍带签名）。
5. 手机宽度（≤576px）：在线搜索结果单条 ≤110px、曲库一屏 ≥7 首；扫描卡只占一行。
6. 开启本机播放 → 音量条生效且刷新后保持；暂停/切歌后状态页封面与高亮不被清空。
7. 酷我歌曲下载后 `.lrc` 首行为 `[00:00.00]`，播放页歌词能滚动。

> 说明：本版仍无鉴权，仅限内网单用户使用；所有新增接口不改变该安全边界。

---

## 🔧 第七轮第一批（2026-12-16，v0.0.96）

按第六轮三份报告的遗留项，落地 7 个缺陷 + 7 个优化 + 3 个第二迭代项，共 17 项。
仍保持"个人内网自用"边界：不引入鉴权/多用户/公网暴露，`search_sources` 与插件
启停语义不变（设置页保存后仍即时生效）。

### 缺陷（R6-07 ~ R6-13）

- **R6-07 当前播放曲"下一首播放"文案**：前端优先使用后端 `msg`（当前曲会提示
  "当前播放歌曲无需移动"），并把该行按钮置灰，不再出现"提示已加入但队列没变"。
- **R6-08 闹钟参数严格化**：`POST /api/alarm` 的 `hour/minute` 改为 `type(...) is int`，
  浮点 `7.9`、字符串 `"7"`、布尔值一律返回"必须是整数"，不再静默截断。
- **R6-09 播放队列元素类型**：`/api/player/playlist` 的 `set/insert/move_next` 统一过滤
  非 dict 元素；`current_song()` 与非窗口 `state.playlist` 也只返回对象，`state.song`
  不再可能变成字符串（避免前端"未知歌曲"与设备播放 `AttributeError`）。
- **R6-10 SSE 首帧/心跳**：订阅后立即 `yield ": connected"`，keep-alive 25s → **10s**，
  反向代理/HA REST 传感器不再把"首事件前 0 字节"判为空响应。
- **R6-11 Service Worker 指纹**：`/sw.js` 的 `CACHE_NAME` 注入 `__version__`
  （`musicnest-shell-0.0.96`），发版即换名，`activate` 会清掉旧 shell。
- **R6-12 `search_sources` 边界**：
  - `load_all()` 区分"内置音源名（kuwo/netease）"与"插件文件名"，
    按 README 写 `["kuwo","netease"]` 不再打"插件不在可用列表"WARNING；
  - `discover()` 缓存签名纳入目录 mtime、文件数与文件 mtime，插件目录变化即失效；
  - `apply_enabled()` 同时回收"插件文件已被删除"的 Provider，无需重启。
- **R6-13 测试隔离与契约**：`tests/conftest.py` 成为唯一临时路径来源（不再 `setdefault`，
  且 session 级 fixture 发现其它测试覆盖即失败）；新增路由契约断言（119 个 path+method）。

### 优化（R6-05、R6-09、R6-10、R6-11、R6-12、R6-14、R6-15）

- **R6-05 本机播放状态回写**：`/api/player/state` 增加 `source`（`device`/`local`），
  本机播放时回写 `current_index/is_playing/volume`；前端本机播放中忽略
  `source!=local` 的设备旧状态（避免封面/歌名跳变），关闭本机播放回到 `device`。
  仪表盘、HA、多端因此看到同一首歌。
- **R6-09 FLAC 30 秒试听**：`/api/music/preview` 对 FLAC 源改为"拉前 12MB → ffmpeg
  转 30 秒 128K MP3 并按 URL 缓存"，返回 `audio/mpeg`，长度/`Range` 自洽；
  128K/320K MP3 行为不变；转码失败自动回退原有截断代理；`.part` 文件不残留。
- **R6-10 语音音量短语**：新增"静音/静音模式/别出声/关闭音量"映射 0；
  "音量调大/调小、大点声/小点声、增大/减小"走 `up/down`；`音量调到150`
  试说提示"将限制为 100"，执行结果说明实际生效音量（不再静默 clamp）。
- **R6-11 错误条保留**：只有"同 URL 前缀请求成功"或后台轮询恢复才清除；
  用户操作失败条保留 30s 或手动关闭/重试；后台轮询首次抖动不弹条，连续 2 次才提示；
  服务恢复用轻量 toast 代替清掉用户错误条。
- **R6-12 按 `music_id` 下载**：有 ID 就以 ID 为准，ID 查询失败只按 ID 在搜索结果里兜底，
  不再接受"标题恰好相同"的其它歌曲；酷我 ID 接口返回 301/字段变化时按 `data` 解析；
  失败明确提示"歌曲 ID 解析失败，可稍后重试"，不会下载错误歌曲。
- **R6-14 歌词偏移**：键改为"相对音乐库路径|文件大小"，写入时先 delete 再赋值（真 LRU），
  超 300 条按最近使用淘汰；同文件大小唯一命中时改名后仍可恢复偏移；旧绝对路径键自动迁移。
- **R6-15 仪表盘下载统计**：卡片改为"新增完成"，下方补一行
  "另：已跳过 X · 已升级 Y · 已取消 Z"，与下载管理页 7 项口径可对账。

### 第二迭代（R6-A5、R6-C1、R6-B2）

- **R6-A5 插件加载收敛**：`get_all_providers()` 内部调用 `plugin_manager.ensure_loaded()`
  （幂等），删除 `routers/download.py` 中 4 处每请求 `load_all()`；启动期
  `ensure_plugins_loaded()` 与配置变更 `apply_enabled()` 仍是仅有的两条加载路径，
  设置页即时启停与 A1 的内置 Provider 初始化不受影响。
- **R6-C1 前端消费 SSE**：`initEventStream()` 订阅 `/api/events/stream`，
  下载完成/失败、设备离线即时 toast 并刷新对应列表；连续 3 次断线后关闭，
  保留现有 3~5s 轮询兜底。
- **R6-B2 睡眠淡出与 duck 仲裁**：`_sleep_fade_out_and_stop()` 期间置
  `_sleep_fade_active`，MediaWatcher 的 `_duck_volume`/`_restore_volume_later`
  检测到淡出中直接跳过，避免把音量抬回去打断淡出；duck 仍由
  `tts_duck_enabled/tts_duck_volume` 开关控制。无真机，本项为**逻辑级 + 单测**。

### 本版手工验证步骤

1. `pytest -q tests --cov=app --cov-fail-under=30`（136 passed，覆盖率 34%）、
   `pyflakes app tests`（0 行）、`node --check app/static/js/app.js`。
2. 启动服务冒烟：`/api/status`、`/api/player/state`（含 `source`）、
   `/api/player/local-state`、`/api/search/providers`、`/api/events/stream`
   （首包 `: connected`）、`/sw.js`（缓存名含版本）、`/api/alarm`（浮点 hour → code 1）。
3. 语音试说：`静音`、`关闭音量`、`音量调大`、`音量调小`、`音量调到150`
   → `executable:true`，150 带"限制为 100"提示；真机执行音量为实际值。
4. FLAC-only 曲目试听 ≥30 秒；MP3 试听行为不变；试听停止后无 `.part` 残留。
5. 队列面板对当前曲点"下一首播放" → 提示"当前播放歌曲无需移动"且按钮置灰。
6. 本机播放时另一标签页看到同一首歌；有设备时标题/封面不再跳变；关闭本机播放回设备模式。

> 真机/外网无法验证的项：FLAC 实际出声、语音音量真机生效、duck 音量曲线、
> 小爱设备离线事件均为**逻辑级**验证（假对象/单测），需在真实设备上回归。

---

## 🔧 第七轮第二批 A（2026-12-16，v0.0.97）

按第六轮审阅报告的 5 条"下版架构 / Provider / DB"项落地，均为"行为不变的结构收敛 +
测试护栏"。仍保持个人内网自用边界：不引入鉴权/多用户/公网暴露，不做 2B 的功能项（B/C 类）。

### 架构与工程（R6-A6/A7/A8）

- **R6-A6 语音执行链 handler 注册表**：`_on_voice_message` 从 785 行 if/elif 拆为
  两组注册表——正则前置指令 `_VOICE_REGEX_HANDLERS`（定时/闹钟/查询/seek/按歌手）与
  引擎指令 `_VOICE_EXEC_HANDLERS`（play/transport/mode/volume/alarm/download）。
  新增指令只需实现 handler + 注册一行；去重、认领、异常兜底与结果收尾逻辑不变，
  `play_song` 的"自行 mark 后提前 return"语义用 `None` 返回值保留。
  测试：保留 `tests/test_voice_exec.py` 原 8 条，新增 14 条各 handler 用例与
  "类型必须落在注册表"护栏；沙箱无真机，设备调用均为假对象逻辑级断言。
- **R6-A7 配置 CONFIG_SCHEMA 合并**：`app/config.py` 新增 `CONFIG_SCHEMA`，
  `DEFAULT_CONFIG`、脱敏/禁写/忽略 3 个 key 元组、数值范围/枚举/特殊校验全部由它派生；
  `webhook_url` 校验与 `download.naming_preset` 枚举从 `core.py` 硬编码搬进 schema
  （嵌套枚举现在也统一校验；R6-A10 后校验代码位于 `app/core_config.py`）。热更新、脱敏、
  未知键拒绝、Cookie/secret 哨兵语义不变。
  测试：新增 `tests/test_config_schema.py` 15 条（派生一致性、未知键、类型、范围、枚举、
  脱敏、嵌套合并、热更新入口）。
- **R6-A8 搜索聚合收敛**：删除 `aggregate.py` 中无调用方的 `aggregate_search` 及其
  专属 `_safe_kuwo_list_search` / `_safe_netease_list_search` 与多余 import；
  `aggregate_search_by_keyword`（语音兜底）与 Provider 搜索/下载/歌词行为不变。
  三套聚合策略（语音/下载页/前端）的参数化收敛不在本批范围。

### Provider 运维面（R6-A9）

- `SearchProvider` 新增 `label` / `color` / `health()` / `close()` 默认实现
  （插件不实现时 label=name、color=secondary、health=unknown、close=no-op）；
  酷我/网易云覆盖展示名、徽标色与真实健康度（复用 10 分钟窗口/网关三态）。
- `GET /api/search/providers` 增加 `label/color/kind`；新增 `GET /api/search/plugins`
  返回插件发现、启停状态与每个音源的健康位；`GET /api/sources/health` 增加
  `providers` 映射（内置/插件统一）。
- 设置页「音源」组新增「音源状态与插件启停」：展示各音源健康、可勾选插件文件
  （`search_sources`，保存即时生效），并新增网易云音源启停开关；前端来源标签/徽标
  改为能力表驱动，插件名不再截断。
- 生命周期：插件停用/文件删除/手动卸载时调用 `close()`；应用关闭时
  `plugin_manager.aclose_all()` 释放插件客户端。A1 的内置初始化与插件同名护栏不变。
- 测试：`tests/test_provider_ops.py` 9 条（元数据、默认值、能力表、插件视图、
  健康位、停用 close、aclose_all、设置页入口契约）。

### DB 迁移护栏（R6-A13）

- 新增 `tests/test_db_migration.py` 6 条：全新库 0→3；v1 旧库（无下载进度/无历史设备列）
  升级到 v3 且旧数据保留；v2 旧库升级保留进度值；二次迁移幂等；播放历史
  `device/source/duration` 与下载进度真实读写。迁移逻辑本身未改。

### 本版手工验证步骤

1. `pytest -q tests --cov=app --cov-fail-under=30`（180 passed，覆盖率 39%）、
   `pyflakes app tests`（0 行）、`node --check app/static/js/app.js`。
2. 启动服务冒烟：`/api/status`、`/api/search/providers`（含 label/color/kind）、
   `/api/search/plugins`、`/api/sources/health`（含 providers）、`/api/config`
   （GET 脱敏、POST 未知键 400）。
3. 设置页：音源组能看到酷我/网易云健康与插件勾选；取消全部插件后保存 →
   `/api/search/providers` 只剩内置两源；重新勾选后即时恢复。
4. 语音回归（真机）：播放/下一首/上一首/停止/音量/定时/取消定时/按歌手/查询各一条；
   沙箱以 `tests/test_voice_exec.py` 22 条逻辑级用例替代。
5. 数据库：用旧版 `downloads.db` 升级启动，历史/下载进度仍在（或本地跑
   `tests/test_db_migration.py`）。

> 真机/外网无法验证：语音各 handler 的实际出声、插件 `close()` 对真实客户端的释放、
> 网易云网关健康位均为**逻辑级**验证，需在真实设备/音源环境回归。

---

## 🧩 第七轮第二批 B（2026-12-16，v0.0.98）

按第六轮报告的 8 条"下版功能 / 集成"项落地。边界不变：个人内网自用、无鉴权、
不引入公网暴露；C7 语音音源插件接口、C8 多房间不在本批范围。

### 功能（R6-B3/B4/B5/B6/B7）

- **R6-B3 在线搜索分页**：`/api/search/online` 新增 `offset` 与 `has_more`
  （单页上限 50、单源最多翻到前 100 条，靠"多取一条再切片"实现，Provider 接口不变）；
  下载页结果卡片底部新增「加载更多」，按音源翻页追加。
- **R6-B4 重复歌曲视图**：`/api/music/duplicates` 按 歌名+歌手+时长（默认 ±2s）
  聚类，按"无损优先 → 体积优先"给出建议保留项；只读接口，**不自动删除**，
  页面上的删除按钮只删单个文件。音乐库快捷标签新增「重复歌曲」。
- **R6-B5 收藏扩展 + 智能歌单**：新增 `favorite_entity` 表（schema v4）与
  `/api/music/favorites/entities`、`/api/music/favorite/entity`，专辑卡片/歌手
  卡片可直接收藏；新增规则引擎 `app/music/smart_playlist.py` 与
  `/api/smart-playlists`（增删改查 + 实时解析选歌），支持歌手/专辑/格式/时长/
  收藏/入库天数/最近听过/排序/上限等条件。
- **R6-B6 备份 / 恢复**：`GET /api/backup/export` 导出 zip（manifest + 完整配置 +
  sqlite 在线备份）；`POST /api/backup/import` 恢复前校验 zip 成员白名单、
  manifest 格式版本、主版本与 DB schema 兼容性，暂停下载派发后覆盖数据库并自动
  迁移旧 schema，覆盖前在 `/data` 留 `*.pre-restore-*` 备份。
- **R6-B7 语音按专辑 / 年代风格**：新增 `play_album`、`play_style` 两个 probe 并
  注册进 A6 的 `_VOICE_REGEX_HANDLERS`（排在 `play_artist` 之前，避免
  「播放80年代的歌」被识别成歌手）。专辑名必须真实存在于曲库才命中；年代/风格
  依赖标题/专辑中的年份文本推断（曲库无 genre/year tag 时的已知限制）。

### 事件与集成（R6-C2/C4/C5）

- **R6-C2 事件面补全**：新增 `alarm_trigger`、`volume_change`（语音/接口/设备
  API 三处）、`cookie_invalid`（Cookie 校验失败）、`transcode_failed`、
  `tts_failed`、`backup_restore`；`download` 事件补 `title/artist`，可直接做播报。
- **R6-C4 事件 → 音箱 TTS**：新增 `app/notify.py`（独立 worker + 有界队列，
  emit 不阻塞）：开关默认关闭，支持事件白名单、最低优先级、静音时段（可跨午夜）、
  播放中跳过普通播报、冷却时间；播报失败发 `tts_failed` 且不会反向触发播报。
  无真机环境为逻辑级验证（模板/优先级/静音时段/播放中均为纯函数用例）。
- **R6-C5 HA 模板扩展**：`docs/HA-INTEGRATION.md` 新增闹钟列表/下一个闹钟、
  下载统计、音量实体，闹钟触发/音量同步/下载完成的自动化示例，以及事件 TTS
  配置说明与新的边界说明。

### 本版手工验证步骤

1. `pytest -q tests`（196 passed）、`pyflakes app tests`（0 行）、
   `node --check app/static/js/app.js`。
2. 接口冒烟：`/api/music/duplicates`、`/api/smart-playlists`、
   `/api/music/favorites/entities`、`/api/backup/export`（zip 成员三件）、
   `/api/backup/import`（正常恢复 / 高版本拒绝 / 非法成员拒绝）。
3. 下载页搜索任一关键词 → 滚动到底点「加载更多」，结果追加且页码递增；换关键词
   后分页归零。
4. 音乐库：收藏一张专辑/一个歌手 → 刷新后爱心保持；「重复歌曲」视图能看到
   分组与"建议保留"标记，删除按钮需逐条确认。
5. 设置页：打开事件播报、设 `23:00-08:00` 静音时段并保存 → 配置持久化；
   导出备份后再恢复，歌单/配置/下载记录回到备份时点。
6. 语音（真机）：`播放专辑 叶惠美`、`播放周杰伦的叶惠美`、`播放80年代的歌`、
   `来点摇滚`；沙箱以 `tests/test_round7_batch2b.py` 16 条逻辑级用例替代。

> 真机/外网无法验证：TTS 实际出声、按年代/风格的真实命中率（取决于标签质量）、
> 恢复后是否需要重启（页面提示"建议重启"）。

---

## 🧱 第七轮第三批 A（2026-12-16，v0.0.99）

按第六轮报告的 **R6-A10（`core.py` 拆分，立项级）** 单独落地：**纯物理搬迁、行为不变**，
不改任何业务规则、不新增/删除接口、不动播放状态机逻辑。

### R6-A10 `core.py` 按职责拆分（4421 → 758 行）

`app/core.py` 原先同时承载状态、播放、语音、定时、生命周期与文件/媒体缓存。本次按职责
拆为 11 个模块，`core.py` 只保留共享状态、`PlayMode`/`PlayState`（含播放状态持久化）、
显式 re-export 兼容层与两张语音 handler 注册表：

| 模块 | 职责 |
|---|---|
| `app/core_proxy.py` | 在线音频代理、代理域名白名单、下发 URL 白名单（SSRF 纵深防御） |
| `app/core_tasks.py` | 后台任务管理（异常记录）与小爱原生播放压制器 `_NativeSuppressor` |
| `app/core_timers.py` | 睡眠定时（duration / 播完这首 / 播完专辑 + 淡出）与闹钟调度 |
| `app/core_voice.py` | 指令表初始化、中文数字/音量解析、正则前置 probe、`_on_voice_message` 分发、多设备去重、智能恢复 |
| `app/core_voice_exec.py` | 执行层 handler（play/transport/mode/volume/alarm/download）、在线起播、元数据补全 |
| `app/core_playback.py` | `_play_on_device` / `_play_with_verify` / UBus 状态解析 / 播放键 |
| `app/core_lifecycle.py` | `lifespan`、小米客户端初始化、轨道1/轨道2 启停、设备列表与后台循环 |
| `app/core_media.py` | 转码缓存（ffmpeg）与封面缓存/默认封面 |
| `app/core_files.py` | 路径校验、删歌/删目录、标签重写 |
| `app/core_config.py` | 配置脱敏/类型/范围/枚举校验、`music_path` 边界、语音指令校验 |
| `app/core_utils.py` | 日志脱敏、曲库下标映射、token 状态、歌单定位 |

### 可重绑定全局语义保持不变（关键约束）

- 拆分模块统一通过 `from app import core as _core` + `_core.<name>` **晚绑定**访问 core
  提供的符号（函数/常量/可变全局），因此 `core.monitor = None`、`core.miot_client = fake`、
  `core._sleep_timer_task = task`、`monkeypatch.setattr(core, "_play_on_device", ...)`
  与拆分前完全一致（这是测试与配置热更新依赖的语义）。
- 模块级状态（`monitor`/`media_watcher`/`miot_client`/`scanner`/`voice_engine`/`play_state`/
  `_sleep_timer_*`/`_alarm_tasks`/`_device_list_cache` 等）仍只在 `core.py` 定义一次，
  拆分模块的写入统一落到 `_core.X`，不会出现"两份状态"。
- `app/routers/*`、`app/main.py` 的 `from app.core import ...` 一行未改，兼容层显式
  re-export 全部符号（`core.__all__` 同步补全）。

### 新增护栏

- `tests/test_core_split.py`（8 条）：`core.__all__` 全部可解析、`app/**.py` 里从
  `app.core` 导入的名字都存在、re-export 是同一对象（非包装）、`core.py` 行数上限、
  `core.X` 重绑定对拆分模块可见（`miot_client` / `_create_background_task` /
  `_sleep_timer_task`）；以及路由表快照比对。
- `tests/routes_snapshot.json` + 路由契约用例：`path + methods + operationId` 与拆分前
  **129 条逐条一致**（拆分前基线生成，新增路由需同步更新快照）。
- 既有源码级护栏（压制块顺序、`within_sec=0` 认领）改为扫描全部 `app/core*.py`，
  拆分后护栏不缩水。

### 本版手工验证步骤

1. `pytest -q tests`（204 passed）、`pyflakes app tests`（0 行）、
   `node --check app/static/js/app.js`。
2. `pytest -q tests --cov=app --cov-fail-under=30`（CI 同口径）。
3. 接口冒烟：`/healthz`、`/api/status`、`/api/config`、`/api/player/state`、
   `/api/music/songs`、`/api/search/providers`、`/api/alarm`、`/api/voice/types`。
4. 路由表 diff：拆分前后 `path + methods + name` 均为 129 条且逐条相同。
5. 真机（需设备）：`播放/下一首/上一首/音量/定时停止/闹钟` 各一次，确认与 v0.0.98 一致。

> 沙箱无小爱音箱、无小米账号、无法访问酷我/网易云 CDN：真机出声与音源联调需在设备侧回归；
> 本次为纯搬迁，AST 级逐语句比对 212 条顶层语句（归一化 `_core.X` → `X`）完全一致。

---

## 🧱 第七轮第三批 B（2026-12-16，v0.1.0）

按第六轮报告的 **R6-A11（前端视图注册表 / 拆模块，立项级）** 落地：把
`app/static/js/app.js`（6406 行）按视图/功能拆成原生 ESM 模块，**不引入构建链**，
`index.html` 的内联事件继续只认 `window.MN`，业务行为与接口契约不变。

### 模块划分（16 个模块 + 入口）

| 模块 | 职责 |
|---|---|
| `app/static/js/app.js` | 入口：导入各模块、启动导航与 `init()`、初始化窄屏卡片表格 |
| `app/static/js/bridge.js` | `window.MN` 内联事件桥接；键集合与拆分前逐项一致（158 个） |
| `core/api.js` | `api()` 请求封装、超时/取消、失败分类与重试条 |
| `core/ui.js` | 通用 UI（Toast、转义、时间格式、窄屏侧栏/播放器面板、卡片化表格、内网提示） |
| `core/events.js` | SSE 订阅与实时事件 → toast/刷新（断线自动回退轮询） |
| `core/views.js` | 视图注册表 `{id,title,icon,init}` 的 `registerView/getView/listViews` |
| `views/index.js` | 注册 9 个视图及其切页刷新函数 |
| `views/nav.js` | 侧边栏导航：注册表驱动切页（未保存确认、设备横幅、曲库预热、下载轮询开关不变） |
| `views/dashboard.js` | 仪表盘、状态点、最近事件 |
| `views/devices.js` | 设备管理、扫码/密码登录、拦截诊断 |
| `views/music.js` | 音乐库：歌曲/歌手/专辑视图、扫描、分页、重复歌曲、收藏实体、删歌 |
| `views/player.js` | 播放控制、进度/拖动、播放队列、本机播放、收藏、批量播放 |
| `views/lyrics.js` | 歌词面板、偏移持久化与同步 |
| `views/playlist.js` | 歌单与智能歌单 CRUD |
| `views/download.js` | 在线搜索/试听/下载、下载管理、歌单监听、Cookie 校验 |
| `views/voice.js` | 语音指令 CRUD、语音测试、睡眠定时、闹钟 |
| `views/settings.js` | 设置读写、导入导出、备份恢复、日志、更新检查 |

### 关键约束

- **无构建链**：浏览器直接加载 ES Module，模块之间 `import/export`；`index.html`
  仍是唯一页面，只把 `<script type="module" src="/static/js/app.js">` 作为入口。
- **内联事件不变**：`onclick="MN.xxx(...)"` 全部保留；`bridge.js` 定义 158 个键，
  `index.html` 与各模块引用的 `MN.xxx` 缺失为 **0**。
- **共享状态只有一份**：`songsCache` / `filteredCache` / `favoritePaths` / `_localSongKeys`
  / `_musicRootCache` / `qrPollTimer` 等可变状态仍只在所属模块声明，跨模块写入走
  `setXxx()`，读侧用 ESM live binding，避免"两份状态"。
- **切页刷新不变**：9 个 `page-*` section 与侧边栏 `data-page` 一一对应，注册表的
  `init` 保持原有刷新顺序；下载管理页启动轮询、其他页停止轮询的逻辑不变。
- **PWA 离线壳**：`/sw.js` 的预缓存清单补齐所有 JS 模块（仍为 network-first，
  `/api/` 直连），避免升级后离线只缓存了入口导致模块 404。

### 新增护栏

- `tests/test_frontend_modules.py`（5 条）：`MN` 桥接覆盖 index.html + 模块内引用；
  视图注册表 id 与 `page-<id>` section、`data-page` 完全一致；入口行数上限
  （<=120 行，防止回涨）；所有 `import` 相对路径存在且无 CommonJS 写法；
  逐模块用 `node --input-type=module --check` 做 ESM 语法检查。
- CI 的 JS 检查从"只 check app.js"改为**逐模块按 ESM 解析**。

### 本版手工验证步骤

1. `pytest -q tests`（209 passed）、`pyflakes app tests`（0 行）、
   逐模块 `node --input-type=module --check`。
2. 接口冒烟：`/healthz`、`/api/status`、`/api/config`、`/api/player/state`、
   `/api/music/songs`、`/api/search/providers`、`/api/alarm`、`/api/voice/commands`。
3. Headless Chrome 走查：仪表盘 / 音乐库（歌曲、歌手、专辑、歌手弹窗、专辑弹窗）/
   在线下载 / 下载管理 / 语音指令 / 设置 / 歌单 / 歌单监听 / 设备管理，
   浏览器 console error **0**、pageerror **0**、4xx/5xx **0**。
4. 内联事件回归：点「刷新」等按钮（`MN.refreshDashboard()`）正常触发；
   设置页仍能加载 49 个配置控件，音乐库 3 首歌/2 位歌手/2 张专辑正常渲染。

> 沙箱无小爱音箱、无小米账号、无法访问酷我/网易云 CDN：真机出声、在线搜索与下载
> 仍按既有版本回归；本次为纯前端物理搬迁，函数体与请求参数未改动。

---

## 🧱 第七轮第三批 C（2026-12-16，v0.1.1）

按第六轮报告的 **R6-B8（多音乐根目录）** 与 **R6-C6（MQTT 双向）** 落地。两条均为
立项级、可独立使用；**不触碰 B9（多房间）/ C7（Subsonic）/ C8（鉴权）**。

### R6-B8 多音乐根目录

- **配置**：新增 `music_paths: []`，保留 `music_path` 兼容。非空时 `music_path` 始终同步为
  第一项（下载落盘、磁盘统计等旧逻辑继续可用）；空列表 = 回退单根。
- **旧配置迁移**：`ConfigManager` 加载时若只有 `music_path`，自动补 `music_paths=[music_path]`
  并落盘一次，升级无感。
- **路径白名单不扩大**：每个根仍逐项校验必须位于 `/music`、`MUSIC_PATH`（以及当前已配置的根）
  内且必须是真实目录；`..` 穿越、`/etc`、不存在目录均 400；realpath 去重、最多 16 个根。
- **扫描与索引**：`MusicScanner` 多根遍历，按 realpath 去重（根目录允许嵌套/重叠），每个文件
  用所属根解析 `Artist/Album` 层级；播放键仍为 filepath 的 md5，**移除/新增其它根不会改变已有键**。
- **全链路适配**：删除歌曲/歌手/专辑、封面查找、仪表盘磁盘统计、M3U 导入、下载落盘、
  `.part` 残留清理、增量 `scan_new` 全部按多根取值；越界判断改为"任一配置根内"。
- **设置页**：音乐库路径改为多行增删（首行=主根），保存提交 `music_paths` 与
  `music_path`（第一项）；变更仍弹出"清空索引并重扫"二次确认。
- **覆盖接口**：`GET /api/config` / `GET /api/music/stats` 均返回 `music_paths`；
  `POST /api/config` 支持只传 `music_paths`、只传 `music_path`（等价单根）或两者同时传。

### R6-C6 MQTT 双向（可选，默认关闭）

- **依赖**：`paho-mqtt` 放进 `pyproject.toml` 的 `mqtt` extra，**不是**运行必需依赖；
  未安装时 `mqtt_enabled` 也只记 warning 并禁用，主功能不受影响。
- **配置**：`mqtt_enabled / mqtt_host / mqtt_port / mqtt_tls / mqtt_topic_prefix /
  mqtt_username / mqtt_password`（密码脱敏，空值回传不清空）。配置保存后热重启连接。
- **发布**：`<prefix>/state`（retain，播放/音量/模式/设备/闹钟数/音乐根/版本）、
  `<prefix>/event[/<type>]`（与 `/api/events` 同源：播放/音量/闹钟/下载/设备离线/错误）。
- **订阅**：`<prefix>/command/#`，JSON `{"action": ...}` 映射到现有内部处理器
  （play/pause/toggle/next/prev/volume/scan/state），结果回发 `<prefix>/command/result`。
- **线程模型**：paho 网络线程收到命令后 `run_coroutine_threadsafe` 投递回主事件循环，
  网络线程不 await；事件监听者只做 `client.publish`，不阻塞播放/拦博主链。
- **重连**：`reconnect_delay_set(1, 60)` 指数退避（1→2→4→8→16→32→60s），
  连接状态在 `/api/status` 与 `/healthz` 暴露 `mqtt_enabled/mqtt_available/mqtt_connected`。
- **边界**：只连内网 broker；不做公网暴露、不做鉴权体系，broker 账号/ACL 由用户自备。

### 新增护栏

`tests/test_round7_batch3c.py`（21 条，全部离线）：

- 路径越界（`/etc`、`../` 穿越、非目录、超 16 个）全部拒绝；realpath 去重；空列表回退单根；
- 旧配置迁移、`music_path` 与第一根同步；
- scanner 多根扫描、嵌套根去重、键稳定（移除其它根后仍可反查）、`scan_new` 覆盖第二个根
  且拒绝根外路径；删除接口拒绝穿越；
- MQTT：默认关闭不建连、paho 缺失安全降级、假 client 断言订阅/retain 状态/事件发布/
  TLS+账号密码、命令映射到现有路由处理器、非法 JSON 容错、退避序列、配置变更触发重启。

### 本版手工验证步骤

1. `pytest -q tests`（230 passed）、`pyflakes app tests`（0 行）、
   逐模块 `node --input-type=module --check`。
2. 接口冒烟：`/healthz`、`/api/status`（`mqtt_*` 字段）、`/api/config`（`music_paths`）、
   `POST /api/config` 多根写入、`/etc` 返回 400、`/api/music/stats`（`music_paths`）、
   `/api/music/songs`、`/api/search/providers`、`/api/player/state`、`/api/alarm`、
   `/api/voice/commands`、`/api/events/status`。
3. 多根实扫：两个根各放一首 `mp3` → `/api/music/stats` 两首都入索引；移除一个根并重扫 →
   剩余歌曲播放键不变。
4. MQTT（需内网 broker）：`mqtt_enabled=true` + `mqtt_host` → `/api/status.mqtt_connected=true`；
   `mosquitto_sub -t 'musicnest/#'` 可见 state/event；`mosquitto_pub` 发
   `{"action":"next"}` 能切歌；断网 30s 后恢复可见重连日志。

> 沙箱无小爱音箱、无小米账号、无内网 MQTT broker：真机出声与 broker 联调需在设备侧回归；
> MQTT 用例全部使用假 client，未建立任何网络连接。

---

## 🧱 第七轮第三批 D（2026-12-16，v0.1.2）

按第六轮报告的 **R6-B9（多房间同步播放）** 落地。立项级、风险最高的一项，
**默认关闭**；关闭时单设备播放状态、接口、拦截与语音行为完全不变，UI 隐藏。

### 默认关闭与边界

- `multiroom_enabled: false`（默认）：`/api/multiroom/*` 控制接口统一返回
  `{"code":1,"msg":"多房间同步未开启（multiroom_enabled=false）"}`，
  `/api/multiroom/status` 只回 `enabled=false`，设备页多房间卡片隐藏；
- 关闭时**不创建**任何后台任务、不读写全局 `play_state`、不改变 MediaWatcher 拦截链路；
- 不做鉴权体系、不做公网暴露（C7/C8 继续守边界）。

### 分组与每设备独立状态

- 配置：`multiroom_enabled`、`multiroom_groups`（结构化数据，只走 `/api/multiroom/groups`）、
  `multiroom_sync_interval`（2-60 秒，默认 5）。
- 分组（zone）：`{id, name, devices[]}`，最多 8 组、每组最多 16 台；设备必须**已启用**，
  且一台设备只能属于一个分组。
- 每台设备独立 `PlayState`：队列、`current_index`、进度原点/暂停偏移、音量、播放模式、
  下发曲目指纹与拦截状态全部按设备分片，与单设备的全局 `play_state` 互不影响。
- **起播 best-effort 对齐**：组内并发下发，成功设备统一进度原点；落后超过 1 秒的设备
  补发一次 `seek(落后秒数)`（失败只记日志，不回滚其它设备）。
- **每设备独立锁**：同设备的组内指令串行，跨设备并行；`stop` 指定 `device_id` 时只停该设备，
  不会误停同组另一台，也不改写全局播放状态。
- **拦截状态按设备记录**：MediaWatcher 注册 `multiroom` 观察回调，只更新该设备的
  拦截次数/时间/查询并清除指纹，不改变“是否 stop、是否回调语音”的既有判定。
- 后台只读轮询：开启后按 `multiroom_sync_interval` 逐设备读取 `player_get_play_status`，
  更新进度/时长/播放状态（不自动补播）。
- **可选语音「全屋播放/停止」**：`multiroom_play` / `multiroom_stop` 已注册到现有语音
  handler 注册表（`/api/voice/types` 可见），但**不加入默认关键词**——用户需要在
  「语音指令」页自行新增（如关键词“全屋播放”“全屋停止”）；未开启多房间时只回提示、
  不向设备发任何指令，因此默认配置下语音行为与上一版完全一致。

### API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/multiroom/status` | 分组 + 每设备状态（关闭时仅 `enabled=false`） |
| GET | `/api/multiroom/groups` | 分组列表（关闭时为空） |
| POST | `/api/multiroom/groups` | 新建/更新分组 `{id?, name, devices[]}` |
| POST | `/api/multiroom/groups/delete` | 删除分组 `{id}`（不向设备下发停止） |
| POST | `/api/multiroom/play` | `{group_id, songs?, index?, device_id?, mode?}`；省略 songs/index 且已有队列时为“恢复播放” |
| POST | `/api/multiroom/pause` | `{group_id, device_id?}` |
| POST | `/api/multiroom/stop` | `{group_id, device_id?}`；带 device_id 只停该设备 |
| POST | `/api/multiroom/seek` | `{group_id, position, device_id?}`，按每设备时长 clamp |
| POST | `/api/multiroom/volume` | `{group_id, volume, device_id?}` |

### 前端

- 设置页「播放与拦截」新增：启用多房间同步（默认关）+ 状态轮询间隔；
- 设备页新增多房间卡片（关闭时隐藏）：分组新建/编辑/删除、组内播放/暂停/停止、
  同步音量/跳转、逐设备状态（歌名/音量/进度/拦截次数）与“只停这台设备”按钮。

### 新增护栏

`tests/test_multiroom.py`（16 条，全部离线，假 MIoT client）：

- 关闭时 status/控制接口/分组 CRUD 全部无副作用，全局 `play_state` 不被触碰；
- 分组校验：未启用设备拒绝、一台设备不能属于两个分组、更新自身分组可用；
- 组内 play 逐设备下发且每设备 `PlayState` 独立（单设备覆盖索引不影响其它设备）；
- pause → 恢复播放 → 音量 → seek → 停止全链路断言假设备收到的调用；
- 单设备 stop 只停该设备（另一台仍在播放且未收到 stop）；
- 部分失败 best-effort（成功设备照常播放，失败设备记录 `last_error`）；
- 慢设备落后补发 seek（对齐）；拦截观察只更新该设备；seek 按 duration clamp；
- 语音「全屋播放/停止」：关闭时只回提示、类型注册到 VOICE_TYPE_META/执行注册表、
  开启后一次覆盖全部分组。

### 本版手工验证步骤（真机同步时序无法在沙箱验证，必须手工回归）

1. `pytest -q tests`（246 passed）、`pyflakes app tests`（0 行）、
   逐模块 `node --input-type=module --check`。
2. 关闭态回归：保持 `multiroom_enabled=false`，确认 `/api/multiroom/status.enabled=false`、
   设备页无多房间卡片；单设备播放/暂停/切歌/音量/语音指令与上一版一致。
3. 开启并分组：设置页打开开关并保存 → 设备页出现卡片 → 勾选 2 台已启用设备建组。
4. 同步控制：组内「播放」（先在播放器选好队列）→ 两台音箱应先后起播；记录起播时间差，
   确认状态卡进度接近；「暂停/停止/音量/跳转」两台同时生效。
5. 隔离回归：对其中一台点“只停这台设备”→ 另一台继续播放；单设备播放器操作不受影响。
6. 拦截回归：对组内一台说原生点播（如“播放 XX”）→ 只该台被拦截停止，另一台不受影响，
   状态卡该设备出现“拦截 N 次”。
7. 关闭回归：关掉开关并保存 → 卡片隐藏，`/api/multiroom/*` 返回“未开启”，
   单设备播放/拦截/语音恢复正常。

> 沙箱无小爱音箱、无小米账号：所有“设备收到什么调用”均为假对象逻辑级断言；
> 真机起播时序、seek 对齐误差、跨设备音量一致性需在上述步骤中实测记录，不伪造实测结论。

---

## 📜 更新日志

详见 [app/version.py](app/version.py) 文件头部的版本历史注释，每个版本的变更说明都记录在其中。

---

## 📄 License

本项目采用 [MIT License](./LICENSE) 开源。

> **⚠️ 版权提示**：本项目仅作为个人学习与自用工具，不参与任何商业行为。通过本项目下载的音乐文件版权归原作者所有，仅供个人聆听，请遵守当地版权法律。

---

<div align="center">

Made with ❤️ for NAS + 小爱音箱用户

</div>
