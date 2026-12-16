"""版本号定义 - 项目的唯一版本真相源

pyproject.toml 通过 hatchling dynamic version 从本文件读取版本号；
app/main.py 和 build_oci.py 也从本文件读取；
前端 index.html 通过 /api/config API 动态获取版本号。

每次发版只需修改本文件的 __version__ 和下方版本历史注释。

版本历史：
  0.1.2 - 第七轮第三批 D(立项级, R6-B9 多房间同步播放, 默认关闭):
            multiroom_enabled=false 为默认值，关闭时单设备播放状态/接口/拦截/
              语音行为完全不变；开启后新增分组(zone)管理, 每设备独立 PlayState
              (队列/current_index/进度原点/音量/模式/指纹/拦截状态), 与全局
              play_state 隔离; 组内 play/pause/stop/seek/volume 逐设备下发,
              起播统一进度原点 + 落后设备补发 seek 做 best-effort 对齐;
              每设备独立锁, 单设备 stop 只停该设备; MediaWatcher 增加拦截观察
              回调(只记录该设备多房间状态, 不改变拦截链路); 新增
              /api/multiroom/status|groups|play|pause|stop|seek|volume;
              设置页开关 + 设备页分组/同步控制(关闭时隐藏); 语音「全屋播放/
              停止」注册为可选类型(默认无关键词, 未开启时只提示不动作); 假 MIoT
              单测覆盖关闭无副作用/分组校验/同步/设备隔离/落后对齐/拦截记录;
              无鉴权与公网暴露不做, 真机同步时序需按 README 手工回归;
  0.1.1 - 第七轮第三批 C(立项级, 两条可独立落地):
            R6-B8 多音乐根目录: 新增 music_paths[](保留 music_path 兼容,
              非空时 music_path 同步第一项); 旧配置加载时自动迁移并落盘;
              逐项白名单校验(/music、MUSIC_PATH、已配置根), 不扩大允许目录,
              realpath 去重/最多 16 根; scanner 多根遍历并按 realpath 去重,
              播放键仍按 filepath 计算且移除其它根不变; 删除/封面/统计/扫描/
              下载落盘/M3U 导入全部适配; 设置页支持多根增删与展示;
              新增 tests/test_round7_batch3c.py 路径越界/去重/键稳定护栏;
            R6-C6 MQTT 双向(可选, 默认关闭): paho-mqtt 作为 mqtt extra,
              未安装时功能禁用并记 warning, 不影响主功能; 配置 host/port/tls/
              topic_prefix/username/password(脱敏); 发布 state(retain) 与
              event[/type]; 订阅 command/# 映射到现有内部处理器, 结果回发
              command/result; 重连退避 1→60s, 命令经 run_coroutine_threadsafe
              回主循环不阻塞; /api/status 与 /healthz 暴露 mqtt 状态;
              假 client 单测覆盖降级/发布/命令/退避; README 写明内网 broker
              与安全边界; 不做公网暴露/鉴权体系, 不动 B9/C7/C8;
  0.1.0 - 第七轮第三批 B(立项级, 行为不变): R6-A11 前端单文件拆分为原生 ESM
            app/static/js/app.js 6406 行 → 入口 66 行, 拆出 16 个模块:
              core/(api 请求与错误条, ui 通用UI/提示, events SSE, views 视图注册表),
              views/(dashboard, devices, music, player, lyrics, playlist,
                     download, voice, settings, nav, index 注册表),
              bridge.js(window.MN 内联事件桥接, 键集合与拆分前逐项一致);
            导航改由注册表 {id,title,icon,init} 驱动, 切页刷新顺序不变;
            跨模块可变状态(songsCache/filteredCache/favoritePaths 等)由所属
            模块导出 setter 写入, 读侧走 ESM live binding, 无两份状态;
            新增 tests/test_frontend_modules.py 5 条护栏(MN 桥接完整/视图注册
            一致/入口行数/import 可解析/逐模块 node ESM 语法);
            CI 的 node --check 改为逐模块 --input-type=module 解析;
  0.0.99 - 第七轮第三批 A(立项级, 单独做): R6-A10 core.py 按职责拆分(行为不变)
             core.py 4421 行 → 758 行, 拆出 11 个模块:
               core_proxy(在线代理/URL 白名单), core_tasks(后台任务/原生压制),
               core_timers(睡眠定时/闹钟), core_voice(指令解析/分发),
               core_voice_exec(执行层 handler), core_playback(起播/校验/状态解析),
               core_lifecycle(lifespan/轨道1·2/设备), core_media(转码/封面缓存),
               core_files(路径/删除/标签), core_config(配置校验/脱敏),
               core_utils(通用辅助);
             core.py 只留共享状态 + PlayMode/PlayState + 持久化 + 显式 re-export
             兼容层 + 两张语音 handler 注册表; 拆分模块统一 `_core.<name>` 晚绑定,
             保证 core.monitor/miot_client/media_watcher/_sleep_timer_* 等可重绑定
             全局与 monkeypatch 语义不变; routers/main 的 import 一行未改;
             路由表 path+methods+name 与拆分前 129 条逐条一致;
             AST 级比对 212 条顶层语句归一化后完全一致(纯物理搬迁);
             新增 tests/test_core_split.py 8 条 + tests/data/routes.json 路由契约快照;
             既有源码护栏(压制块顺序/within_sec=0)改为扫描全部 app/core*.py;
  0.0.98 - 第七轮第二批 B(下版功能/集成 8 项):
             R6-B3 在线搜索分页: /api/search/online 新增 offset/has_more
                    (单页上限 50、单源前 100 条), 前端「加载更多」;
             R6-B4 重复歌曲视图: /api/music/duplicates 按 歌名+歌手+时长±2s
                    聚类, 无损/体积优先给保留建议, 只读不自动删除; 音乐库新增
                    「重复歌曲」视图;
             R6-B5 收藏扩展: favorite_entity 表(schema v4)支持专辑/歌手收藏,
                    专辑卡片/歌手卡片可直接收藏; 智能歌单规则引擎
                    (app/music/smart_playlist.py) + /api/smart-playlists CRUD;
             R6-B6 备份/恢复: /api/backup/export 导出 zip(manifest+完整配置+
                    sqlite 在线备份), /api/backup/import 恢复前校验 zip 成员/
                    版本兼容/schema 兼容, 停下载派发→覆盖→迁移→恢复, 覆盖前
                    自动留 *.pre-restore-* 备份;
             R6-B7 语音 play_album / 年代风格: 两条新 probe 接入 A6 注册表并排在
                    play_artist 之前, 避免「播放80年代的歌」被误判成歌手;
             R6-C2 事件面补全: alarm_trigger / volume_change / cookie_invalid /
                    transcode_failed / tts_failed / backup_restore, download 事件
                    补 title/artist;
             R6-C4 事件→音箱 TTS: app/notify.py 独立 worker + 有界队列, 开关/
                    优先级/静音时段/冷却/播放中跳过, 失败发 tts_failed 防循环;
             R6-C5 HA 模板扩展: 闹钟/下载/音量实体与 automation, 事件 TTS 配置,
                    docs/HA-INTEGRATION.md 更新;
  0.0.97 - 第七轮第二批 A(架构/Provider/DB 5 项):
             R6-A6 语音执行链 handler 注册表: _on_voice_message 785 行 if/elif
                    拆为正则前置表 _VOICE_REGEX_HANDLERS + 引擎指令表
                    _VOICE_EXEC_HANDLERS(play/transport/mode/volume/alarm/download),
                    行为不变, test_voice_exec 8 条保留并新增 14 条各 handler 用例;
             R6-A7 配置 CONFIG_SCHEMA 合并: DEFAULT_CONFIG 与脱敏/禁写/忽略三张
                    key 元组、范围/枚举/特殊校验全部由 schema 派生; webhook_url
                    校验与 naming_preset 枚举搬入 schema(嵌套枚举统一校验);
                    热更新/脱敏/未知键拒绝语义不变; 新增 15 条配置用例;
             R6-A8 删除 aggregate_search 等无调用方死代码, Provider 搜索/下载/
                    歌词行为不变;
             R6-A9 Provider 运维面: ABC 新增 label/color/health/close; 内置两源
                    覆盖展示名/徽标色/健康度; /api/search/providers 增加元数据,
                    新增 /api/search/plugins, /api/sources/health 增加 providers;
                    设置页音源启停 UI(search_sources + 网易云开关); 停用/卸载/
                    关闭时调用 close; 新增 9 条 Provider 用例;
             R6-A13 DB 迁移护栏: 新增 6 条用例覆盖 user_version 0→3、v1/v2 旧库
                    升级、二次迁移幂等、播放历史 device/source/duration 与下载
                    进度读写; 迁移逻辑未改;
  0.0.96 - 第七轮第一批(缺陷7+优化7+第二迭代3):
           缺陷:
             R6-07 当前播放曲"下一首播放"优先用后端文案, 该行按钮置灰;
             R6-08 /api/alarm 的 hour/minute 严格整数(拒绝浮点/字符串/布尔);
             R6-09 playlist set/insert/move_next 过滤非 dict, state.song 不再返回字符串;
             R6-10 SSE 连接即发 ": connected", keep-alive 25s → 10s;
             R6-11 sw.js CACHE_NAME 注入版本指纹, 发版自动清旧 shell;
             R6-12 区分内置音源名与插件文件名(不再误告警), 插件目录签名变化即失效,
                    删除插件文件后 apply_enabled 回收; search_sources 语义不变;
             R6-13 conftest 统一临时路径并禁止测试文件覆盖, 路由契约断言 119 个 path+method;
           优化:
             R6-05 state 增加 source(device/local), 本机播放不被设备旧状态覆盖,
                    关闭本机播放切回 device;
             R6-09 FLAC 试听改"前 30 秒转 128K MP3"(按 URL 缓存, 失败回退截断代理);
             R6-10 语音音量补"静音/关闭音量"与"音量调大/调小/大点声/小点声",
                    超范围 clamp 并提示实际值;
             R6-11 错误条按 URL 前缀清除, 用户失败保留 30s, 后台首次抖动不弹条;
             R6-12 按 music_id 下载不再退化为标题匹配; 酷我 ID 接口 301/字段变化可解析,
                    失败给出"ID 解析失败"而非"未找到匹配歌曲";
             R6-14 歌词偏移键改"相对音乐库路径|文件大小", 先删后写真 LRU, 改名可兜底;
             R6-15 仪表盘"新增完成" + 跳过/升级/取消摘要, 与下载管理 7 项口径对齐;
           第二迭代:
             R6-A5 插件加载收敛到 get_all_providers/ensure_loaded, 去掉 4 处每请求 load_all;
             R6-C1 前端 EventSource 消费 SSE(下载完成/设备离线 toast + 刷新), 失败回退轮询;
             R6-B2 睡眠淡出标记与 duck/restore 仲裁(淡出优先), 逻辑级 + 单测;
  0.0.95 - 第六轮（末轮）汇总修复(缺陷13+优化15+可拓展5):
           缺陷:
             R6-01 search: 内置 Provider 缺谁补谁(get_provider 也初始化);
                    BUILTIN_PROVIDER_NAMES + 实例身份护栏, 插件同名覆盖被拒;
                    load_plugin 只实例化插件自身类, 启动先内置后插件;
             R6-02 config: webhook_secret 脱敏 + webhook_secret_set,
                    空值/哨兵不覆盖, 导出不含派生字段;
             R6-03 health: 全 stale 显示"未验证 N 个"不再假红, 停用显示"已停用";
                    last_probe_at 取网关 last_probe_at;
             R6-04/R6-13 player/state 默认窗口 200 → 60(与状态机对齐);
             R6-05 tests: AST 护栏扩到 4 个 play 入口且只认 suppressor.stop;
                    插件用例改 tmp_path; 封面用例缺 ffmpeg 改 fail + CI 装 ffmpeg;
             R6-06 player: 新增 POST /api/player/local-state(本机播放状态回写);
           优化:
             移动端搜索结果 flex 紧凑卡(≤110px/条); 曲库首屏(横幅只在仪表盘 +
                    扫描卡一行 chip); 酷我歌词 [0.0] → [mm:ss.xx] 归一化
                    (parse_lrc 兼容纯秒数); 本机播放音量接 audio.volume 并回写;
                    搜索失败原因脱敏; netease.enabled 真正生效(聚合跳过/下拉禁用);
           可拓展:
             A1 内置 Provider 初始化+同名护栏; A2 tests/test_voice_exec.py 8 条;
             A3 下载/歌单/专辑/试听调用点迁移 Provider 扩展接口;
             B1 闹钟高级字段前端(歌单/音量/渐入/一次性日期);
             A4 配置键一致性 + 路由契约 + 覆盖率下限 30%;
             C3 Webhook 投递统计 + GET /api/events/status;
  0.0.94 - 第五轮汇总修复(缺陷21+优化17+可拓展13):
           缺陷:
             cover: 临时文件改 *.jpg.part + -f image2(muxer 推断失败导致封面全量失败);
                    缓存签名 v2 前缀, 启动清理旧 .nocover/.meta;
             alarms/play: play 移到 suppressor.stop() 之后(不再被 __aexit__ 的 stop 停掉);
             CI: pyflakes 不再被 pipefail+tee 卡死, 清空 unused import(0 行);
             device: 自动勾选账号记录落盘, 登出保留勾选, 换账号才复位;
             playlist: move_next 忽略当前曲; playlist_limit 负数钳 0/0 只回状态;
             plugin: Provider 注册进 app.search, search_sources 启停即时生效;
             search: 失败不缓存 + 配置指纹进 key; music_id 编码; 歌词 4s 预算;
             M3U skipped 计数; 进度 stale 降频; 设备列表复用;
             回调按消息时间戳认领; Webhook 拒绝 loopback; 试说超长报错;
           优化:
             ID3 临时后缀/终态修正/下载统计补 upgraded+skipped+canceled;
             音源失败原因分级配色; 健康度三态 ok/stale/failed; 本机播放不依赖设备;
             移动端搜索/统计/音质下拉; 网易云网关分波(首波≤3); 试听 ID/Range 自洽;
             错误条自动收起; 音量"静音/最大"映射; 歌词偏移持久化 + 缓存上限 200;
           可拓展:
             A1 插件注册中心; A2 能力表驱动前端; A8+C2 事件面/签名/白名单/自测;
             A3 Provider 扩展 download_url/lyrics/playlist_tracks(歌词已迁移);
             A6 FakeMiotClient/执行层护栏(tests/test_round5_regressions.py);
             A11 CI node --check + 覆盖率; A12 死代码/依赖清理;
             B1 闹钟歌单/音量/渐入/一次性; B2 睡眠淡出; B4a 歌词偏移+缓存上限;
             C1 docs/HA-INTEGRATION.md; C3 SSE /api/events/stream;
  0.0.93 - 第四轮汇总修复(缺陷17+优化15+可拓展11):
           缺陷:
             core.py: 认领窗口 within_sec=30 → 0(排队5分钟后指令不再被静默丢弃);
             alarms: 闹钟播放移出 _play_lock(设备IO不再阻塞状态接口);
             config.py: 换账号/登出复位自动勾选并清理旧 device_selections;
             devices/select: 校验设备归属; 刷新间隔每轮重读配置;
             cover: 缓存签名改为 mtime+size(.meta), 元数据/重下立即失效,
                    .nocover 7天过期回收, Cover 响应 no-cache;
             player/state: 默认窗口200首 + GET /api/player/playlist 全量;
             progress/state: 2.5s 超时并返回 stale; seek 动作 3s 超时;
             config/import: 与 /api/config 共用热更新入口;
             scanner: 排队计数消除假完成, POST /api/music/scan + cancel;
             参数校验: volume/seek/minutes/index 拒绝布尔值;
             kuwo: music_id URL 编码; media_watcher: gather 异常落 last_error,
                   队列满回滚冷却 + 待重试;
           优化:
             搜索: Provider 竞速/8s预算/5分钟缓存/取消/失败原因, 前端分源渐进渲染;
             健康度: 仅"10分钟内实测成功"算可用; 封面/音质: 128K 试听 + 3MB 上限;
             下载: 音质达标校验 + skipped/upgraded 终态; 队列 move_next 去重移动;
             扫描: ETA + 取消按钮; 设置: 危险项二次确认;
             设备: 试播3s/停止/别名/最近在线; 语音: 试说 + 未命中;
             错误: 中文分类 + 重试条; 下载空态CTA; 曲库行歌词; 移动端紧凑卡片;
           可拓展:
             A6 引擎/扫描离线测试50+; A7 CI test job(pyflakes+pytest); A10 tag双架构;
             A1/A2 Provider 接线 + /api/search/providers 能力表;
             A4 /api/voice/types; A8 /healthz + 日志轮转;
             C1 /api/voice/intent; C2/A9 /api/events + Webhook;
             B2 播放历史v3(设备/来源/时长)+榜单; B4 M3U导入导出;
             B6 PWA 图标 + /sw.js 离线壳; C6 README iOS 快捷指令示例;
  0.0.92 - 第四轮收尾修复(seek边界clamp+代理域名白名单):
           seek边界clamp:
             main.py: api_player_seek 的 position 增加 int 类型转换 + clamp 到
                      [0,duration],duration 未知(<=0)时拒绝跳转(原直接
                      body.get("position",0) 透传,负数/超大值/非数值会下发给音箱);
             main.py: 语音快进 pos=info["position"]+seconds 增加上界 clamp
                      (duration>0 时 min(pos,duration)),原仅后退做了 max(0,...),
                      快进无上界;
             index.html: seekTo 入口统一 clamp position 到 [0,duration],duration 未知
                       (None/0/NaN)按 0 处理,原直接信任 pct*currentDuration,时长异常
                       时可能传 NaN/负数给后端;
           代理域名白名单:
             main.py: 新增 _is_allowed_proxy_host() 校验 /api/music/proxy 代理目标
                      域名属于已知音源 CDN 白名单(酷我/网易云)且拒绝内网地址,
                      原代理 URL 未校验域名且 follow_redirects=True,网关被污染时
                      可被打成 SSRF 跳板;重定向逐跳校验(httpx request hook);
  0.0.91 - 第三轮审阅修复(安全+日志红线):
           安全:
             index.html: 3 处 coverSrc 加 escAttr(封面URL来自第三方网关,原裸拼进
                       img src,恶意 picUrl 可注入属性/事件,存储型XSS);
             main.py: /api/config POST 增加键白名单(只接受 DEFAULT_CONFIG 声明的键),
                      并校验 music_path 必须为存在的目录且不能是文件系统根
                      (原 config.update(body) 全量覆盖,改 music_path="/" 后
                       _is_safe_path 以 / 为根,扫描/删除端点等于放开全盘);
             worker.py: 新增 is_safe_download_url(),_download_file 下载前校验
                      host 属于已知音乐CDN白名单且拒绝内网地址/非http(s)
                      (原 cover_url 前端直传即无条件 GET+follow_redirects,盲SSRF);
             netease.py: picUrl 校验为合法 http(s) 且长度<=512 才透传(第二道防线);
           日志红线:
             client.py: UBus nlp_result_get 成功分支 logger.info → debug。
                      原每 0.2s 轮询命中一次(代码注释自述"userprofile 无结果是常态"),
                      每设备每小时约 18000 条刷屏;新消息 INFO 由 monitor.py 统一输出;
           逻辑:
             monitor.py: 首次拉取为空时也置 _initialized(原直接 return 不置位,
                      设备启动时未说过话则之后第一条真实语音指令被当历史吞掉);
  0.0.90 - 全量代码审阅第三轮修复(安全+并发+性能,13个文件):
           安全:
             main.py: /api/lyrics/file 增加 _is_safe_path 校验(原可读取音乐库外任意
                      .lrc/.txt 文件,路径遍历);
             main.py: GET/POST /api/config 返回前脱敏(miot_token/miot_ssecurity/
                      miot_pass_token/_auth_lp_url/netease.cookie 置空,原接口一次性
                      泄露小米账号全部凭据);
             auth.py: poll_qr_result 校验 lp_url 域名(仅允许 xiaomi.com/mi.com,
                      原可被用来探测内网,SSRF);
             config.py: 配置文件写入后 chmod 0600(含小米凭据与网易云Cookie);
           并发与逻辑:
             token_refresh.py: 刷新失败改为连续3次才判定token失效(原一次网络超时就
                      永久置invalid,必须手动重登录才能恢复,"10秒后重试"是死代码);
             auth.py: login_with_password 修复 passToken 为 JSON null 时 str(None)
                      得到字符串"None"被持久化的问题;
             auth.py: poll_qr_result 的 GET 纳入 _cookie_lock(原与 exchange_token
                      并发清空cookie jar存在竞态);
             monitor.py+media_watcher.py+main.py: 新增 try_claim_query 原子认领,
                      语音指令双轨去重从"先检查后数秒才标记"改为入口原子认领,
                      消除双轨道并发重复执行(重复创建闹钟/孤儿定时器/播放互相打断);
             media_watcher.py: 状态机修复 — status回0时转回IDLE(原永不回IDLE导致
                      自适应降频永久失效);拦截冷却时间戳改为拦截完成时刷新(原被
                      拦截动作本身耗时吞掉);is_running 校验 task.done();
             monitor.py: is_running 校验 task.done()(循环意外退出后可重新拉起);
             worker.py: 同一首歌多任务并发下载加 per-path 锁(原两个协程同时写同一
                      .part文件互相截断);下载心跳每60秒刷新updated_at(原大文件超
                      60分钟被reset_stale误判为卡死,导致同任务并发执行两次);
                      _process_task 标记loading失败 return False(原裸return返回None);
                      歌单同步锚点仅在本轮无新任务时更新(原下载失败的歌曲永远不会
                      自动重试);
             main.py: logout/_do_restart_monitor 持有 _miot_init_lock 销毁/重建单例;
                      _enrich_playlist_metadata 锁内校验歌单身份(原仅校验长度,
                      await期间歌单被替换会把旧歌单元数据写进新歌单);
             main.py: 中文数字解析支持百(一百零五=105,原返回15);晚上12点解析为
                      午夜0点(原被当成正午12点);
             main.py: 智能睡眠定时支持循环模式(单曲循环用播放进度超时长判定本曲
                      结束;列表循环用专辑内曲目重复出现判定播完一轮);
             aggregate.py: 酷我结果仅在有播放URL时+20分(原无URL也加分,会压过
                      有URL的网易云结果);
           性能(事件循环阻塞):
             scanner.py: 目录遍历(rglob+stat)与缓存JSON写入放入线程;全量拷贝
                      deepcopy改浅拷贝(歌曲为纯平dict);新增get_song_by_filepath;
             main.py: 删除接口文件删除/os.walk/批量remove放入线程;封面缓存清理
                      节流+线程化;封面提取改临时文件+原子替换(防并发读到半截图);
                      disk_usage线程化;删除歌曲改用remove_by_filepath(原
                      get_songs(limit=5000)[idx]超5000首越界且idx会失效);
             scanner.py: 歌词目录缓存加60秒TTL(原永不失效,新放.lrc永远匹配不到);
                      惰性校验失败后5分钟退避(原每次API请求都触发全量重扫);
             lyrics.py: 歌词解析按mtime/size缓存(原歌词进度接口每次轮询都重新
                      读盘+解析+多编码尝试);
             worker.py: 歌单同步的本地搜索放入线程;
             client.py: userprofile API 连续失败5次后冷却5分钟直接走UBus(原0.2s
                      轮询下持续失败时请求量翻倍+日志刷屏);
  0.0.89 - 语音指令管理接入正则指令(9类F5/F14指令可见可禁用+旧配置自动升级):
           问题1(main.py 正则指令不在voice_commands中): F5睡眠定时/F14 seek/歌手播放等9类指令
                 由main.py正则直接匹配,不在voice_commands配置中,前端管理界面看不到;
           修复1: config.py/voice.py添加9类指令条目(sleep_timer/sleep_timer_end_song/
                 sleep_timer_end_album/cancel_timer/query_current_song/seek_forward/
                 seek_backward/seek_start/play_artist),关键词用于展示,实际匹配走正则;
           修复2: main.py添加_is_voice_cmd_enabled辅助函数,各正则块前检查对应type的enabled,
                 用户可在前端管理界面禁用某类正则指令;
           修复3: _init_voice_engine添加版本升级逻辑,自动补充旧配置中缺失的新增指令type,
                 补充后立即持久化避免每次启动重复补充;
           修复4: index.html编辑/新增下拉菜单添加create_alarm和9类正则指令选项,
                 setDefaultParam添加sleep_timer_end_song/end_album默认参数;
  0.0.88 - v0.0.87新增/修改文件深度审阅修复+三轮深度复审(P0/P1定时器/seek+P2惰性校验/并发/正则/锁+P3清理):
           问题1(main.py P1 F5智能定时器暂停误触发): _sleep_timer_smart 中
                 if not current or not play_state.is_playing: break 会在用户暂停时
                 误判为播放结束，立即执行stop_all_media强制停止;
           修复1: 区分暂停和停止 — 暂停时 _play_start_time 保留(>0)，停止时被清零(==0)，
                 改为 if not current or (not is_playing and _play_start_time==0): break;
           问题2(main.py P1 F5智能定时器finally竞态): 定时器A触发停止执行try块期间
                 用户启动定时器B(设置新全局变量)，A的finally清空B的状态;
           修复2: finally中检查 _sleep_timer_task is my_task(当前task)，
                 只在仍是活跃task时才清理，避免清清新task的状态;
           问题3(main.py P1 F5智能定时器task检测错误): if _sleep_timer_task is None: return
                 当新task替换旧task时 _sleep_timer_task 非None(指向新task)，旧task继续运行;
           修复3: 改为 if _sleep_timer_task is not my_task: return，用current_task比较;
           问题4(main.py P1 F14 seek方向反义词): 快进组正则含"向后"(应后退)，
                 后退组正则含"向前"(应快进)，方向完全反了;
           修复4: 快进组改为(快进|前进|向前)，后退组改为(后退|倒退|回退|向后);
           问题5(main.py P0 F14 seek方法不存在): 代码调用 miot_client.player_seek()
                 但 client.py 中方法名是 seek()，player_seek 不存在，F14 seek功能完全不可用;
           修复5: player_seek 改为 seek，同时 _ubus_request 改为公开的 get_player_status;
           问题6(scanner.py P2 B13死代码): _cache_validated 三处赋值但从未读取，
                 惰性校验逻辑未实现，缓存中已删除文件的歌曲会一直存在到下次全量scan;
           修复6: 实现_ensure_validated()方法，首次读取时触发后台scan异步校验，
                 在iter_songs/get_songs/get_index_by_filepath/search中调用;
           问题7(aggregate.py P2 网易云URL串行获取): for r in netease_result[:3] 串行
                 获取URL，每次最长10s，最坏3×10s=30s，而酷我通常1-2s返回;
           修复7: 改为asyncio.gather并发获取3个候选URL;
           问题8(main.py P2 F14播放XX的歌正则过宽): 播放(.+?)的(?:歌|歌曲|音乐|曲子)
                 会匹配"播放我的歌""播放你的歌""播放一些歌"等常见短语;
           修复8: 添加 _ARTIST_BLACKLIST 排除代词/形容词 + len>=2 最小长度检查;
           问题9(main.py P2 F14歌手播放锁外修改): is_playing 和 _play_start_time
                 在 _play_lock 外修改，与 B9 修复的 api_player_next/prev 同类竞态;
           修复9: is_playing 和 _play_start_time 移入 async with _play_lock;
           问题10(main.py P2 O1压制效果退化): _smart_stop 在 status=0 时不发 stop，
                 小爱版可能从0→1过渡期短暂出声，用户明确要求"不接受任何出声风险";
           修复10: 回退为无条件 stop(放弃O1优化)，恢复每0.3s无条件发 light_stop;
           问题11(main.py P3 F14 seek调用私有方法): miot_client._ubus_request 是私有方法;
           修复11: 改用公开的 get_player_status(已合并到问题5修复);
           问题12(main.py P3 _app_start_time声明在使用点之后): 代码组织混乱;
           修复12: 声明移到 api_stats_dashboard 函数定义之前;
           问题13(plugin_manager.py P3 访问私有_providers): search_with_plugins
                 直接访问 plugin_manager._providers;
           修复13: 改用 get_all_providers() 公开方法;
           问题14(plugin_manager.py P3 load_plugin只加载第一个Provider): return True
                 立即退出循环，一个插件模块定义多个SearchProvider子类时后续被忽略;
           修复14: 改为 loaded_any 标志收集所有Provider，循环结束后返回;
           问题15(tracker.py P3 死finally:pass): update_task_format 中 try/finally:pass
                 无任何操作;
           修复15: 删除无用的 try/finally 包装;
           问题16(netease.py P3 verify_cookie注释错误): 注释"总超时15秒"实际是每端点15s，
                 3个端点最坏45s;
           修复16: 注释改为"每端点超时15秒";
           问题17(main.py P0 F14 seek进度解析错误-第二轮审阅发现): 代码用
                 data.get("playPos",0) 获取当前进度，但 playPos 不在 data 层级，
                 实际嵌套在 data.info JSON 字符串的 play_song_detail.position 中(毫秒)，
                 data.get("playPos",0) 恒返回0，seek 总是从开头跳转 seconds 秒;
           修复17: 改用 _parse_player_info(progress_resp) 解析 UBus 响应中的嵌套 JSON，
                 正确取 position(ms→s转换) 后加 seconds;
           问题18(main.py P1 F5智能定时器_sleep_timer_remaining未清理-第三轮审阅发现):
                 智能定时器finally块未清零 _sleep_timer_remaining，语音指令启动智能定时器时
                 也不重置该值，前端轮询可能读到上一次 duration 模式的残留值;
           修复18: 智能定时器finally块添加 _sleep_timer_remaining=0，
                 语音指令启动智能定时器(end_of_song/end_of_album)和取消定时器时也置0;
           问题19(main.py P2 _ARTIST_BLACKLIST不完整-第二轮审阅发现): 初始黑名单
                 缺少"这首""那首""这些""那些"等常见短语，仍可能误匹配;
           修复19: 扩展黑名单，补充"这首""那首""这些""那些""哪些""大家""全部""所有""各种";
           问题20(main.py P3 冗余global声明-第三轮审阅发现): F5智能定时器语音指令路径
                 同一函数作用域内有两处相同的 global 声明;
           修复20: 删除冗余的 global 声明，保留函数开头的一处;
  0.0.86 - 全代码库审阅修复(P0崩溃+P1竞态/死代码+P2重复代码/并行化+P3清理):
           问题1(auth.py P0崩溃): _cookie_lock = asyncio.Lock() 使用了 asyncio，
                 但文件未 import asyncio，main.py 模块级实例化 MiAuth() 时必抛 NameError，
                 扫码登录功能完全不可用;
           修复1: auth.py 导入区添加 import asyncio;
           问题2(main.py P1 volume竞态): 语音指令 set_volume 分支 play_state.volume = vol
                 在 _play_lock 外修改，与 API 端点(锁内修改)并发时存在竞态;
           修复2: play_state.volume = vol 移入 async with _play_lock;
           问题3(hardware.py P1死代码): needs_music_api/needs_mp3 恒返回 True，
                 auto_music_api 配置项的 if auto_api: if needs_music_api() 嵌套冗余;
           修复3: hardware.py 保留函数作扩展点但更新注释说明当前恒 True;
                 main.py 两处 if auto_api: if needs_music_api() 简化为
                 if auto_api and needs_music_api() 单行条件;
           问题4(main.py P1误导日志): lifespan 中 start_refresh_loop(miauth) 是 no-op
                 (v0.0.47 改纯被动401模式)，但日志输出"token 自动刷新任务已启动"误导用户;
           修复4: 移除 lifespan 和两处登录成功路径中的 start_refresh_loop/record_token_created
                 no-op 调用及误导日志，保留 reset_token_invalid 实际有效调用;
           问题5(main.py P2代码重复): _on_voice_message 中 play_song 和 set_play_mode
                 两个分支的在线播放逻辑(搜索+URL处理+代理+stop等待+play_music_url)
                 约90行代码几乎完全重复;
           修复5: 提取 _play_online_song 共享函数，统一两种返回结构(单dict/list)处理，
                 两处调用简化为 3 行调用 + 锁内状态更新;
           问题6(worker.py P2串行下载): _download_cover 顺序下载专辑封面和歌手头像
                 (同一 URL 下载到两个路径)，串行执行浪费时间;
           修复6: 用 asyncio.gather 并行下载两个目标，失败时区分位置记录日志;
           问题7(main.py P2 config.set连续调用): get_qr 和登录成功路径连续两次
                 config.set() 不断重置防抖定时器;
           修复7: 改为 config.update({}) 单次调用，与 set() 行为一致(防抖合并);
           问题8(main.py P2 iter_songs双遍扫描): 外部播放检测中
                 bool(scanner.iter_songs()) + enumerate(scanner.iter_songs())
                 两次深拷贝整个歌曲列表;
           修复8: 合并为单次 songs_snapshot = scanner.iter_songs() 复用;
           问题9(client.py P3重复函数): _generate_device_id() 与 auth.py 中的版本重复;
           修复9: 删除 client.py 底部 _generate_device_id，顶部添加 import uuid，
                 调用点内联 str(uuid.uuid4()).replace("-", "");
           问题10(index.py P3死代码): music/index.py 的 SongIndex/SongEntry/ScoredSong/
                 fuzzy_score/levenshtein_distance 从未被任何文件导入使用;
           修复10: 删除整个 index.py 文件;
           问题11(main.py P3 O(n)深拷贝): _fix_play_state_after_delete 批量删除分支
                 构建 {s.get("filepath") for s in scanner.iter_songs()} 完整集合
                 做存在性检查，O(n) 深拷贝整个列表;
           修复11: 改用 scanner.get_index_by_filepath(filepath) is None，
                 内部直接遍历 self._songs(不深拷贝)，找到即返回;
           问题12(main.py P3 alarm sleep过长): _alarm_loop 的 asyncio.sleep(wait_seconds)
                 可能长达 24 小时，任务取消信号响应延迟;
           修复12: wait_seconds = min(wait_seconds, 3600)，每小时醒来检查取消信号;
  0.0.85 - P2/P3深度审阅修复voice/config/scanner模块(配置缺失/防抖/缓存路径/路径解析一致性):
           问题1(config.py create_alarm在DEFAULT_CONFIG中缺失): voice.py定义了create_alarm
                 指令(关键词"设置闹钟"等), 但config.py的DEFAULT_CONFIG["voice_commands"]
                 只含14条不含create_alarm; 从配置文件加载时该指令缺失, 用户说"设置闹钟"无法匹配;
           修复1: DEFAULT_CONFIG["voice_commands"]添加create_alarm条目;
           问题2(config.py update()无防抖): set()用_schedule_save(500ms防抖合并),
                 update()直接_save()同步写入, 高频调用时每次写文件, I/O压力;
           修复2: update()改为_schedule_save(), 与set()行为一致;
           问题3(config.py _save临时文件名不唯一): path.with_suffix(".tmp")固定为config.tmp,
                 多实例并发_save时tmp文件互相覆盖(虽os.replace原子, 但写入过程可能读到不完整tmp);
           修复3: 改为pid+毫秒时间戳唯一临时文件名, 参照scanner.py模式;
           问题4(config.py全局_config_save_timer多实例冲突): _config_save_timer是模块级全局变量,
                 多个ConfigManager实例共享同一timer, 一个实例的_schedule_save会取消另一个实例的待执行保存;
           修复4: _save_timer和_save_lock改为实例变量(__init__中初始化),
                 每个实例独立防抖, 互不影响;
           问题5(scanner.py CACHE_FILE硬编码): CACHE_FILE="/data/songs_cache.json"不可配置,
                 config.py和worker.py都用env var覆盖, scanner.py缺乏同样灵活性;
           修复5: CACHE_FILE改为os.environ.get("SCANNER_CACHE_FILE", ...), 支持环境变量覆盖;
           问题6(scanner.py scan_new不更新_scan_time): scan()设置_scan_time, scan_new()不设置;
                 get_stats()返回的last_scan停留在上次全量扫描时间, 误导用户;
           修复6: scan_new在锁内更新_scan_time=time.time(), 与scan()模式一致;
           问题7(scanner.py scan_new路径解析与scan不一致): scan处理Disc/CD中间目录、
                 parts[0]空值检查、" - "分隔的album_path, scan_new都不处理;
                 同一文件全量扫描和增量扫描得到不同artist/album/封面路径;
           修复7: 提取_build_song_metadata共享方法, scan和scan_new都调用它,
                 消除路径解析逻辑重复和不一致;
           问题8(scanner.py _load_cache误设_scan_time): _load_cache中self._scan_time=time.time(),
                 但只是从缓存加载未执行扫描, last_scan显示为启动时间而非最后扫描时间;
           修复8: 移除_load_cache中的_scan_time赋值, _scan_time只在scan()/scan_new()实际扫描后设置;
           问题9(voice.py注释指令数量错误): 注释写"12条规则"但实际15条;
           修复9: 注释从12改为15;
           问题10(scanner.py iter_songs返回类型标注不精确): 标注为裸list, 应为list[dict];
           修复10: 改为list[dict];
  0.0.84 - P2深度审阅修复download模块(同步写入/格式fallback/默认值/part清理):
           问题1(_download_file同步写入阻塞事件循环): f.write(chunk)是同步阻塞I/O,
                 httpx aiter_bytes()虽然异步yield chunk, 但每个chunk的write仍阻塞;
                 FLAC 30MB文件约470次write, 慢盘/网络文件系统下每次write可能10-100ms,
                 累积阻塞可达数秒, 期间事件循环完全停滞(其他协程无法执行);
           修复1: 引入256KB write_buffer, 累积到阈值后通过asyncio.to_thread批量写入,
                 减少线程调度次数(470次→~120次)的同时不阻塞事件循环;
                 剩余缓冲在循环结束后flush;
           问题2(格式fallback不更新format_type导致扩展名不匹配):
                 kuwo fallback选了fmt.url但format_type保持原值(如flac),
                 netease FLAC不可用时降级请求mp3但format_type仍为flac;
                 下游ext = format_type if format_type in ("flac","mp3","wav") else "mp3"
                 导致mp3内容保存为.flac扩展名, 播放器/扫描器误判格式;
           修复2: kuwo/netease两处fallback路径在选定实际URL后同步更新format_type=fmt.type/mp3,
                 确保文件扩展名与实际音频内容一致;
           问题3(无.part文件启动清理): worker启动只调reset_stale_loading_tasks重置DB状态,
                 不清理文件系统残留的.part文件; 容器SIGKILL/崩溃/重启时.part文件永久残留,
                 长期累积占用磁盘空间;
           修复3: 新增_cleanup_orphaned_part_files函数, os.walk扫描music_path下所有.part文件并删除,
                 在download_worker启动时通过asyncio.to_thread调用(os.walk同步阻塞);
           问题4(tracker get_waiting_tasks默认limit=2): get_tasks默认limit=50,
                 get_waiting_tasks默认limit=2, 25倍不一致; worker虽显式传limit=10,
                 但默认值过小会误导其他调用方, 且与worker.py注释"DB查询limit放大"矛盾;
           修复4: get_waiting_tasks默认limit从2改为10, 与worker显式调用一致;
  0.0.83 - P2深度审阅修复search模块(None返回/并发限制/并行化):
           问题1(kuwo _python_to_json返回None): 超长文本时return None,
                 但函数签名是->str, 调用方json.loads(None)抛TypeError(非JSONDecodeError),
                 except json.JSONDecodeError捕获不到, 异常向上传播;
           修复1: return ""替代None, json.loads("")正确抛JSONDecodeError被调用方捕获;
           问题2(kuwo search无并发限制): skip_formats=False(下载路径)时,
                 limit×5=50个并发HTTP请求同时发往mobi.kuwo.cn, 可能被限流/封IP;
           修复2: 新增_format_semaphore=asyncio.Semaphore(10),
                 _check_format用async with _format_semaphore包裹整个HTTP请求;
           问题3(kuwo get_artist_detail串行请求): 歌手歌曲和专辑列表两个独立HTTP请求串行,
                 用户等待时间=请求1+请求2;
           修复3: 改为asyncio.gather并发, 用户等待时间=max(请求1,请求2);
           问题4(netease get_artist_detail串行请求): 热门歌曲/详情/专辑三个独立HTTP请求串行,
                 每个请求内部可能遍历多个网关(每个10s超时), 最坏情况总延迟=3×10网关×10s=300s;
           修复4: 改为asyncio.gather并发, 总延迟降为1×网关遍历时间;
  0.0.82 - P2深度审阅修复engine模块(退避/窗口/冷却/异常):
           问题1(monitor _poll_loop无退避): _poll_all持续异常时每0.2s打印一条warning,
                 日志刷屏; media_watcher已有指数退避但monitor没有;
           修复1: _poll_loop添加backoff=min(backoff*2, 5.0), 成功时重置;
           问题2(OWN_PLAY_WINDOW 30s太长): mark_own_play在UBus响应后调用,
                 实际只需覆盖 URL请求+转码(5-8s)+缓冲(2-3s)≈10-12s;
                 30s窗口导致: 我们的歌曲播放10s后用户让小爱播放另一首,
                 0→1跳变时仍在窗口内,MediaWatcher误判为own_play不拦截;
           修复2: OWN_PLAY_WINDOW_SEC从30降到15;
           问题3(_last_intercept_at在非拦截场景被设置): own_play/no_query/already_handled
                 三种不拦截的路径都设置了_last_intercept_at,导致5s冷却期内
                 后续合法的原生播放被跳过(误冷却);
           修复3: 仅在实际拦截时设置_last_intercept_at,非拦截路径不设置;
                 own_play由is_own_play_recent去重,already_handled由is_query_handled去重;
           问题4(_on_playback_started异常被静默吞掉): _watch_device中
                 _on_playback_started调用在try块外,异常被asyncio.gather(return_exceptions=True)
                 静默捕获,不记录日志;
           修复4: 用try/except包裹,异常时logger.error记录;
  0.0.81 - P2深度审阅修复miot模块(60s假死/token失效/回调泄漏/回调重复):
           问题1(stop_all_media 60s假死): stop_all_media的6个UBus请求用wait_for(3.0)
                 包裹,若token过期全部401,第一个请求的handle_token_expired被3s timeout取消,
                 但_last_relogin_at已在获取锁前设置为now,导致后续60s内所有401被节流,
                 无法刷新token,服务假死60秒;
           修复1: _last_relogin_at从锁外"占位"改为锁内设置(_do_refresh之前),
                 并在CancelledError时重置为0,允许下次401立即重试;
                 _refresh_lock已确保并发串行化,无需锁外占位;
           问题2(handle_token_expired未检查_token_invalid): passToken已过期时
                 _token_invalid=True,但handle_token_expired仍尝试刷新,
                 浪费锁占用和网络请求;
           修复2: 函数入口检查_token_invalid,为True时直接返回False;
           问题3(close()未注销回调): client.close()只关闭httpx client,
                 未从token_refresh._client_callbacks注销self._on_token_refreshed,
                 重新初始化client时旧回调残留,token刷新时调用已关闭client的方法;
           修复3: close()中调用token_refresh.unregister_client_callback注销回调;
           问题4(register_client_callback无去重): 重新初始化client时
                 同一回调可能被重复注册(虽然close已注销,但防御性去重更安全);
           修复4: 注册前检查cb not in _client_callbacks;
           新增unregister_client_callback函数;
  0.0.80 - P2深度审阅修复main.py(锁/同步I/O/上限/竞态/防护):
           问题1(play_state多处未加锁): api_player_mode/api_player_playlist/api_player_volume/
                 _sleep_timer/_enrich_playlist_metadata修改play_state字段时未持_play_lock,
                 与语音指令并发修改时产生竞态(部分更新状态被API读取);
           修复1: 上述5处全部加async with _play_lock; _enrich_playlist_metadata锁内重新校验
                 real_index < len(play_state.playlist)(playlist可能在await期间被其他协程修改);
           问题2(_alarm_loop check-then-act竞态): playlist空检查+加载在锁外,
                 与并发指令竞态可能加载两次或读到部分更新;
           修复2: playlist加载+校验+播放全部移入_play_lock;
           问题3(_fix_play_state_after_delete未加锁): 同步函数修改play_state无锁,
                 且被async端点调用(3处),与其他play_state修改竞态;
           修复3: 改为async def + async with _play_lock, 3处调用方加await;
           问题4(同步文件I/O阻塞事件循环): _delete_song_by_filepath及artist/album删除端点
                 的shutil.rmtree是同步阻塞操作,大目录删除会卡住事件循环;
           修复4: shutil.rmtree全部用asyncio.to_thread包裹; _delete_song_by_filepath改async def;
           问题5(API limit参数无上限): api_search_online/api_music_songs的limit参数
                 无上限,恶意请求limit=999999可导致内存爆炸;
           修复5: api_search_online limit=min(max(limit,1),50);
                 api_music_songs limit=min(max(limit,1),1000);
           问题6(_suppress_native finally超时太短): asyncio.wait timeout=0.1s,
                 stop的UBus请求可能还没发出就被cancel,压制循环末尾的stop丢失;
           修复6: timeout从0.1改为2.0,确保stop请求完整发出;
           问题7(lifespan shutdown NameError): _download_task/_sync_task仅在启动成功时赋值,
                 若启动中途异常(lifespan yield前),shutdown代码_download_task.cancel()抛NameError;
           修复7: 在lifespan开头预声明_download_task/_sync_task=None,
                 shutdown加if is not None防护;
  0.0.79 - P1修复auth.py cookie jar竞态:
           问题: exchange_token与扫码登录(get_qr_code/poll_qr_result)共享同一httpx client,
                 并发清空cookie jar(client.cookies=httpx.Cookies())时互相破坏;
                 场景: 用户正在扫码(30s长轮询)时后台401触发exchange_token,
                 后者清空cookie jar导致扫码轮询cookie丢失,登录流程失败;
           修复: 为MiAuth添加_cookie_lock(asyncio.Lock),
                 get_qr_code/exchange_token/login_with_password三个方法
                 全部用async with self._cookie_lock包裹整个方法体,
                 确保cookie jar操作串行化;
                 login_with_password同时补加cookie重置(之前缺失);
  0.0.78 - P1修复tracker.py竞态 + worker.py三个问题:
           问题1(tracker.py add_task竞态): ON CONFLICT条件含'loading',
                 用户在任务正在loading时重新触发下载,会将loading重置为waiting,
                 导致worker A处理完成后设success,但任务已被改为waiting被worker B再次拉取,
                 重复下载+文件写入冲突;
           修复1: ON CONFLICT条件改为只允许从'error'状态重置,移除'loading';
           问题2(worker.py loading状态失败): update_task_status("loading")在try块外,
                 数据库临时不可用时抛异常,_process_task直接抛出,gather吞掉异常,
                 下一轮polling再次拉取同一任务,形成无限重试循环;
           修复2: 将update_task_status("loading")移入独立try块,失败时跳过该任务;
           问题3(worker.py 歌单同步不重试失败歌曲): add_task后立即record_sync,
                 下载失败的歌曲已在sync_history中,下次同步被跳过,永远不会重试;
           修复3: 移除立即record_sync,改为worker下载成功后调用_record_sync_if_needed,
                 失败歌曲下次同步时会重新add_task(ON CONFLICT从error重置为waiting);
  0.0.77 - P1修复netease.py三个严重问题:
           问题1(size类型崩溃): _build_quality_formats中l.get("size",0)>0假设size是数值,
                 若网关返回字符串型size(如"12345"或"")会抛TypeError,
                 导致search()/get_playlist_tracks()整体异常,单条坏数据让整批结果丢失;
           修复1: 抽取_has_size()辅助函数,校验isinstance(size,(int,float))后再比较;
           问题2(timeout失效): _netease_request和verify_cookie的client.post未传timeout参数,
                 调用方传入的timeout仅在首次创建client时生效,已存在client时被丢弃;
           修复2: client.post显式传timeout=timeout,与kuwo.py行为一致;
           问题3(verify_cookie 300秒阻塞): 3端点×10网关=30次串行POST,每次最长10s超时,
                 Cookie无效时调用方需等待~300秒,严重阻塞启动/校验;
           修复3: 改为网关间并发(asyncio.wait+FIRST_COMPLETED),总超时15秒,
                 任一网关成功即返回,最坏15秒而非300秒;
  0.0.76 - P0深度审阅修复(4个严重问题):
           问题1(client.py): _ubus_request在code!=0时仍返回dict,
                 所有调用方用`is not None`误判成功,导致播放失败被误认为成功;
           修复1: _ubus_request在code!=0时返回None,统一收口;
                 stop_all_media的success_count判断适配为`isinstance(r, dict)`;
           问题2(media_watcher.py): 解析失败20次后_paused_at未设置,
                 导致设备永久暂停(无法进入冷却重试分支);
           修复2: 解析失败分支也设置_paused_at,与网络异常分支对齐;
           问题3(media_watcher.py): 拦截回调全失败仍标记query已处理,
                 用户指令被永久丢弃;
           修复3: 仅当至少一个回调成功时才mark_query_handled,
                 全失败时不标记让轨道1兜底;
           问题4(player.py): 整个647行文件是死代码(无任何文件导入),
                 误导维护者,PlaylistManager/PlayState/PlayMode与main.py无关;
           修复4: 删除player.py;
  0.0.75 - 修复本地播放路径play_music_url往返期间小爱版启动(LET IT GO案例):
           问题: v0.0.74只修复了在线路径,但LET IT GO走的是本地播放路径;
                 日志证据: 14:31:20用户说话(answer="请欣赏试听版")
                 -> 14:31:22 stop_all_media完成 -> 14:31:22 play_music_url发出
                 -> 14:31:24 play_music_url响应(2秒空窗!)
                 这2秒内REPLACE_ALL还没生效,小爱版试听版启动;
           根因: 本地播放路径的注释"不需要压制循环"是错误假设,
                 play_music_url的UBus往返同样需要1-2秒,期间没有压制;
           修复: 本地播放路径也用_suppress_native上下文管理器包裹,
                 覆盖"等待stop_all_media + play_music_url往返"整个流程,
                 压制循环持续到play_music_url响应后才停止;
  0.0.74 - 修复play_music_url UBus往返期间小爱版启动(真正的空窗期根因):
           问题: v0.0.73后用户反馈问题依旧,日志分析13:47:29童年老家:
                 13:47:30 play_music_url发出(压制停止) -> 13:47:32 play_music_url响应(2秒!)
                 -> 13:47:33 设备请求proxy URL;
                 这2-3秒内压制已停止,REPLACE_ALL还没生效,小爱版在此期间启动;
           根因: v0.0.73把play_music_url放在with块外(退出后)执行,
                 压制循环在play_music_url发出前就停止了,
                 但play_music_url的UBus请求需1-2秒往返,期间没有压制;
           修复: 把play_music_url移进with块内执行,
                 压制循环持续到play_music_url响应后才停止;
                 stop的UBus响应(0.3-0.5s)比play_music_url(1-2s)快,
                 所以stop会在REPLACE_ALL之前到达音箱,不会停掉我们的播放;
           play_song和set_play_mode两处在线路径都重构为此模式;
  0.0.73 - 修复在线播放2秒延迟(_get_device_hardware缓存过期+finally gather等timeout):
           问题: v0.0.72后用户反馈问题依旧,日志分析发现13:25:51 stop_all_media完成
                 到13:25:53 play_music_url发出之间有2秒空窗期;
           根因1: _get_device_hardware调用_get_device_list(60s TTL缓存),
                 服务启动2分钟后缓存过期,需HTTP请求小米服务器获取设备列表(约2秒),
                 这2秒在with块内执行但压制循环的stop响应已回来,实际压制已停止;
           根因2: finally中await asyncio.gather(*all_stop_tasks)等待所有stop任务完成,
                 某些stop任务可能2秒timeout才完成,延迟play_music_url发出;
           修复1: _get_device_hardware添加永久缓存(_hardware_cache),
                 设备型号不会变,首次查询后永久缓存,避免重复HTTP请求;
           修复2: 在线路径并行获取hardware(hardware_task与search_by_keyword同时启动),
                 搜索完成后await hardware_task获取结果,不额外增加时间;
           修复3: finally的gather改为asyncio.wait(timeout=0.1)+取消未完成任务,
                 不等2秒timeout,play_music_url可提前2秒发出;
  0.0.72 - 修复favicon未使用设计logo + 在线播放空窗期小爱版先行:
           问题1(浏览器标签页图标): index.html无<link rel="icon">标签,
                 浏览器使用默认图标而非设计的musicnest-logo;
           修复1: index.html添加SVG+PNG favicon link,
                 main.py新增/favicon.ico路由返回musicnest-logo.png;
           问题2(放很多NAS没有的歌先放小爱版): _suppress_native_during_search
                 的压制循环在搜索完成时就停止,但之后还有3-5秒空窗期
                 (URL处理+等待stop_task+获取hardware),小爱版在此期间异步启动;
           修复2: 将_suppress_native_during_search重构为@asynccontextmanager
                 _suppress_native上下文管理器,压制循环覆盖"搜索+URL处理+
                 等待stop+获取hardware"整个流程,退出with块后才发送play_music_url;
                 play_song和set_play_mode两处在线路径都重构为此模式;
  0.0.71 - 修复语音指令在线播放竞态+状态污染,netease共享连接池:
           main.py:
             H1 play_song在线路径play_state修改(playlist/current_index/device_id/duration)
                全部移入_play_lock,与set_play_mode/本地播放路径一致防竞态;
                之前仅is_playing在锁内,playlist等4字段在锁外,API并发读取会读到部分更新状态;
             H2 play_song在线路径URL为空时不再污染play_state:
                之前先修改play_state再校验URL,URL为空时playlist已被替换为[无URL歌曲],
                导致/api/player/state返回错误列表(用户感知为"播放列表乱掉");
                修复:先校验URL可用性,确认可用后才修改play_state;
             H3 api_player_play的playlist赋值移入_play_lock:
                之前playlist=songs在锁外,与语音指令并发修改时产生竞态;
           netease.py:
             M1 新增共享httpx客户端(_get_client/close_client),
                _netease_request和verify_cookie复用连接池,
                歌单同步千首歌时避免TCP连接堆积(参照kuwo.py模式);
             main.py lifespan关闭时调用netease.close_client();
  0.0.70 - 修复设备端超时日志爆炸和token失效后疯狂401:
           client.py: UBus code=100(设备端读取超时)日志降级为DEBUG，
                      其他错误截断data至200字符避免Java堆栈污染日志;
           token_refresh.py: 新增_token_invalid标志，passToken刷新失败时置位，
                             is_token_invalid()/reset_token_invalid()供外部查询/重置;
           monitor.py: _poll_loop检查token失效标志，失效时暂停轮询每30秒检查重登录;
           media_watcher.py: _watch_loop同样检查token失效标志暂停轮询;
           main.py: 两处登录成功路径调用reset_token_invalid()恢复轮询;
  0.0.69 - 第二轮深度代码审阅修复:
           main.py:
             H1 _on_voice_message的play_song/next/previous/stop/play_playlist/set_play_mode
                分支修改play_state时加_play_lock，与API端点一致防竞态;
             H4 _alarm_loop修改play_state加_play_lock;
             H5 _smart_resume_playback修改play_state加_play_lock;
             H3 _transcode_status/_transcode_locks新增上限500条目清理
                (_cleanup_transcode_status_index)，防大曲库内存泄漏;
             H2 tracker函数全部改为await调用(16处);
             M1 新增共享_proxy_client连接池(api_music_proxy复用);
             M6 scanner.search全部改asyncio.to_thread(5处，防阻塞事件循环);
             M7 新增封面缓存清理(_cleanup_cover_cache，上限200MB);
             M5 删除未使用的Counter导入和playlist_sync_worker死代码;
             M10 删除_parse_cn_number中200-900的死分支;
             L2 提取_delete_song_by_filepath函数，移除_FakeReq hack;
             L3 os.rename统一为os.replace;
             L4 _parse_alarm_from_query合并重复正则为_apply_period+_try_pattern;
             L5 api_playlist_create删除冗余的第二次config.get;
           config.py:
             M2 set()改防抖保存(_schedule_save 500ms)+flush_save+atexit注册;
           tracker.py:
             H2 新增_async_wrap装饰器，16个公开函数全部async化;
           worker.py:
             H2 tracker调用全部加await(16处);
             M3 _download_file移除逐chunk线程池写入(直接同步write);
             M8 删除netease_download_url函数内重复导入;
           monitor.py:
             M4 mark_query_handled移除break，标记所有匹配项防重复处理;
  0.0.68 - 全代码库深度审阅修复(CRITICAL 7 + HIGH 15 + MEDIUM 30 + LOW 30):
           main.py:
             C1 play_state加asyncio.Lock防并发竞态(播放列表大BUG根因);
             C2 压制循环孤儿stop任务用gather等待全部完成(先播小爱版根因);
             C3 set_play_mode的argument.strip()对None崩溃(循环播放不切换根因);
             C4 ffmpeg/ffprobe子进程异常时kill防孤儿;
             C5 _play_on_device优先用song_index取歌;
             C6 _create_background_task加强引用防GC;
             C7 _pause_elapsed切歌后重置;
             C8 _transcode_locks字典清理;
             C9 mark_query_handled提前调用防重复拦截;
             C10 artist_cover/album_cover路径遍历校验;
             C11 _transcode_status跨await用get防KeyError;
             C12 闹钟用局部变量不覆盖device_id;
             M1-M6 SHUFFLE上一首/循环检测/日志/LRU/stem.replace/字段语义;
           engine:
             C1 OWN_PLAY_WINDOW_SEC从60降到30(只播放小爱版根因);
             H1 is_query_handled窗口对齐30秒;
             H2 _watch_loop异常退避防刷屏;
             M1 连续失败60秒冷却后恢复;
             M2 per-device预热标志;
             player异常时await stop()同步设备;
             voice create_alarm优先级+idx优先匹配;
           miot:
             C1 token_refresh并发刷新加Lock+入口占位(passToken风控根因);
             C2 UBus code!=0添加warning日志;
             C3 mark_own_play清理过期项+空device_id返回False;
             C4 exchange_token清空cookie jar;
             C5 auth添加set_device_id方法;
             H1-H6 节流重试/异常日志/连接池/success_count/json解析;
           search:
             C1 kuwo N_MINFO字段名修复(搜索延迟根因);
             C2 _parse_nminfo支持=分隔符+APE/192K映射;
             C3 netease搜索去掉双重遍历(搜索卡17分钟根因);
             C4 verify_cookie删除误判阶段2/3;
             H1-H6 close_client锁/duration解析/封面URL抽取/search_all超时;
           scanner+config:
             C1 config deepcopy防DEFAULT_CONFIG污染;
             H1 scan与remove竞态修复(已删除歌曲复活根因);
             H2 set/update深拷贝入参;
             M1-M4 返回deepcopy/路径校验/缓存一致性/tmp唯一文件名;
             新增reload_cache()供worker刷新;
           worker+tracker:
             C1 下载原子写入+阈值按格式;
             C2 stale reset周期调用+60分钟阈值;
             H1 删除fallback到results[0](下载错歌根因);
             H2 ID3标记文件防永久跳过;
             H3 set_scanner_ref共享scanner实例(重复下载根因);
             H4-H6 add_task回查/RLock/DB迁移;
           前端:
             H1 进度条拖动去抖(只在释放时seek);
             H2 音量滑块去抖;
             H3 播放列表签名含歌曲内容(等长替换不刷新根因);
             H4 random模式图标映射;
             M1-M7 转码超时/切歌停止轮询/scrollIntoView优化/duration=0/暂停不重置/双重渲染;
             L1-L5 onclick转义/closeMenu清理/播放防抖/变量重命名;
  0.0.67 - 修复转码文件膨胀3倍(封面图) + MediaWatcher误判窗口 + 压制循环请求积压:
           问题1(白龙马先播小爱版): 压制循环每0.3秒发stop_all_media(6个UBus请求),
                 每秒20个请求+2秒响应延迟=请求积压,stop无法及时到达音箱;
                 修复1: _suppress_native_during_search改用轻量stop(只发1个UBus请求),
                       避免请求积压,0.3秒间隔不变;
           问题2(只播放小爱版/LET IT GO): mark_own_play的10秒窗口太短,
                 转码5秒+音箱请求URL延迟14秒=19秒,超过窗口后MediaWatcher误判为原生播放;
                 RECENT_QUERY_WINDOW_SEC=5秒也太短,query过期后MediaWatcher不拦截;
                 修复2: OWN_PLAY_WINDOW_SEC从10秒增加到60秒,
                       RECENT_QUERY_WINDOW_SEC从5秒增加到30秒;
           问题3(停几秒再继续播放): 转码比特率293kbps(目标96k),文件11.4MB(预期3.9MB);
                 根因: FLAC文件包含封面图(embedded artwork),ffmpeg默认把封面图
                       编码进MP3的ID3标签(APIC frame),导致文件膨胀3倍;
                 修复3: ffmpeg命令加-vn跳过视频流+封面图,
                       加-ar 44100 -ac 2明确采样率和声道;
                 缓存失效: 旧缓存文件名{hash}.mp3改为{hash}_v2.mp3,
                       旧错误缓存不会被命中,会重新用正确参数转码;
  0.0.66 - 修复单曲循环进度条不归零 + 转码缓存清理索引 + 压制循环提速:
           问题5(循环播放第二遍进度条不归零): 单曲循环时current_index不变,
                 前端songChanged=false不重启进度轮询;pollProgressApi"只往前推不后退"
                 导致apiPos回到0时localPosition仍停在duration;
                 修复5a(前端): pollProgressApi检测apiPos<localPosition-3时重置localPosition
                       (单曲循环/上一首/手动切歌都能处理);
                 修复5b(前端): localTimer到达duration末尾时立即拉一次API,快速检测循环;
                 修复5c(后端): /api/player/progress检测elapsed>=duration-2且position=0时
                       重置_play_start_time,本地计时归零;
           问题6(清理转码缓存未清理索引): _cleanup_transcode_cache只删文件,
                 _transcode_status字典中对应file_hash条目残留;
                 修复6: 删除文件时从p.stem提取file_hash,pop _transcode_status对应条目;
           问题7(压制循环间隔): 用户要求从0.5秒改成0.3秒;
                 修复7: _suppress_native_during_search的asyncio.sleep(0.5)改为0.3;
  0.0.65 - 修复在线播放先播小爱版 + 播放模式语义 + 转码缓存持久化 + 列表自动滚动:
           问题1(白龙马先播3秒小爱版): play_song/set_play_mode在线路径,stop_all_media后
                 到play_music_url之间有搜索空窗期(1-2秒),小爱版异步启动并播放;
                 修复1: 新增_suppress_native_during_search函数,搜索期间每0.5秒
                       fire-and-forget一次stop_all_media持续压制小爱版;
                       搜索完成后await最后一个stop完成(确保stop在play之前到达音箱),
                       然后立即play_music_url(REPLACE_ALL)接管;
                       play_song和set_play_mode在线路径都用此函数包裹搜索;
           问题2(循环播放let it go web图标不更新): "循环播放"映射到LIST_LOOP(列表循环),
                 但用户期望单曲循环;voice.py中"循环播放"→param="loop";
                 修复2: set_play_mode处理中,若param="loop"且arg非空(带歌曲名),
                       改为param="single"(SINGLE_LOOP);"循环播放"(不带歌曲名)仍为列表循环;
           问题3(转码缓存每次重头转): TRANSCODE_CACHE_DIR在/tmp,容器重启后丢失;
                 修复3: 转码缓存目录从/tmp/musicnest_transcode改到/data/musicnest_transcode
                       (持久化路径,容器重启不丢失);
                 说明: MP3源文件已免转码(_play_on_device和/api/music/play都判断.endswith('.mp3'));
           问题4(播放列表高亮项不自动滚动): renderPlaylistPanelFromState渲染后无scrollIntoView,
                 歌曲多时需手动滑动很久才能看到当前播放;
                 修复4: 渲染后查询li.current元素,scrollIntoView({block:'center'})居中显示;
  0.0.64 - 修复播放列表大BUG(语音指令与web界面不同步) + 起风了播放中断诊断:
           问题1(起风了播放几秒后停止几秒才继续): 转码文件11.4MB/96kbps≈16分钟,
                 日志显示22:35:22和22:35:23两次206请求,疑似比特率异常或Range重连;
                 修复1(诊断): _ensure_transcode_cached添加ffprobe源文件时长探测+
                       转码完成后实际比特率计算日志(>120kbps时WARNING告警),
                       用于下次测试确认转码参数是否正确生效;
           问题2(语音切换播放模式web图标不更新): updatePlayerUI在!hasSong&&!is_playing时
                 early return,mode图标更新代码在该return之后,无歌曲在播时图标不更新;
                 修复2(前端): 新增updateModeIcon()函数,在fetchPlayerState()中无条件调用,
                       不依赖updatePlayerUI执行路径;新增PLAY_MODE_ICONS/PLAY_MODE_TITLES映射;
           问题3(语音控制的播放未更新web播放列表): 双根因,
                 根因3a(前端): 播放列表面板只在点击展开时拉取一次,5秒轮询fetchPlayerState不刷新面板;
                 修复3a(前端): 新增_lastPlaylistSignature变量+renderPlaylistPanelFromState(),
                       fetchPlayerState检测playlist长度/current_index/mode变化且面板已展开时自动刷新;
                 根因3b(后端): set_play_mode在线播放路径完全未更新play_state.playlist/current_index/device_id,
                       导致/api/player/state返回旧播放列表;
                 修复3b(后端): set_play_mode在线路径构造song_dict并完整更新play_state
                       (playlist/current_index/device_id/duration);
           问题4(播放列表整体大BUG): set_play_mode本地播放路径缺少play_state.device_id设置;
                 _play_on_device不调用mark_own_play,导致next/prev/play_playlist等指令期间
                 MediaWatcher可能误拦截自己的播放;
                 修复4a(后端): set_play_mode本地路径补全play_state.device_id;
                 修复4b(后端): 将mark_own_play移入_play_on_device函数内部,统一覆盖所有调用路径
                       (voice command/next/prev/web UI);
                 修复4c(后端): 语音指令处理函数末尾添加全局mark_query_handled,
                       覆盖所有非play_song分支(防止MediaWatcher反查到未处理query重复触发拦截);
           简化: refreshPlaylistPanel复用renderPlaylistPanelFromState避免重复请求;
  0.0.63 - 修复MediaWatcher误判机制(用mark_own_play替代mark_query_handled提前):
           v0.0.62问题: mark_query_handled提前后,MediaWatcher在is_query_handled=True时
                 直接跳过,导致小爱版网易云试听版的异步启动无法被MediaWatcher拦截;
           根因: mark_query_handled只标记"query已被处理",但VoiceCmd处理期间_play_on_device
                 需1-2秒,这期间小爱版可能异步启动,MediaWatcher应作为第二道防线拦截;
           修复: 回滚mark_query_handled到_play_on_device之后调用(原位置),
                 改为在_play_on_device之前调用mark_own_play(标记最近自己触发播放);
                 MediaWatcher的is_own_play_recent检查(10秒窗口)会返回True,跳过拦截;
                 mark_own_play覆盖整个_play_on_device执行时间(1-2秒)+转码等待时间;
  0.0.62 - 修复MediaWatcher重复拦截导致先播小爱版再播我们的版本:
           根因: mark_query_handled 在 _play_on_device 之后才调用,
                 但 UBus 请求需1-2秒,期间 MediaWatcher 检测到原生播放,
                 检查 is_query_handled 返回 False(还没标记),触发重复拦截;
                 拦截回调又调用 VoiceCmd 处理流程,导致重复 stop+play;
           日志证据: 起风了被处理两次(22:10:32 和 22:10:34),两次本地播放;
           修复: mark_query_handled 提前到 _play_on_device/play_music_url 之前调用,
                 MediaWatcher 检查时就知道 query 已被处理,跳过拦截;
  0.0.61 - 回滚边转边播(音箱不支持无Content-Length流式响应) + 降到96k:
           问题1(边转边播失败): L05C音箱不支持无Content-Length的StreamingResponse,
                 5-7秒断开重连,每次重连又启动新转码,.part文件被删除,永远生成不了.mp3缓存;
                 日志证据: 22:11:30到22:12:54,84秒内转码12次,每次都是"边转边播开始"+"首块数据已输出";
           修复1: 回滚到v0.0.59的预转码+FileResponse方案(带Content-Length,支持Range);
                 恢复_play_on_device的fire-and-forget预热;
                 首次转码5-8秒延迟,但播放不会中断;后续缓存命中秒开;
           修复2: 比特率128k→96k,转码速度提升约25%,缓解5-8秒空窗期;
           保留: v0.0.60的set_play_mode stop_task/KeyError修复;
  0.0.60 - 边转边播(流式传输) + 修复set_play_mode的stop_task/KeyError bug:
           修复1(边转边播): 预转码整个文件需5-9秒,这期间音箱没声音,小爱版插进来;
                 改为 ffmpeg -f mp3 pipe:1 输出到stdout,StreamingResponse边读边输出;
                 1秒内首块数据到达音箱,音箱立即开始播放;
                 同时写一份到.part文件,完成后rename到.mp3作为缓存;
                 缓存命中时返回FileResponse(带Content-Length,支持Range);
                 移除_play_on_device的fire-and-forget预热(避免与流式转码冲突);
           修复2(stop_task UnboundLocalError): set_play_mode分支引用了stop_task,
                 但它只在play_song分支定义;改为stop_task2独立变量;
           修复3(KeyError: 0): kw_result["data"]可能是空list或非list,
                 改为isinstance(list) and len>0检查;
  0.0.59 - 修复转码416反复重试(原子写入) + 循环播放歌曲名识别:
           修复1(416根因): ffmpeg创建输出文件但还在写入时,os.path.isfile()返回True但文件不完整;
                 HTTP端点返回不完整文件,音箱Range超出→416反复重试8秒;
                 日志证据: 21:42:12预转码开始, 21:42:13"缓存命中"但416, 21:42:20预转码完成;
                 修复: ffmpeg输出到xxx.mp3.part,完成后os.rename到xxx.mp3;
                 xxx.mp3存在=转码完成,不会读到不完整文件;
           修复2(循环播放XXX): "循环播放LET IT GO"被识别为set_play_mode(循环播放4字符>播放2字符);
                 只切换模式没播放歌曲,用户说"没有声音";
                 修复: set_play_mode处理中,若argument非空(歌曲名),切换模式后播放该歌曲;
                 支持本地和在线两种路径,遵循online_only_voice开关;
  0.0.58 - 新增"只播放在线歌曲"开关 + web转码进度展示:
           功能1(只播放在线歌曲):
             config: 新增online_only_voice字段(默认False);
             main: 语音指令play_song路径检查开关,开启时跳过本地搜索直接走在线;
             说明: 仅影响语音指令,web页面点播不受影响,仍播NAS;
             场景: 避免NAS转码耗时(首次5-6秒),语音指令全走在线秒开;
           功能2(web转码进度展示):
             main: _ensure_transcode_cached记录状态到_transcode_status字典;
             main: 新增/api/music/transcode/status/{song_index}端点;
             main: /api/player/play响应附加needs_transcode和transcode_real_index字段;
             index.html: 播放器加转码状态元素(转码中...Xs);
             index.html: playSong/playSongByList播放后启动轮询,1秒一次;
             index.html: 转码完成/失败/无需转码时停止轮询;
  0.0.57 - 修复本地播放416中断+小爱版接管,转码降到128k:
           根因: play命令发出后音箱立即请求URL,但此时转码尚未完成,
                 音箱得到HTTP 416 Range Not Satisfiable,反复重试8秒直到转码完成;
                 这8秒空窗期小爱版可能接管播放;
           日志证据:
             21:04:03 play响应成功 + 转码开始
             21:04:09 音箱请求URL → 416(转码未完成)
             21:04:11 转码完成(8秒), 音箱请求URL → 206(成功)
           修复1(架构): 转码逻辑抽为_ensure_transcode_cached函数,per-file锁防并发;
                 _play_on_device中fire-and-forget启动转码(不阻塞play,抢占通道防小爱);
                 HTTP端点await _ensure_transcode_cached等待转码完成再返回FileResponse(不416);
           修复2(加速): 转码比特率192k→128k,约30%加速,音箱听不出差别;
  0.0.56 - 修复本地播放2秒中断(416反复重试)和小爱版接管:
  0.0.55 - 转码缓存增加 1GB 大小限制和 LRU 清理:
           问题: 预转码缓存不会自动清理,长期运行会无限增长占满磁盘;
           修复: 写入新缓存后异步检查总大小,超过1GB时按mtime升序删除最久未访问的;
                 缓存命中时os.utime更新mtime(容器通常noatime,atime不可靠);
                 清理逻辑fire-and-forget不阻塞响应;
  0.0.54 - 修复本地播放2秒停止 + 在线播放小爱版2秒重叠:
           问题1(本地播放2秒停止): StreamingResponse无Content-Length,
             L05C音箱HTTP客户端5-6秒后断开重连,导致播放2秒停2秒循环;
             日志证据: 20:46:39转码开始, 20:46:44转码开始(5秒后), 20:46:50转码开始(又6秒后);
           修复1: 转码改为预转码到临时文件(/tmp/musicnest_transcode/{md5}.mp3),
                  用FileResponse返回(带Content-Length和Range支持),音箱可正常缓存和断点续传;
                  首次转码有几秒延迟,但缓存后秒开;转码失败清理临时文件;
           问题2(在线播放小爱版2秒): 压制循环每次await stop_all_media()阻塞1-2秒,
             5次迭代实际耗时5.1秒(非设计的1.5秒),这5秒期间没有play命令,
             小爱版网易云试听版趁机播放;
           修复2: 移除压制循环,改为stop完成后立即play_music_url(REPLACE_ALL),
             让REPLACE_ALL尽早抢占通道,小爱版最多播放1-2秒(play生效延迟);
  0.0.53 - 回滚占位play策略(失败),恢复压制循环:
           日志分析发现:占位play的UBus请求需要2秒生效(发出->响应->音箱请求URL),
                         这2秒内小爱版已经启动并播放,占位play无法阻止小爱版;
           用户确认:白龙马还是先播放小爱版,然后才是我们的在线版;
           压制循环更有效:每0.3秒stop一次,持续1.5秒,不给小爱版启动机会;
           修复:移除占位play和/api/music/silence端点;
                 本地播放:stop+play(无压制循环,2.5秒,本地URL快);
                 在线播放:stop+压制循环(1.5秒)+play(4秒,但能阻止小爱版);
  0.0.52 - 新占位策略: stop+静音play占位+真实play(替代压制循环):
           用户方案: stop_all_media停TTS后,立即用静音URL play_music_url(REPLACE_ALL)占位,
                     占据media通道防止小爱版异步启动,然后搜索歌曲,真实URL REPLACE_ALL替换静音占位;
           优势: 无需压制循环(省1.5秒),通道始终被我们占据;
           实现: 新增/api/music/silence端点返回最小静音WAV(45字节);
                 本地播放: stop+占位play+真实play;
                 在线播放: stop+占位play+kuwo搜索+真实play;
           在线播放优化: 占位play在stop完成后立即发送(不等搜索),消除空窗期;
  0.0.51 - 优化:本地播放移除压制循环(不需要):
           日志分析发现:本地播放play响应后音箱同秒请求URL(局域网快),
                         REPLACE_ALL立即生效,小爱版来不及启动;
           在线播放需要压制循环:代理URL有网络延迟,REPLACE_ALL生效慢;
           修复:本地播放移除压制循环,保持stop+play(约2.5秒);
                 在线播放保留压制循环(约4秒,但消除小爱版);
  0.0.50 - 新增压制循环策略，消除小爱版网易云试听版:
           问题: 小爱收到"播放XX"后TTS被停,但会异步启动网易云试听版,
                 单次stop_all_media停不掉这个异步启动,用户会听到2秒小爱版;
           策略: 首次stop_all_media后,循环每0.3秒stop一次×5次(共1.5秒),
                 持续压制小爱版启动,然后play_music_url(REPLACE_ALL)接管;
           代价: 用户等待时间增加1.5秒(总约2.5秒),但完全听不到小爱版;
           压制范围: 覆盖play命令到音箱实际请求URL的延迟窗口(约1~2秒);
           应用: 本地播放和在线播放路径都加入压制循环;
  0.0.49 - 回滚v0.0.45的延迟重播策略(反而导致播放2秒就停):
           问题: v0.0.45的_replay_after_delay在2.5秒后执行stop+play,
                 把正在播放的我们的歌曲给停了(用户听到播放2秒就停);
             日志证据:
               19:58:30 play_music_url响应(第一次播放启动)
               19:58:31 音箱请求代理URL(开始播放)
               19:58:33 stop_all_media 6/6 ← 延迟重播的stop!把我们的播放停了!
               19:58:34 play_music_url响应(重播)
               19:58:35 音箱请求代理URL(重新播放)
           根因: v0.0.42的await stop_task已确保stop_all_media在play之前完成,
                 小爱原生播放已被停掉,无需延迟重播;
             延迟重播是针对v0.0.42之前fire-and-forget设计的,v0.0.42后已多余;
           修复: 移除_replay_after_delay和_replay_local_after_delay函数及调用;
  0.0.48 - 修复 _get_latest_ask_via_userprofile 请求日志每0.2s刷屏:
           v0.0.43漏删了请求日志(只删了循环内记录日志和响应日志);
           client: 删除_get_latest_ask_via_userprofile的请求DEBUG日志;
  0.0.47 - token刷新改为纯被动401模式（用户要求不主动掉线）:
           token_refresh: 移除主动刷新循环(_refresh_loop/_check_and_refresh);
             移除有效期估算(SERVICE_TOKEN_VALID_SEC/TOKEN_REFRESH_THRESHOLD_SEC/_token_created_at);
             移除主动检查间隔(TOKEN_REFRESH_INTERVAL_SEC);
             只在API返回401时被动触发刷新(handle_token_expired);
             60秒节流防并发刷新风暴;
             401刷新失败时才提示用户重新登录;
             start_refresh_loop/stop_refresh_loop/record_token_created保留为兼容no-op接口;
             小米serviceToken实际有效期约30天,passToken约1年,
             只要passToken未过期,401时就能自动刷新,无需用户干预;
  0.0.46 - 修复小米账号授权过期太快：
           问题1: 密码登录不保存passToken,导致无法自动刷新token;
             auth: login_with_password返回值增加passToken(从响应或cookie jar提取);
             main: 密码登录config.update增加miot_pass_token字段;
           问题2: SERVICE_TOKEN_VALID_SEC=12小时假设太短(实际约30天),
                 每2小时刷屏一次"刷新失败"日志;
             token_refresh: 有效期从12小时改为7天(保守估算);
             token_refresh: 检查间隔从2小时改为12小时;
             token_refresh: 刷新阈值从3小时改为1天;
           问题3: 刷新失败时日志不够详细;
             token_refresh: _do_refresh区分"无passToken"/"返回空结果"/"异常"三种失败情况;
  0.0.45 - 修复小爱原生播放延迟启动导致"两个版本重叠"：
           问题: 小爱收到"播放XX"后会异步播放网易云试听版,
                 stop_all_media停掉了TTS但音乐播放请求在stop之后才触发,
                 导致与我们的播放重叠(用户听到两个版本);
           修复: 在线/本地播放成功后2.5秒执行延迟重播(stop+play),
                 覆盖小爱延迟启动的播放;
             新增 _replay_after_delay (在线)和 _replay_local_after_delay (本地);
             只在仍在播放同一首歌时执行(用户停止/切歌则跳过);
  0.0.44 - 添加转码诊断日志：
           main: ffmpeg stderr从DEVNULL改为PIPE+添加-loglevel error(避免进度信息阻塞管道);
             转码结束后检查returncode,非0非-9(非SIGKILL)时记录WARNING日志和stderr内容;
             用于诊断"起风了"本地FLAC播放时6秒内出现两次转码请求的问题;
             (可能是ffmpeg崩溃导致流提前结束,音箱重连);
  0.0.43 - 降低高频轮询日志噪音：
           client: _get_latest_ask_via_userprofile删除循环内每条记录的DEBUG日志
                 (ConversationMonitor每0.2s轮询,5条记录×5次/秒=25条日志/秒);
             client: _get_latest_ask_via_userprofile删除响应状态码DEBUG日志(高频噪音);
             client: get_player_status删除完整响应DEBUG日志(高频噪音);
             client: _ubus_request对player_get_play_status方法跳过DEBUG日志
                 (MediaWatcher每0.2s轮询,1秒10条日志);
             保留低频方法(play_music_url/player_play_operation等)的DEBUG日志便于排查;
  0.0.42 - 修复本地播放竞态条件导致播放"挂了"：
           main: play_song指令中stop_all_media从fire-and-forget改为await后再play;
                 之前stop命令(6个并发UBus)与play_music_url并发执行,
                 stop可能在play之后到达音箱,把刚启动的播放给停掉(本地路径尤甚);
             本地路径:await stop_task后再_play_on_device(确保stop先到);
             在线路径:play前也await stop_task(防止kuwo搜索过快时竞态);
             stop_task用_create_background_task包装(异常不丢失)+wait_for(3.5s超时兜底);
  0.0.41 - 修复 debug.log 日志级别配置 bug：
           main: _setup_debug_logging 中3个logger名称错误(musicnest.miot/monitor/player不存在);
                 导致 app.miot.client 的 DEBUG 日志(play_music_url/_ubus_request)无法输出;
                 修正为正确的模块路径 logger 名(app.miot.client/app.engine.monitor/app.engine.player);
                 补充缺失的 app.engine.media_watcher 和 musicnest.tracker;
  0.0.40 - 定时/闹钟/播放模式深度代码分析修复：
           main: 闹钟_alarm_loop调用_play_on_device前设置current_index(HIGH);
                 之前_play_on_device内部用current_song()取旧索引,闹钟指定歌曲被忽略;
           main: 闹钟触发时校验song_index边界+playlist为空时加载默认歌单(MEDIUM);
           main: _parse_alarm_from_query第二个正则也捕获歌曲名(MEDIUM);
                 之前"早上8点播放周杰伦"(无"每天")会丢失歌曲信息;
           main: 语音next分支无下一曲时调用stop_playing同步状态(MEDIUM);
                 之前stop_all_media后is_playing仍为True;
           main: 语音previous分支无当前歌曲时调用stop_playing同步状态(MEDIUM);
  0.0.39 - 两轮深度审阅修复（安全+一致性）：
           worker: 新增_sanitize_filename()清理文件名非法字符(HIGH安全);
           worker: artist/album/title目录和文件名全部清理防路径越界;
           worker: 歌词文件名也用清理后的title;
           main: delete端点filepath加_is_safe_path校验(MEDIUM安全);
           main: delete端点lyrics_path也加_is_safe_path校验;
           voice: VoiceCommand注释更新(含新增指令类型);
  0.0.38 - 新增下载语音指令（酷我搜索+复用worker下载流程）：
           voice: 新增download_current/download指令类型+优先级8/9；
           voice: download_current keywords=["下载当前歌曲","下载这首歌","下载当前","下载此歌"]；
           voice: download keywords=["下载歌曲","下载"]（argument作为搜索词）；
           config: DEFAULT_CONFIG加入两条download指令默认配置；
           main: 新增_download_via_kuwo()辅助函数(搜索+add_task入库)；
           main: _on_voice_message加download_current分支(判断本地/在线→构建搜索词)；
           main: _on_voice_message加download分支(argument为搜索词)；
           main: 后台执行避免阻塞语音回调链(_create_background_task)；
           index.html: 语音指令管理下拉框加download_current/download选项；
           复用worker._process_task(下载最佳音质+封面+歌词+ID3标签)；
  0.0.37 - 手动深度审阅修复（跨模块联动一致性 + 修复后新引入问题）：
           main: 封面提取ffmpeg超时未kill子进程(孤儿进程修复)；
           main: _init_miot_client重新登录时关闭旧client(防httpx连接池泄漏)；
           main: _init_miot_client清空token_refresh旧回调(防callback累积)；
           main: lifespan shutdown调用kuwo.close_client()(防连接池泄漏)；
           main: _bg_scan_task初始化为None(消除NameError隐患)；
           worker: 移除add_task返回值死代码(ON CONFLICT已处理重置)；
           token_refresh: 新增clear_client_callbacks()函数；
  0.0.36 - 全代码库深度审阅修复（CRITICAL 12 + HIGH 19 + MEDIUM 30+）：
           main: 流式转码finally加proc.kill()防僵尸进程；
           main: 删除歌曲改按filepath定位(消除误删风险)；
           main: scanner._songs全部改用iter_songs()/remove_artist/remove_album带锁接口；
           main: API下一曲SINGLE模式强制切下一首(与语音指令一致)；
           main: 封面提取改asyncio子进程不阻塞事件循环；
           main: rmtree前对真实路径调_is_safe_path校验(安全漏洞)；
           main: _check_miot用asyncio.Lock防并发初始化泄漏；
           main: 全局异常不向客户端泄漏str(exc)；
           main: lifespan存储后台任务引用+关闭时取消；
           main: fire-and-forget任务统一_create_background_task加异常回调；
           main: _alarm_loop外层try/except防静默死亡；
           main: _parse_cn_number支持百位解析；
           main: .cancel()改用_safe_cancel(定义+7处替换)；
           scanner: 读取方法全部加_thread_lock保护+返回快照；
           scanner: scan_new循环体加try/except+并发Semaphore(10)；
           scanner: 缓存schema校验+__init__中_load_cache；
           scanner: _save_cache原子写入+持锁快照；
           scanner: rglob跳过symlink防越界；
           scanner: 新增iter_songs/remove_by_filepath/remove_artist/remove_album；
           scanner: _thread_lock改RLock防嵌套死锁；
           config: _save原子写入(tmp+os.replace)+锁内完成；
           config: __init__中_load/_save包try/except防启动崩溃；
           config: _deep_merge递归合并嵌套配置；
           config: get/get_all返回深拷贝防外部污染；
           kuwo: _python_to_json改用ast.literal_eval(修复含撇号歌名崩溃)；
           kuwo: DURATION解析加try/except+gather加return_exceptions；
           kuwo: 歌手搜索字段大小写fallback；
           kuwo: 封面URL精确替换re.sub；
           kuwo: 新增close_client()供应用关闭调用；
           netease: 移除搜索关键词过严校验(导致0结果)；
           netease: /song/url回退保持type=flac参数；
           netease: _build_quality_formats/_parse_song类型校验；
           netease: _netease_request单client复用遍历网关；
           worker: 下载失败清理partial文件+大小校验(>1KB)；
           worker: netease下载传cookie(FLAC/Hi-Res必需)；
           worker: 启动时重置卡死loading任务；
           worker: kuwo优先query_song_by_id精确查询；
           worker: 歌单同步歌手匹配改集合交集(避免子串误判)；
           worker: 循环内异常容错(单首失败不中断整批)；
           tracker: add_task改UPSERT重置error/loading状态；
           tracker: 新增reset_stale_loading_tasks函数；
           tracker: _get_conn改线程局部连接复用；
           monitor: _poll_all改asyncio.gather并发轮询(修复0.2s间隔失效)；
           monitor: 新增get_last_unhandled_query方法；
           media_watcher: start()首轮状态预热(防重启误拦)；
           media_watcher: stop_all_media改await(消除竞态)；
           media_watcher: 拦截后mark_query_handled(防双轨重复触发)；
           media_watcher: _watch_all_devices改asyncio.gather并发；
           client: _last_own_play_at改per-device dict(修复跨设备误判)；
           client: _try_refresh_token始终从config同步新token；
           client: stop_all_media超时缩短3s+失败计数；
           client: 注册token_refresh回调自动更新token；
           token_refresh: 新增register_client_callback机制；
           token_refresh: _last_relogin_at刷新成功后置位(失败5s退避)；
           player: pause记录暂停时刻+resume补偿_play_start_time(修复提前切歌)；
           player: smart_resume区分status=-1(继续轮询)和status=0(重播)；
           player: _auto_next_after异常转STOPPED(防卡死)；
           auth: _build_cookie_header域名匹配改正确子域判断；
           auth: poll_qr_result 5xx返回failed(防无限轮询)；
           index: playlistPlaySong用缓存playlist(修复播1首专辑显示全库)；
           index: renamePlaylist/playPlaylistSongs改data-*属性(修复XSS)；
           index: openArtist/openAlbum改data-*属性(修复XSS)；
           index: t.format_type/task_id/error_msg防空(防整表崩溃)；
           index: 统计文本统一为"共XX首/个/张"格式；
           index: currentPlayingIdx停止播放后重置(防残留高亮)；
           index: Modal改getOrCreateInstance(防实例堆积)；
           index: _prevDownloadStatus自动修剪(防内存增长)；
           index: deleteSong改按filepath(配合后端)；
           index: escHtml(m.time)防注入
  0.0.35 - 下载模块 11 个 bug 修复：
           worker: 下载失败清理 partial 文件 + 文件大小校验(>1KB)；
           worker: netease 下载链接传 cookie（FLAC/Hi-Res 必需）；
           worker: 启动时重置卡死 loading 任务(reset_stale_loading_tasks)；
           worker: kuwo 优先 query_song_by_id 精确查询+标题归一化匹配；
           worker: 歌单同步歌手匹配改集合交集(避免子串误匹配)；
           worker: add_task 后检查 error/loading 状态并重置；
           worker: 歌单同步每首歌曲 try/except 容错；
           worker: MusicScanner 移到 while 循环外(避免重复初始化)；
           tracker: 新增 reset_stale_loading_tasks 函数；
           tracker: add_task 改 ON CONFLICT UPSERT(重置 error/loading)；
           tracker: _get_conn 改线程局部连接复用(避免频繁 open/close)
  0.0.34 - 第5批12个问题修复：
           播放列表右上角文本可见性修复(text-muted→#b0b6c1)；
           播放列表显示play_state.playlist而非全库(get_state_dict添加playlist字段)；
           kuwo歌手搜索添加artist_id兜底头像URL；
           kuwo专辑搜索字段名增加多种尝试(albumid/id等)；
           歌单监听列表td垂直居中(vertical-align:middle)；
           歌单同步前检查本地是否已有(scanner.search匹配跳过下载)；
           网易云搜索0结果继续下一网关+下载URL添加/song/url回退端点；
           歌手/专辑/歌曲列表统计文本统一为"共XX首/个/张"格式；
           扫描统计数字字号统一(font-size:1.1rem;color:var(--accent))；
           本地歌曲转码改为流式边转边播(asyncio subprocess+StreamingResponse)；
           下一曲在SINGLE模式强制切到下一首(不再返回None)；
           拦截失败副作用修复(下一曲bug修复后不再出现)
  0.0.33 - 第4批9个问题修复：
           播放列表使用filteredCache+_idx高亮匹配(currentPlayingIdx)；
           列表高度调整为calc(100vh-200px)/calc(100vh-260px)靠近播放器；
           kuwo.py search函数JSON解析修复(先json.loads再降级_python_to_json)；
           前后端彻底删除TTS代码(config/main/index.html全部清除)；
           音量控制添加中文数字解析(_parse_cn_number支持"百分之三十"等)；
           TTS移除解决播放响应延迟(在线歌曲从3s降至1s)；
           下载完成添加右下角showToast提示(_prevDownloadStatus状态追踪)；
           scanner.py remove_song Lock类型修复(asyncio.Lock→threading._thread_lock)；
           删除歌曲不再删除专辑封面图片(仅删音频+歌词)
  0.0.32 - 15 个问题批量修复：
           歌手列表播放/删除按钮对齐(align-items-center)+文案改播放全部+stopPropagation；
           点击歌手头像显示该歌手所有歌曲(showArtistSongs 模态框)；
           播放替换列表非增量(playSongFromList 传歌曲列表给后端替换 playlist)；
           统一列表垂直居中(模态框/在线下载 td 加 vertical-align:middle)；
           在线搜索歌手/专辑 id 剥离正则修复(/^(kuwo_artist_|kuwo_album_|kuwo_|netease_)/)；
           歌手名可见性修复(album-card-artist #7f848e→#b0b6c1，专辑详情用 color:#aaa)；
           在线下载播放白龙马2秒停住修复(main.py 补 import httpx，代理端点 NameError)；
           TTS 默认关闭(tts_enabled=False，MiNA API 403 无权限，UBus 被音乐覆盖)；
           歌曲列表/在线下载列表高度改为 calc(100vh - 280px) 靠近播放器
  0.0.31 - TTS 修复：text_to_speech 优先使用 MiNA API TTS 端点
           (/miv1/device/:id/text_to_speech)，失败回退 UBus player_play_tts；
           之前只检查返回值 is not None，未检查 code 字段，设备返回错误码也报成功；
           _safe_tts 根据 text_to_speech 返回值记录成功/失败日志
  0.0.30 - 前端 UI 优化 + 后端修复：
           在线下载搜索结果列表样式对齐音乐库(table-layout:fixed+垂直居中)；
           歌手详情页头像(onerror兜底+后端从PC端API获取)；
           歌手热门歌曲/专辑详情列表样式优化(封面+垂直居中+table-layout:fixed)；
           下载全部提示文案改为"已加入下载队列"；
           下载管理页添加3秒自动轮询；
           删除歌曲误删歌手文件夹修复(_has_audio_files改os.walk递归)；
           TTS改fire-and-forget不阻塞播放(响应慢根因)；
           歌曲列表当前播放高亮(table-active+CSS)；
           歌手列表加播放全部按钮(playArtistSongs)
  0.0.29 - Bug 大修复：调试日志幂等化、路径校验修复(is_relative_to)、
           闹钟12小时制转换、异常处理日志补全、netease search 未定义变量修复、
           scanner asyncio.Lock 替换 threading.Lock；
           全局异常处理中间件 + uvicorn 错误日志 propagate 修复；
           前端修复：视图切换、进度轮询竞态、歌手排序、歌单按钮onclick、XSS 转义
  0.0.28 - 语音拦截重构：双轨检测（轨道1对话轮询0.2s+轨道2播放状态高频轮询），
           时间窗口2s→30s防漏拦，stop_all_media改并发发送抢先劫持，
           元数据查询改fire-and-forget不阻塞播放，修复index.html引号嵌套语法错误
  0.0.27 - 架构优化：Token 自动刷新、smart_resume、SearchProvider ABC、增量同步、网易云歌词；
           Dockerfile 改为三阶段构建（alpine ffmpeg + deps + 运行镜像），体积 893MB→463MB；
           build_oci 分层优化（deps/ffmpeg/app 独立层，NAS 重复构建时前两层 digest 不变可复用）
  0.0.22 - Bug 大修复：SQLite 持久化、StreamingResponse 防 OOM、路径校验、SHUFFLE 去重、
           扫码长轮询超时、监控异常日志、循环导入回调注入、token_refresh 401 自动重试
  0.0.15 - 修复进度条不更新（UBus data.info.play_song_detail 嵌套解析）
  0.0.6  - 睡眠定时/闹钟/TTS 反馈/移动端适配
  0.0.1  - 项目骨架 + 基础扫描 + Web 管理
"""

# v0.0.87 — 第三轮深度审查：13个Bug修复 + 9项性能/体验优化 + 6项功能拓展
#
# [Bug修复]
# B1 (P0回归): _play_online_song 的 mark_query_handled 传了搜索词(keyword)而非原始query,
#   导致跨轨道去重失效,play_music_url缓慢时MediaWatcher误拦截自己触发的播放。
#   修复:加 original_query 参数,两处调用点传入原始用户语音文本。
# B2 (P1): _alarm_loop 截断sleep后未校验目标时间,可能提前1小时触发闹钟。
#   修复:sleep后加 datetime.now() < target 校验。
# B3 (P1): 网易云网关HTTP 200但应用层code!=200时不切换网关,单网关限流导致全面失败。
#   修复:应用层错误也continue到下一网关。
# B4 (P1): verify_cookie 的 FIRST_COMPLETED 竞态,快速失败的网关会取消可能成功的慢网关。
#   修复:改为等待全部完成后判断。
# B5: 共享httpx客户端timeout固化,首次10s后续30s被忽略。修复:请求级httpx.Timeout覆盖。
# B6: _download_file 大文件总超时风险。修复:分阶段超时(connect=10s, read=60s)。
# B7: _write_id3_tags 的 os.killpg/start_new_session 在Windows不兼容。修复:跨平台守卫。
# B8: hardware_task 早返回未取消。修复:三处提前返回前 cancel()。
# B9: api_player_next/prev 锁外读取索引竞态。修复:_get_next_index 移入 _play_lock 内。
# B10: stop_refresh_loop() 死代码。修复:移除两处调用。
# B11: api_config 双重保存。修复:合并到单次 config.update。
# B12: _process_task 降级格式未持久化,重试时再次尝试原始格式。修复:新增 update_task_format。
# B13: _load_cache 同步文件存在性检查阻塞大库启动。修复:改为惰性校验。
#
# [性能/体验优化]
# O1: _suppress_native 智能压制 — 先查status,只在status=1时发stop,UBus请求量降80%+。
# O2: _find_lyrics 目录文件列表缓存,避免O(n²)遍历。
# O3: 网易云网关健康度 — 失败计数+降权+5分钟恢复期,避免按固定顺序尝试全量网关。
# O4: media_watcher 自适应频率 — 全设备IDLE时降频到1s,活跃时保持0.2s。
# O5: _download_file 断点续传 — HTTP Range支持,大文件失败可从已下载位置继续。
# O6: 语音反馈 — 搜索无结果/URL无效时记录明确warning日志。
# O7: 下一首空列表引导 — 返回"播放列表已结束,可以说播放XXX来搜索新歌曲"。
# O8: tracker SQLite wal_checkpoint — 连接关闭前合并WAL日志,防止膨胀。
# O9: _online_urls TTL+LRU — 存储改为(url,timestamp)tuple,6小时TTL校验。
#
# [功能拓展]
# F1: 多音源聚合搜索 — 并发查询酷我+网易云,按标题+歌手匹配度合并去重(config开关)。
# F3: 歌词同步API — /api/lyrics/current 返回当前播放进度对应的LRC歌词行+上下文,
#   /api/lyrics/file 返回完整歌词。支持多编码自动检测。
# F5: 睡眠定时器升级 — 与现有定时关闭模式结合,新增"播完这首就停"/"播完当前专辑就停"
#   两种智能模式,监听播放状态变化触发停止。语音指令+Web API均支持。
# F11: 统计仪表板 — /api/stats/dashboard 整合库统计+下载队列+播放状态+系统状态。
# F12: 插件式音源架构 — PluginManager动态发现/加载 app/search/plugins/ 下的Provider,
#   配套模板文件 _template.py,支持热插拔扩展新音源。
# F14: 语音指令自然语言增强 — "这是什么歌"(播报当前歌曲)、"快进30秒"/"后退10秒"(seek)、
#   "回到开头"(重播)、"播放XX的歌"(按歌手搜索本地库播放)。

__version__ = "0.1.2"
