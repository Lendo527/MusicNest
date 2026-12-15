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
| 容器探活 | `GET /healthz` | 返回 `status/version/uptime_sec` |
| 事件表 | `GET /api/events?limit=20&type=&since=` | 轮询式，`since` 为 unix 秒 |
| 实时事件 | `GET /api/events/stream` | SSE，`data: {...}`，25s 一次 keep-alive |
| Webhook 自测 | `POST /api/events/test` | 返回 `{"ok":true/false,"reason":...}` |

事件类型：`play`、`download_start`、`device_offline`、`intercept` 等。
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

## 6. 边界

- 无鉴权、无多用户；仅限可信内网。
- Webhook 默认拒绝 `127.0.0.1`/`::1` 与 link-local/云元数据地址；本机接收端需
  显式 `webhook_allow_loopback: true`。
- 音箱播报会打断正在播放的音乐，本版未做"事件 → TTS 播报"（报告 R5-C4，下版）。
