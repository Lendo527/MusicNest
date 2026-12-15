# MusicNest 第三轮功能 / 体验优化审阅（2026-12-15）

- **审阅基线**：`main` @ `6d606a6`（第二轮拦截链路修复后）
- **范围**：播放控制（队列 / 下一首 / 历史 / 收藏）、曲库与搜索、歌词 / 封面、下载中心、设备管理、设置页、移动端卡片化、空状态与错误提示、拦截失败反馈、可发现性
- **方式**：读代码 + 临时目录起服务实测（未改仓库配置、未改业务代码）+ 浏览器 1440×900 / 390×844 两档实测 + CDP 计算样式与 DOM 测量
- **结论**：本轮只分析、不改业务代码；除本报告外，仓库文件与配置均未改动

---

## 一、结论先行

1. **前两轮把"能力"补得很全，但第三轮最突出的问题变成"能力在真实使用路径上接不通"**：手机端播放器把定时 / 模式 / 队列 / 歌词按钮挤出屏幕；首次登录后没有默认勾选设备，语音与拦截会静默失效；队列"下一首播放"插错位置并复制歌曲。
2. **有 4 个问题属于"用户会直接认为软件坏了"的级别**：无外网时整站样式与弹窗崩坏、移动端核心控件不可达、首装设备未启用导致无声、无封面歌曲默认图 404 且每条都跑 ffmpeg。
3. **已交付功能存在"最后一公里"缺陷**：收藏在历史 / 最近添加视图显示为空；音质选择被全局 FLAC 优先覆盖；健康度在断网时仍全绿；设置页 23 项挤在 1715px 单卡里，保存按钮在 1809px 处。
4. **可发现性仍是最大体验洼地**：拦截失败、语音未命中、下载完成、已在库歌曲、歌词入口都没有在界面上留下可操作痕迹，用户只能翻 `debug.log` 或反复试。

---

## 二、与历史清单的去重说明

本轮的 26 条均在以下三份历史清单之外；少数是"已交付能力的缺陷或延伸"，已在每条标注关系，避免与已完成项重复计入。

| 历史来源 | 本轮关系 |
|---|---|
| `optimization-list.html` 26 项（P0-1 ~ P2-10） | 不重复其"首次实现"；只处理其交付后的错误语义、移动端溢出、状态不一致等 |
| `BUG-REPORT-2026-12-15.md` 34 条 | 不重复已修的 S/H/M/L 项；新问题均来自拆分后代码与真实交互 |
| `REVIEW-2026-12-15-round2-interception.html` V/A~E/N 档 | 不重复拦截链路本身；只补"拦截结果如何让用户看见" |

典型关系：R3-04 是 P1-4 队列编辑的语义缺陷；R3-08 是 P1-7 收藏 / 历史的完成度缺口；R3-10 是第二轮 A⑤ 状态字段没有前端入口；R3-11 是 P2-6 健康度卡片的"假绿灯"；R3-13 是 P0-2 歌词抽屉的移动端适配缺陷；R3-25 是 P2-9 PWA 的收尾。

---

## 三、优先级分布

| 优先级 | 条数 | 定义 | 建议节奏 |
|---|---:|---|---|
| P0 | 5 | 现有主路径不可用 / 结果错误，用户可感知 | 下一补丁版立即处理 |
| P1 | 12 | 明显体验缺口，改动集中在前后端现有结构 | 一个版本内分批交付 |
| P2 | 9 | 增强能力，需要少量新接口或交互设计 | 后续按需 |

---

## 四、P0：先恢复"能用"

### R3-01 无外网 / CDN 不可达时，整站样式与弹窗功能崩坏

- **现状**：`index.html` 的 Bootstrap CSS、Bootstrap Icons、Bootstrap bundle JS 全部来自 `cdn.jsdelivr.net`。MusicNest 定位 NAS 内网服务，NAS 无外网、DNS 受限或企业网只放行内网时，页面直接失去布局与弹窗能力。
- **实测证据**：CDP 清缓存并拦截 `*cdn.jsdelivr.net*` 后，`window.bootstrap === undefined`；点击专辑卡调用 `MN.showAlbumSongs` 抛 `bootstrap is not defined`；页面卡片网格、固定侧栏、播放器布局全部失效，歌词面板变成内联块。截图见 `/tmp/mn/offline-cdn.png`。
- **优化思路**：把 Bootstrap 5.3.3 CSS / Icons（含 woff2 字体）/ bundle JS 内置到 `app/static/vendor/`，页面改本地引用；CDN 只作为可选回退。Docker 构建时校验文件存在，避免漏拷。
- **用户收益**：离线 NAS 首次打开即可正常使用网格、弹窗、移动端卡片；不再"页面像坏了"。
- **涉及模块**：[index.html:12-15](file:///workspace/MusicNest-pqcigx2b/app/templates/index.html#L12-L15)、[index.html:1616](file:///workspace/MusicNest-pqcigx2b/app/templates/index.html#L1616)、`app/static/`、`Dockerfile`
- **验收要点**：阻断 CDN 后打开首页，控制台无 `bootstrap` 未定义；专辑 / 元数据弹窗可开；390px 下卡片化仍生效。

### R3-02 移动端播放器把核心控件挤出屏幕

- **现状**：窄屏 CSS 把播放器固定为 56px，并隐藏音量与设备下拉，但左侧信息、中列控制、右侧 5 个入口仍放在同一个可换行的 row 里。390px 下右侧整组换行到播放器下方，落到视口外。
- **实测证据**（390×844）：播放器区域 788–844；睡眠定时 / 模式 / 播放列表 / 歌词按钮 `top=852`（屏幕外）；播放 / 暂停按钮 810–852 被裁；中列仅 180px 宽却塞 5 个按钮；音量 `display:none`、设备下拉 `display:none`；共 9 个可见按钮。
- **优化思路**：移动端改两层结构——第一层只保留封面 / 歌名 / 播放暂停 / 队列；其余（音量、设备、定时、模式、歌词）收进底部 "更多" 面板或 bottom sheet；播放器高度固定且 `overflow: visible` 不裁切；保证每个点击区 ≥ 36px。
- **用户收益**：手机是遥控音箱的主要入口，能真正控制队列、歌词、定时、音量与设备，而不是只能暂停 / 切歌。
- **涉及模块**：[index.html:410-443](file:///workspace/MusicNest-pqcigx2b/app/templates/index.html#L410-L443)、[index.html:1425-1530](file:///workspace/MusicNest-pqcigx2b/app/templates/index.html#L1425-L1530)、[app.js:1140-1215](file:///workspace/MusicNest-pqcigx2b/app/static/js/app.js#L1140-L1215)
- **验收要点**：360 / 390 宽度下所有控件都在视口内、不重叠；队列 / 歌词 / 定时均可从手机打开；音量与设备可切换。

### R3-03 首次登录后设备没有默认勾选，播放 / 语音 / 拦截会静默失效

- **现状**：`device_selections` 默认空对象；扫码 / 密码登录成功后只写 token，不会勾选任何设备。监控轨道只轮询已勾选设备，`_get_target_device` 也只返回"在线且已勾选"的设备。
- **实测证据**：代码路径确认；`monitor.start()` 在 0 台勾选时只写一条 WARNING 日志；网页点播放会弹 "没有已勾选且在线的小爱音箱设备"；语音指令没有可见反馈，只表现为"小爱没反应"。
- **优化思路**：首次登录 / 首次发现设备时默认勾选（单设备直接启用，多设备进入"选择要接入的音箱"步骤）；设备页顶部固定说明"语音、拦截与播放仅对已启用设备生效"；当启用数为 0 时，顶栏出现黄色横幅并提供"去启用"按钮。
- **用户收益**：按 README 扫码后即可语音点歌和拦截，不需要猜"为什么没反应"。
- **涉及模块**：[config.py:41](file:///workspace/MusicNest-pqcigx2b/app/config.py#L41)、[routers/config.py:166-310](file:///workspace/MusicNest-pqcigx2b/app/routers/config.py#L166-L310)、[engine/monitor.py:299-306](file:///workspace/MusicNest-pqcigx2b/app/engine/monitor.py#L299-L306)、[core.py:3071-3088](file:///workspace/MusicNest-pqcigx2b/app/core.py#L3071-L3088)
- **验收要点**：清空配置 → 登录 → 首台设备自动启用；说"播放歌单"能命中；0 台启用时页面有明确 CTA 而不是静默。

### R3-04 播放队列"下一首播放"插错位置，并复制歌曲

- **现状**：前端把被点击行的 `index + 1` 传给 `insert`，后端就插在该 index。结果不是"插到当前播放之后"，而是"复制到被点行之后"；点击当前行甚至会把自己复制一份到下一首。
- **实测证据**：当前 `current_index=1`（以父之名），在队列第 5 行点"下一首播放"，队列变为 `[…, 第5首, 第5首副本]`，插入位置 5，`current_index` 仍为 1；下一首并不是被点的歌。
- **优化思路**：前端只提交 `{songs:[item]}`，不传 `index`；后端 `insert` 默认插到 `current_index + 1`。若产品上需要"移动"语义，则用 `move` 动作从原位置删除再插入；按钮文案与实际行为保持一致。
- **用户收益**：语音点歌后临时插队符合直觉，不再出现重复曲目和"点了没反应"。
- **涉及模块**：[app.js:1084-1090](file:///workspace/MusicNest-pqcigx2b/app/static/js/app.js#L1084-L1090)、[routers/player.py:395-445](file:///workspace/MusicNest-pqcigx2b/app/routers/player.py#L395-L445)
- **验收要点**：当前第 2 首时点击任意行"下一首播放"，该曲成为第 3 首且队列只保留一份。

### R3-05 无封面歌曲默认图 404，且每次请求都启动 ffmpeg

- **现状**：P2-10 拆分后，歌曲封面与歌手封面的默认图路径仍写成 `os.path.dirname(__file__)/static/vinyl.svg`，在 `app/routers/` 下不存在，导致无封面时返回 404；同时 `/api/music/cover/{idx}` 对无内嵌封面的文件每次请求都跑一次 ffmpeg，且不缓存"无封面"结果。
- **实测证据**：无封面歌曲连续 3 次请求均为 `404`、耗时 0.178s；`artist_cover` 同样 404；`album_cover` 走 `core._serve_cover_from_dir` 正常返回 200（该处路径正确）。8 首歌的列表页产生 24 个 `img` 请求，标题列封面全部为空。
- **优化思路**：统一 `STATIC_DIR` 常量并修正两处回退路径；无封面直接返回 `vinyl.svg` 并加长缓存；用内存 Set / `.nocover` 标记避免重复跑 ffmpeg；封面响应补 `Cache-Control` 与 `ETag`。
- **用户收益**：大曲库首屏不再"每行空图 + 百毫秒级等待"，NAS 弱机也不会被几百个 ffmpeg 进程拖慢。
- **涉及模块**：[routers/library.py:508-606](file:///workspace/MusicNest-pqcigx2b/app/routers/library.py#L508-L606)、[core.py:2865-2881](file:///workspace/MusicNest-pqcigx2b/app/core.py#L2865-L2881)
- **验收要点**：100 首无封面库首屏 < 2s；重复请求不再启动 ffmpeg；标题 / 歌手 / 专辑列都显示默认封面。

---

## 五、P1：把已交付能力真正接顺

### R3-06 音质选择链路失真：前端格式是伪造的，后端又被 FLAC 优先覆盖

- **现状**：在线搜索使用 `skip_formats=True`，`formats` 为空，前端用固定的 `[FLAC, 320K, 192K, 128K]` 造下拉；下载接口在 `download.flac_priority=true` 时又把任何格式强制改为 `flac`。用户选 320K / 128K 不会生效。
- **实测证据**：提交 `format_type=mp3` 的下载任务，任务列表实际显示 `FLAC`；搜索接口未返回真实格式。
- **优化思路**：搜索结果按需返回真实可用格式；`flac_priority` 只作为"用户未指定时的默认"，显式选择优先；若源不支持所选格式，明确提示"已降级为 128K"而不是静默替换；下载中心显示实际格式。
- **用户收益**：能按音箱 / 存储能力选择 MP3，避免下载后设备不支持、反复重下。
- **涉及模块**：[routers/download.py:42-46](file:///workspace/MusicNest-pqcigx2b/app/routers/download.py#L42-L46)、[routers/download.py:112-114](file:///workspace/MusicNest-pqcigx2b/app/routers/download.py#L112-L114)、[app.js:3012-3023](file:///workspace/MusicNest-pqcigx2b/app/static/js/app.js#L3012-L3023)
- **验收要点**：选 320K 下载，任务格式为 MP3；源无 FLAC 时选择 FLAC 会明确提示降级。

### R3-07 搜索无结果时没有任何空态，计数还与实际列表不一致

- **现状**：本地搜索是纯前端过滤。无匹配时 `tbody` 为空，但"共 N 首"仍是全库总数；专辑 / 歌手视图 0 卡片时只有"共 0 张 / 0 个"，没有文案和恢复入口；关键词还会持久化到 `localStorage`，下次打开仍处于过滤态。
- **实测证据**：输入 `zzzz-no-match` 后歌曲视图 `rows=0`、`tbody=""`、计数仍为"共 8 首"；专辑视图 0 卡片、无文案；歌手视图同样。
- **优化思路**：统一空状态组件（图标 + "没有匹配结果" + "清除搜索" / "去在线下载"）；计数改为"筛选 N / 共 M"；搜索框增加清除按钮；不跨会话恢复关键词，或显示可关闭的过滤条。
- **用户收益**：不会误以为曲库空了 / 服务坏了，能一键恢复全量。
- **涉及模块**：[app.js:593-649](file:///workspace/MusicNest-pqcigx2b/app/static/js/app.js#L593-L649)、[app.js:735-805](file:///workspace/MusicNest-pqcigx2b/app/static/js/app.js#L735-L805)、[app.js:990-1016](file:///workspace/MusicNest-pqcigx2b/app/static/js/app.js#L990-L1016)、[app.js:3767-3796](file:///workspace/MusicNest-pqcigx2b/app/static/js/app.js#L3767-L3796)
- **验收要点**：任意视图搜索无结果出现可操作空态；计数准确；清除后恢复全量。

### R3-08 收藏状态在历史 / 最近添加 / 待整理视图不一致

- **现状**：`loadSongList` 单独拉 `favorites/ids` 给列表打标；切到"我的收藏 / 最近播放 / 最近添加 / 待整理"时不重新打标。后端 `history` 还把所有结果强制 `favorite=false`，`recent` / `suspects` 根本不返回收藏字段。
- **实测证据**：晴天已收藏（收藏接口返回 true），`/api/music/history` 返回 `favorite=false`；切到"最近播放"后爱心为空；"最近添加 / 待整理"同样没有爱心。
- **优化思路**：所有返回歌曲的接口统一带 `favorite`，或前端在每个视图渲染前统一用 `favorites/ids` 重建标记；收藏视图取消收藏后同步计数与分页。
- **用户收益**：五个视图的收藏状态可信，不会以为"收藏丢了"。
- **涉及模块**：[routers/library.py:206-241](file:///workspace/MusicNest-pqcigx2b/app/routers/library.py#L206-L241)、[routers/library.py:274-286](file:///workspace/MusicNest-pqcigx2b/app/routers/library.py#L274-L286)、[app.js:461-527](file:///workspace/MusicNest-pqcigx2b/app/static/js/app.js#L461-L527)
- **验收要点**：同一首歌在全部 / 收藏 / 历史 / 最近 / 待整理中的爱心一致；取消收藏后各视图同步。

### R3-09 设置页 23 项挤在 1715px 单卡里，保存按钮在 1809px 处

- **现状**：服务、监控、播放、音源、下载、运维全部堆在一张卡片；只有"音源绑定 / 下载设置 / 运维"三个小标题；保存按钮在最底部；切换页面会重新 `loadConfig`，未保存改动静默丢失。
- **实测证据**：卡片高度 1715px、23 个控件、保存按钮距顶 1809px；把轮询间隔改为 9.9 后切页返回，值恢复 0.2 且保存按钮重新禁用。
- **优化思路**：按"服务 / 播放与拦截 / 音源 / 下载 / 运维"分 Tab 或分组卡片；保存条 sticky 在视口底部；离开页面提示未保存；对 `music_path`、轮询间隔等危险项显示影响说明与二次确认；每项标注"即时生效 / 重启生效"。
- **用户收益**：改一个开关不用滚 1700px，也不会静默丢改动。
- **涉及模块**：[index.html:1000-1170](file:///workspace/MusicNest-pqcigx2b/app/templates/index.html#L1000-L1170)、[app.js:1817-1935](file:///workspace/MusicNest-pqcigx2b/app/static/js/app.js#L1817-L1935)
- **验收要点**：任意分组内可保存；切页有未保存提示；保存后提示生效方式。

### R3-10 拦截 / 监控状态在界面上完全不可见

- **现状**：`/api/monitor/status` 已返回 `last_error`、各设备 `failures / state / fingerprint`，但前端仪表盘只用了 `device_count / message_count`；没有"最近拦截事件"列表；`shadow` 模式只写日志，用户无法观察"本会被拦截"。
- **实测证据**：`refreshDashboard` 只取设备数和消息数；`media_watcher.get_status()` 的字段没有渲染入口；未命中语音只写 debug 日志。
- **优化思路**：设备页 / 仪表盘新增"拦截诊断"卡片：运行状态、模式、最近 20 次事件（时间 / 设备 / query / status / 自己曲目 / 动作）、各设备失败数、`last_error`；shadow 模式显示"本会拦截 N 次"；提供"复制诊断信息"。
- **用户收益**：拦截失效时能自助判断是未勾选、token 失效、指纹缺失还是冷却，而不是"小爱没反应"。
- **涉及模块**：[engine/media_watcher.py:207-223](file:///workspace/MusicNest-pqcigx2b/app/engine/media_watcher.py#L207-L223)、[routers/voice.py:26-37](file:///workspace/MusicNest-pqcigx2b/app/routers/voice.py#L26-L37)、[app.js:75-161](file:///workspace/MusicNest-pqcigx2b/app/static/js/app.js#L75-L161)
- **验收要点**：任意一次原生播放后页面出现事件；`last_error` 非空时显著提示；shadow 下能看到候选拦截。

### R3-11 健康度是"假绿灯"：断网时仍显示全部可用

- **现状**：顶栏状态点只看 `/api/status`（恒为 running）；健康卡的酷我写死"可用"；网易云网关 `healthy` 在从未失败时默认为 true，没有主动探测。
- **实测证据**：断网环境仪表盘仍显示"网易云网关 10/10 可用 / 酷我音源 可用 / 小米账号 未登录"；`get_gateway_status` 初始 `fail_count=0`；`kuwo.enabled` 硬编码 true。
- **优化思路**：健康卡改为"最近一次实测"（启动或手动刷新时轻量探测），展示最近成功 / 失败时间；酷我根据最近搜索 / 下载结果给状态；无数据时显示"未验证"而不是绿色"可用"；顶栏灯聚合 monitor / token / 设备勾选三项。
- **用户收益**：能区分"进程在跑"和"音源 / 设备真的可用"，减少误判。
- **涉及模块**：[routers/config.py:47-80](file:///workspace/MusicNest-pqcigx2b/app/routers/config.py#L47-L80)、[app.js:82-83](file:///workspace/MusicNest-pqcigx2b/app/static/js/app.js#L82-L83)、[app.js:128-144](file:///workspace/MusicNest-pqcigx2b/app/static/js/app.js#L128-L144)
- **验收要点**：断网时健康卡显示"未知 / 不可用"；点击刷新能更新探测时间。

### R3-12 设备管理缺少连通性自检、重命名与全选

- **现状**：设备列表只有启用开关、型号、在线状态；没有"这台还能不能放"的试播、没有重命名、没有全选 / 全不选；"启用"的影响没有说明；空态表格 `colspan=5` 与 4 列表头不一致。
- **优化思路**：行内增加"试播 3 秒 / 停止"与"重命名"；表头增加全选；顶部说明"仅启用设备参与语音、拦截与播放"；空态提供"重新扫描设备 / 去登录"；显示最近在线时间。
- **用户收益**：多音箱家庭能快速定位、验证与命名设备，减少"播放跑到别的房间"。
- **涉及模块**：[index.html:763-837](file:///workspace/MusicNest-pqcigx2b/app/templates/index.html#L763-L837)、[app.js:335-372](file:///workspace/MusicNest-pqcigx2b/app/static/js/app.js#L335-L372)、[routers/config.py:166-195](file:///workspace/MusicNest-pqcigx2b/app/routers/config.py#L166-L195)
- **验收要点**：任一台可试播 / 重命名；全选后语音立即生效；空态有明确下一步。

### R3-13 移动端歌词面板 420px 溢出，头部控制被裁

- **现状**：`.playlist-panel` 在窄屏改为 `width:100%`，但 `lyricsPanel` 带内联 `width:420px`，内联样式优先级更高。390px 视口下左边界为 -30px，左侧偏移按钮被裁。
- **实测证据**：390×844 下面板 `w=420, left=-30, right=390`；截图头部 `-0.5s` 被裁。
- **优化思路**：移除内联宽度，改用移动端 / 桌面端两个 class 变体；移动端改成底部抽屉，支持下滑关闭；头部按钮允许换行或收进"更多"。
- **用户收益**：手机能完整看歌词、调偏移，不被裁切。
- **涉及模块**：[index.html:1547-1559](file:///workspace/MusicNest-pqcigx2b/app/templates/index.html#L1547-L1559)、[index.html:477-481](file:///workspace/MusicNest-pqcigx2b/app/templates/index.html#L477-L481)
- **验收要点**：360 / 390 宽度面板宽 ≤ 视口、无负偏移、偏移按钮可点。

### R3-14 移动端音乐库头部被挤成竖排，视图切换难点击

- **现状**：标题、三视图按钮组、五个快捷视图按钮组放在同一个不换行 flex 里。390px 下标题被压成 33px 宽，按钮文字逐字换行。
- **实测证据**：标题 `33×38`；头部 374px，两组按钮 123px + 210px；"最近添加 / 待整理"显示为两行竖排。
- **优化思路**：移动端分两行：第一行标题 + 扫描 / 更多；第二行横向滚动的筛选 pill；或把五个快捷视图收进下拉；保证每个 pill 单行、点击区 ≥ 36px。
- **用户收益**：手机切换歌曲 / 歌手 / 专辑 / 收藏不再挤成一列。
- **涉及模块**：[index.html:841-861](file:///workspace/MusicNest-pqcigx2b/app/templates/index.html#L841-L861)、[index.html:505-511](file:///workspace/MusicNest-pqcigx2b/app/templates/index.html#L505-L511)
- **验收要点**：390px 下标题横排、所有 pill 单行可横向滚动、点击区域足够。

### R3-15 在线搜索结果没有"已在库 / 已下载"标识

- **现状**：结果行只有封面、标题、歌手、专辑、音源、音质、操作；没有和本地曲库比对。用户容易重复下载，下载后还会发现同名文件已存在。
- **优化思路**：搜索接口返回 `library_match`（按 title + artist 归一化查索引），或前端用已加载曲库比对；行内显示"已在库"并禁用 / 改为"重新下载"；下载中显示队列状态。
- **用户收益**：减少重复下载和重复文件，下载前就能判断。
- **涉及模块**：[routers/download.py:32-59](file:///workspace/MusicNest-pqcigx2b/app/routers/download.py#L32-L59)、[app.js:2996-3057](file:///workspace/MusicNest-pqcigx2b/app/static/js/app.js#L2996-L3057)
- **验收要点**：搜索已在库歌曲显示标记；点击提示"已在库"；下载中状态同步。

### R3-16 批量播放入口缺失，且歌单 / 专辑 / 歌手播放忽略当前设备

- **现状**：音乐库没有"播放全部 / 随机播放"；歌单、专辑、歌手的"播放全部"走 `playSongByList`，固定取第一个在线且勾选设备，忽略播放器下拉的 `preferred_device_id`；只有单曲 `playSong` 使用了播放器选择。
- **实测证据**：`playSongByList` 只 `find(d => d.presence === 'online' && d.selected)`；`playSong` 才读取 `playerDeviceSelect`。
- **优化思路**：音乐库标题栏增加"播放全部 / 随机播放"（作用于当前筛选结果）；抽取统一设备解析函数（先 preferred，再第一个在线且勾选）；所有批量入口复用；记住上次选择。
- **用户收益**：大库可一键开播；多音箱时不会"点了卧室却在客厅响"。
- **涉及模块**：[app.js:918-987](file:///workspace/MusicNest-pqcigx2b/app/static/js/app.js#L918-L987)、[app.js:2784-2826](file:///workspace/MusicNest-pqcigx2b/app/static/js/app.js#L2784-L2826)、[routers/player.py:199-209](file:///workspace/MusicNest-pqcigx2b/app/routers/player.py#L199-L209)、[core.py:3071-3088](file:///workspace/MusicNest-pqcigx2b/app/core.py#L3071-L3088)
- **验收要点**：选择设备 B 后从歌单 / 专辑 / 歌手播放全部都到 B；音乐库可一键播放当前筛选。

### R3-17 语音指令页难维护，编辑收藏 / 最近播放指令会改错类型

- **现状**：26 条指令渲染成 52 行 DOM（每条带隐藏编辑行），1440px 宽下页面高 1381px；没有搜索 / 筛选 / 试说；类型下拉没有 `play_favorite` 与 `play_recent`。
- **实测证据**：编辑"播放我喜欢的"时类型下拉 `value=""`；编辑"播放最近播放"时浏览器回退显示为 `play_song`，保存会把类型改错；未命中语音只写 debug 日志，页面无任何记录。
- **优化思路**：顶部增加搜索（类型 / 关键词）与"仅启用"筛选；类型选项由后端枚举动态生成，避免再漏；增加"试说"输入框，调用 dry-run 匹配显示命中类型 / 参数；记录最近 20 条未命中 query，供调词。
- **用户收益**：52 行可维护；不会"编辑一下就改坏指令"；调词有依据，提高一次说对率。
- **涉及模块**：[app.js:2079-2156](file:///workspace/MusicNest-pqcigx2b/app/static/js/app.js#L2079-L2156)、[app.js:2108-2128](file:///workspace/MusicNest-pqcigx2b/app/static/js/app.js#L2108-L2128)、[engine/voice.py:307-398](file:///workspace/MusicNest-pqcigx2b/app/engine/voice.py#L307-L398)、[routers/voice.py:212-300](file:///workspace/MusicNest-pqcigx2b/app/routers/voice.py#L212-L300)
- **验收要点**：收藏 / 最近播放指令编辑保存后类型不变；可搜索 / 筛选；试说显示命中类型与参数；未命中列表可见。

---

## 六、P2：增强与收尾

### R3-18 设置页没有 Server Host 自动探测与连通性测试

- **现状**：Server Host 是纯文本框；只有登录时自动探测一次。NAS IP 变化 / 换路由后仍用旧地址，播放失败只报"播放指令发送失败"。
- **优化思路**：增加"自动检测"（复用 `_detect_lan_server_host`）与"测试连通"（HEAD `/api/status`）；保存时若探测到不同 IP 提示替换；播放失败信息附带当前 `server_host`。
- **用户收益**：换网后能自助修复"音箱不出声"。
- **涉及模块**：[index.html:1003-1007](file:///workspace/MusicNest-pqcigx2b/app/templates/index.html#L1003-L1007)、[core.py:3414](file:///workspace/MusicNest-pqcigx2b/app/core.py#L3414)、[routers/config.py:331](file:///workspace/MusicNest-pqcigx2b/app/routers/config.py#L331)
- **验收要点**：点击自动检测填入当前 LAN IP；测试显示成功 / 失败；localhost 时保存有提示。

### R3-19 在线搜索没有历史、分页与更稳的合并

- **现状**：结果固定取 30 条，无"加载更多"；无搜索历史 / 建议；双源合并只按 `title|artist` 精确归一化，别名、feat.、多歌手仍会分两行。
- **优化思路**：记录最近 10 条搜索（localStorage）；结果支持"加载更多"（offset / limit）；归一化处理 feat. / remix / 多歌手；按音源数量与音质排序。
- **用户收益**：搜同一歌手 / 专辑不用反复输入，长尾结果可翻页。
- **涉及模块**：[app.js:2935-3005](file:///workspace/MusicNest-pqcigx2b/app/static/js/app.js#L2935-L3005)、[routers/download.py:32-59](file:///workspace/MusicNest-pqcigx2b/app/routers/download.py#L32-L59)
- **验收要点**：重进页面能看到历史；可加载第 31–60 条；别名版本合并为一行。

### R3-20 下载中心缺少时间线、搜索与"完成即可用"

- **现状**：任务有 `created_at / updated_at` 但列表不展示；无标题搜索；成功后不能直接试听 / 定位文件；离开下载页后完成没有全局提示；侧栏没有进行中数量。
- **优化思路**：列表加"创建 / 完成时间"与标题搜索；成功行加"播放 / 复制文件路径"；侧栏或顶栏加下载中徽标与完成 toast；空态提供"去在线下载"。
- **用户收益**：批量下载后能判断新旧、快速验收，不必盯着页面。
- **涉及模块**：[app.js:3488-3571](file:///workspace/MusicNest-pqcigx2b/app/static/js/app.js#L3488-L3571)、[routers/download.py:195-260](file:///workspace/MusicNest-pqcigx2b/app/routers/download.py#L195-L260)、[index.html:1325-1371](file:///workspace/MusicNest-pqcigx2b/app/templates/index.html#L1325-L1371)
- **验收要点**：任务行显示时间；可搜索；成功后一键试听；离开页面仍收到完成提示。

### R3-21 歌词只有同名 `.lrc`，非播放歌曲没有入口

- **现状**：P0-2 已交付歌词抽屉，但数据只来自同名 `.lrc`；无歌词时不尝试在线；曲库行 / 专辑弹窗没有"看歌词"入口；无全屏歌词。
- **优化思路**：无本地 `.lrc` 时按 title + artist 在线取歌词并缓存；歌曲行"更多"加"看歌词"（不改变播放）；增加全屏歌词模式。
- **用户收益**：歌词覆盖率提升；不必为了看歌词先让音箱播放。
- **涉及模块**：[music/lyrics.py](file:///workspace/MusicNest-pqcigx2b/app/music/lyrics.py)、[routers/player.py:558-598](file:///workspace/MusicNest-pqcigx2b/app/routers/player.py#L558-L598)、[app.js:1442-1466](file:///workspace/MusicNest-pqcigx2b/app/static/js/app.js#L1442-L1466)
- **验收要点**：无 lrc 的常见歌能在线显示；非当前歌曲可从行内查看；全屏可退出。

### R3-22 错误反馈不统一：62 行 alert 调用、无全局重试

- **现状**：`alert()` 62 行调用、`showToast()` 46 行调用；播放 / 扫描 / 保存失败多为阻塞弹窗且没有重试；`api()` 只返回 `code/msg`，没有统一错误条。
- **优化思路**：统一 toast + 页面内错误条（含重试按钮）；`alert` 仅保留删除确认；区分超时 / 服务未启动 / 后端 500；批量操作汇总失败项。
- **用户收益**：移动端不再被一串弹窗打断，失败可一键重试。
- **涉及模块**：[app.js:57-72](file:///workspace/MusicNest-pqcigx2b/app/static/js/app.js#L57-L72)、[app.js:2757-2776](file:///workspace/MusicNest-pqcigx2b/app/static/js/app.js#L2757-L2776)
- **验收要点**：断网操作出现可重试错误条；连续失败不堆叠弹窗。

### R3-23 危险操作缺少影响面确认与撤销

- **现状**：删除歌手 / 专辑只确认名称，不显示将删除多少文件、哪个目录；"清空已完成 / 清空失败"紧挨状态筛选按钮；没有撤销。
- **优化思路**：确认框列出"将删除 N 个文件、目录 X"；删除专辑要求二次勾选；清空类按钮移到独立"危险区"；单曲删除提供 5 秒撤销（或移到临时目录）。
- **用户收益**：降低误删整张专辑 / 误清失败记录的概率。
- **涉及模块**：[app.js:3852-3885](file:///workspace/MusicNest-pqcigx2b/app/static/js/app.js#L3852-L3885)、[index.html:1336-1343](file:///workspace/MusicNest-pqcigx2b/app/templates/index.html#L1336-L1343)、[routers/library.py:722](file:///workspace/MusicNest-pqcigx2b/app/routers/library.py#L722)
- **验收要点**：删除前显示影响面；取消无副作用；清空与筛选视觉分离。

### R3-24 没有重复歌曲检测与批量整理

- **现状**：同名同歌手的多个文件会同时出现在列表与"最近添加"；"待整理"只能逐条改，没有去重视图。
- **实测证据**：测试库中 `dup.mp3` 与 `dup copy.mp3` 标签完全相同，仪表盘"最近添加"并排出现两条"乱码测试"。
- **优化思路**：新增"重复歌曲"视图（title + artist + duration 归一化分组），展示文件大小 / 路径 / 码率，支持保留最佳一份；批量操作需明确确认。
- **用户收益**：减少重复下载与随机播放重复曲目，为整理提供入口。
- **涉及模块**：[scanner.py](file:///workspace/MusicNest-pqcigx2b/app/music/scanner.py)、[routers/library.py](file:///workspace/MusicNest-pqcigx2b/app/routers/library.py)、[app.js](file:///workspace/MusicNest-pqcigx2b/app/static/js/app.js)
- **验收要点**：重复组可见；可选择保留项；删除有影响面确认。

### R3-25 PWA 与媒体会话不完整

- **现状**：P2-9 已有 manifest 与窄屏卡片，但 manifest 用同一张 PNG 声明 192 / 512，没有 service worker；本机播放没有 Media Session，锁屏 / 耳机键不可控。
- **优化思路**：生成真实 192 / 512 / maskable 图标；加最小 service worker（只缓存 app shell，不缓存 API）；本机播放时设置 `navigator.mediaSession` 的 metadata 与 play / pause / next / prev handler。
- **用户收益**：添加到主屏更像 App，锁屏可控制，移动端体验完整。
- **涉及模块**：[main.py:76-91](file:///workspace/MusicNest-pqcigx2b/app/main.py#L76-L91)、`app/static/`、[app.js:1624-1696](file:///workspace/MusicNest-pqcigx2b/app/static/js/app.js#L1624-L1696)
- **验收要点**：Lighthouse PWA 安装项通过；锁屏显示歌名并可切歌；断网仍能打开壳页。

### R3-26 无鉴权边界在界面上没有任何提示

- **现状**：全站无鉴权、定位内网单用户，但 UI 没有说明；用户可能把 58092 端口直接映射到公网。
- **优化思路**：首次访问 / 设置页顶部固定提示"仅限内网单用户使用，请勿公网暴露"；支持"我已知晓"按浏览器关闭；README 同步；本轮不引入账号体系，保持既定边界。
- **用户收益**：降低误暴露风险，符合项目安全边界。
- **涉及模块**：[index.html](file:///workspace/MusicNest-pqcigx2b/app/templates/index.html)、[app.js](file:///workspace/MusicNest-pqcigx2b/app/static/js/app.js)、`README.md`
- **验收要点**：首次访问可见提示；关闭后不再打扰；设置页可再次查看。

---

## 七、版本建议

| 版本 | 范围 | 理由 |
|---|---|---|
| 补丁版（立即） | R3-01 ~ R3-05，R3-07、R3-08、R3-16、R3-17 | 前五条是"不能用 / 用错"，后四条改动小、感知强 |
| 下一功能版 | R3-06、R3-09 ~ R3-15，R3-18、R3-20 | 集中在播放 / 设置 / 设备 / 下载的闭环 |
| 后续按需 | R3-19、R3-21 ~ R3-26 | 需要新接口或交互设计，收益偏增强 |

**明确不做 / 需先确认**：公网访问、多用户与账号体系；新增音源；自动移动 / 重命名音乐文件；多房间同步。以上均超出本轮范围，且第一项必须先做鉴权再谈功能。

---

## 八、验证环境与证据索引

- 独立虚拟环境 Python 3.13 + FastAPI / uvicorn；临时目录 `/tmp/mn`，监听 `127.0.0.1:18092`；仓库配置零改动。
- 测试曲库 8 首 mp3（含 1 个同名 `.lrc`、1 个无标签、1 组同名同标签重复文件、2 个歌手 / 4 张专辑）。
- 浏览器：`/opt/google/chrome/chrome` headless + CDP；桌面 1440×900，移动 390×844。
- 关键测量：
  - CDN 阻断：`window.bootstrap === undefined`，`MN.showAlbumSongs` 抛 `bootstrap is not defined`。
  - 移动播放器：bar 788–844；定时 / 模式 / 队列 / 歌词按钮 `top=852`；播放键 810–852；音量与设备 `display:none`。
  - 移动歌词：面板 420px、`left=-30`。
  - 移动音乐库头部：标题 33×38；两组按钮 123 + 210。
  - 设置页：卡片高 1715px、23 个控件、保存按钮 top 1809；未保存切页后值恢复 0.2、按钮禁用。
  - 封面：无封面请求 3 次均 404、0.178s；8 行列表产生 24 个 img。
  - 搜索空态：`zzzz-no-match` → 0 行、tbody 空、计数仍"共 8 首"；专辑 / 歌手 0 卡片无文案。
  - 收藏：`/api/music/history` 对已收藏歌曲返回 `favorite=false`。
  - 队列：`current_index=1` 时点击第 5 行"下一首播放"，插入位置 5 并复制一份。
  - 音质：提交 `format_type=mp3`，任务列表显示 `FLAC`。
  - 语音页：26 条指令 / 52 行 DOM / 1381px；编辑 `play_favorite` 下拉为空，`play_recent` 回退为 `play_song`。
  - 健康度：断网下仍显示"网易云网关 10/10 可用、酷我音源 可用"。
- 限制：沙箱无小爱音箱与小米账号，设备侧播放 / 拦截真机行为未实测；酷我 / 网易云外网搜索与下载未真实成功，仅验证请求构造、格式覆盖与失败提示；本轮所有结论不依赖真机即可复现的部分均已实测。
