# Home Assistant 集成（C1）

MusicNest 无鉴权、面向内网单用户。以下契约都在同一局域网内、由 HA 直接访问
`http://<NAS-IP>:58092`，**不要把 58092 映射到公网**。

## 1. 可直接使用的接口

| 用途 | 方法与路径 | 说明 |
|---|---|---|
| 发一条语音指令 | `POST /api/voice/intent` | 请求体 `{"text":"下一首"}`，返回 `data.result_text` 可朗读；限 200 字、30 次/分钟 |
| 播放器状态 | `GET /api/player/state` | 默认只返回当前曲附近 60 首；`?playlist_limit=0` 只要状态 |
| 播放控制 | `POST /api/player/{play,next,prev,pause,toggle_play,volume,seek}` | 与 Web 界面同一套 |
| 睡眠定时 | `POST /api/timer/sleep` | `{"minutes":30}` 或 `{"mode":"end_of_song"}` |
| 闹钟列表 | `GET /api/alarm` | 返回 `hour/minute/days/playlist_id/volume/fade_in/date` |
| 新建闹钟 | `POST /api/alarm` | 支持 `playlist_id/volume/fade_in/date` 高级字段 |
| 在线搜索（分页） | `GET /api/search/online?keyword=&limit=30&offset=0` | 返回 `has_more`，单页上限 50 |
| 智能歌单 | `GET /api/smart-playlists`、`GET /api/smart-playlists/{id}/songs` | 规则实时选歌，只读 |
| 重复歌曲 | `GET /api/music/duplicates` | 只给保留建议，不删除文件 |
| 容器探活 | `GET /healthz` | 返回 `status/version/uptime_sec` |
| 事件表 | `GET /api/events?limit=20&type=&since=` | 轮询式，`since` 为 unix 秒 |
| 实时事件 | `GET /api/events/stream` | SSE，`data: {...}`，10s 一次 keep-alive |
| Webhook 状态 | `GET /api/events/status` | 队列积压/最近投递/最近错误/丢弃数 |
| Webhook 自测 | `POST /api/events/test` | 返回 `{"ok":true/false,"reason":...}` |
| 全量备份 | `GET /api/backup/export` | zip（manifest + 完整配置 + sqlite 备份），含凭据 |
| 恢复备份 | `POST /api/backup/import` | `{"data":"<base64 zip>"}`，恢复前校验+自动备份 |

事件类型（v0.0.98）：`play`、`intercept`、`download_start`、`download`（含
`status/title/artist`）、`device_offline`、`error`、`alarm_trigger`、
`volume_change`、`cookie_invalid`、`transcode_failed`、`tts_failed`、`backup_restore`。
Webhook 侧配置 `webhook_events` 支持类别前缀，例如 `["download"]` 会匹配
`download_start`。

## 2. `rest_command` 示例

```yaml
rest_command:
  musicnest_next:
    url: "http://192.168.1.10:58092/api/voice/intent"
    method: POST
    content_type: "application/json"
    payload: '{"text":"下一首"}'

  musicnest_play_playlist:
    url: "http://192.168.1.10:58092/api/voice/intent"
    method: POST
    content_type: "application/json"
    payload: '{"text":"播放歌单 睡前"}'

  musicnest_sleep_30:
    url: "http://192.168.1.10:58092/api/timer/sleep"
    method: POST
    content_type: "application/json"
    payload: '{"minutes":30}'
```

## 3. 状态传感器（轮询）

```yaml
sensor:
  - platform: rest
    name: MusicNest 正在播放
    resource: "http://192.168.1.10:58092/api/player/state?playlist_limit=0"
    value_template: >-
      {{ state_attr('sensor.musicnest_state', 'song') or '空闲' }}
    json_attributes:
      - song
      - is_playing
      - volume
      - mode
    scan_interval: 30

  - platform: rest
    name: MusicNest 版本
    resource: "http://192.168.1.10:58092/healthz"
    value_template: "{{ value_json.version }}"
    scan_interval: 3600
```

### 3.1 闹钟 / 下载 / 音量实体（R6-C5）

```yaml
template:
  - sensor:
      # 下一个闹钟（/api/alarm 返回数组，这里取最近的一条展示）
      - name: MusicNest 下一个闹钟
        state: >-
          {% set alarms = state_attr('sensor.musicnest_alarms', 'alarms') or [] %}
          {% if alarms %}
            {{ '%02d:%02d' | format(alarms[0].hour, alarms[0].minute) }}
          {% else %}无{% endif %}

sensor:
  - platform: rest
    name: MusicNest 闹钟列表
    resource: "http://192.168.1.10:58092/api/alarm"
    value_template: "{{ value_json.data | length }}"
    json_attributes_path: "$"
    json_attributes:
      - data
    scan_interval: 300

  - platform: rest
    name: MusicNest 下载统计
    resource: "http://192.168.1.10:58092/api/download/stats"
    value_template: "{{ value_json.data.waiting + value_json.data.loading }}"
    json_attributes_path: "$.data"
    json_attributes:
      - waiting
      - loading
      - success
      - error
      - skipped
      - upgraded
    scan_interval: 30

  - platform: rest
    name: MusicNest 音量
    resource: "http://192.168.1.10:58092/api/player/state?playlist_limit=0"
    value_template: "{{ value_json.data.volume }}"
    unit_of_measurement: "%"
    scan_interval: 30
```

同步 HA 音量到音箱（`input_number.musicnest_volume` + automation）：

```yaml
automation:
  - alias: "MusicNest 音量联动"
    trigger:
      - platform: state
        entity_id: input_number.musicnest_volume
    action:
      - service: rest_command.musicnest_set_volume
        data:
          volume: "{{ trigger.to_state.state | int }}"
```

```yaml
rest_command:
  musicnest_set_volume:
    url: "http://192.168.1.10:58092/api/player/volume"
    method: POST
    content_type: "application/json"
    payload: '{"volume": {{ volume }}}'
```

## 4. Webhook 自动化（推荐，免轮询）

MusicNest 侧：

```yaml
webhook_enabled: true
webhook_url: "http://192.168.1.20:8123/api/webhook/musicnest"
webhook_secret: "换成一段随机字符串"   # 可选；配置后带 X-MusicNest-Signature
webhook_events: ["download", "device_offline", "play"]
```

HA 侧：

```yaml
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
        data:
          message: "小爱音箱离线: {{ trigger.json.device_id }}"

  - alias: "下载完成提示"
    trigger:
      - platform: webhook
        webhook_id: musicnest
        allowed_methods: [POST]
        local_only: true
    condition: "{{ trigger.json.event == 'download_start' }}"
    action:
      - service: persistent_notification.create
        data:
          title: "MusicNest 开始下载"
          message: "{{ trigger.json.title }} - {{ trigger.json.artist }}"

  - alias: "MusicNest 闹钟已触发"
    trigger:
      - platform: webhook
        webhook_id: musicnest
        allowed_methods: [POST]
        local_only: true
    condition: "{{ trigger.json.event == 'alarm_trigger' }}"
    action:
      - service: light.turn_on
        target:
          entity_id: light.bedroom
        data:
          brightness_pct: 40

  - alias: "MusicNest 音量变化同步到 HA"
    trigger:
      - platform: webhook
        webhook_id: musicnest
        allowed_methods: [POST]
        local_only: true
    condition: "{{ trigger.json.event == 'volume_change' }}"
    action:
      - service: input_number.set_value
        target:
          entity_id: input_number.musicnest_volume
        data:
          value: "{{ trigger.json.volume }}"
```

### 校验签名（可选）

请求头 `X-MusicNest-Signature: sha256=<hex>`，对**原始请求体字节**做
HMAC-SHA256：

```python
import hashlib, hmac

def verify(secret: str, body: bytes, header: str) -> bool:
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header or "")
```

HA 的 `webhook` trigger 不暴露原始 body 字节，无法在校验后再触发；需要强校验时
建议在 HA 前置一个自建的小接收端（或 Node-RED），验签后再调用 HA Webhook。
签名头同时带 `X-MusicNest-Event`，可用于接收端分流。

## 5. SSE 实时流

```bash
curl -N http://192.168.1.10:58092/api/events/stream
```

每条事件一行 `data: {...}`，断连后服务端自动清理订阅者。适合 Node-RED、
自建面板等支持 SSE 的宿主；HA 原生没有 SSE 组件，优先用 Webhook。

## 6. 事件 → 音箱 TTS 播报（R6-C4）

默认关闭。开启后按事件优先级让音箱播报一句话（与语音指令反馈共用同一 TTS 通道）：

```yaml
event_tts_enabled: true
event_tts_events: ["download", "device_offline", "cookie_invalid"]
event_tts_min_priority: "normal"     # low / normal / high
event_tts_quiet_hours: "23:00-08:00" # 支持跨午夜
event_tts_target_device: ""          # 留空=当前播放设备/首个勾选设备
event_tts_cooldown: 20               # 两条播报最小间隔（秒）
event_tts_skip_when_playing: true    # 正在播放时跳过普通播报
```

| 事件 | 优先级 | 默认文案 |
|---|---|---|
| `download`（success/upgraded） | low | 「{歌手}的{歌名}下载完成」 |
| `download`（error） | normal | 「下载失败：{歌名}」 |
| `cookie_invalid` | normal | 「网易云 Cookie 已失效…」 |
| `transcode_failed` | normal | 「有一首歌转码失败…」 |
| `device_offline` | high | 「{设备名}已离线」 |

规则：低于 `event_tts_min_priority` 的事件不播报；`low/normal` 在静音时段或
正在播放音乐时静默；只有 `high` 可以穿透这两层限制。播报失败会发 `tts_failed`
事件，不会反向触发播报（避免循环）。

## 7. 边界

- 无鉴权、无多用户；仅限可信内网。
- Webhook 默认拒绝 `127.0.0.1`/`::1` 与 link-local/云元数据地址；本机接收端需
  显式 `webhook_allow_loopback: true`。
- 音箱播报会打断正在播放的音乐：事件 TTS 默认关闭，开启后只有高优先级事件能
  穿透"播放中/静音时段"，其余会被跳过（`/api/events/status` 可看跳过计数）。
- 备份 zip 含小米凭据与网易云 Cookie，只应保存在自己的 NAS/内网；恢复会覆盖
  当前 DB/配置，并在 `/data` 留一份 `*.pre-restore-*` 备份。
