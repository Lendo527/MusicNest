# MusicNest 第四轮可优化项审阅（2026-12-15）

- **审阅基线**：`main` @ `2f30ec2`（第三轮 26 条体验修复已合并）
- **范围**：播放 / 曲库 / 在线搜索 / 歌词 / 下载 / 设备 / 设置 / 移动端 / 空态 / 错误提示 / 性能感知
- **方式**：读代码 + 临时目录起服务实测（`/tmp/mn4`，仓库配置零改动）+ 浏览器 1440×900 / 390×844 两档走查 + 接口计时
- **联网条件**：酷我 CDN 可用；网易云 10 个第三方网关全部不可达（正好覆盖"外部依赖失效"场景）
- **结论**：本轮只分析、不改业务代码；业务代码与配置零改动，仅新增本报告文件（未提交）

---

## 一、结论先行

1. **第三轮把"看得见的坑"填掉了，第四轮最突出的问题变成"主链路的时间与承诺不成立"**：在线搜索一次要 **20–28 秒**（酷我 0.5 秒就返回，却被网易云 10 个网关串行超时拖住），失败后只显示"未找到歌曲"；下载页提示"仍会重新下载"，后端却按文件大小直接跳过并把任务标成"已完成"。
2. **健康度仍在"报喜不报忧"**：10 个网易云网关刚刚全部失败、`fail_count=1`，仪表盘仍显示 **"网易云网关 10/10 可用"**。第三轮 R3-11 的验收条件（断网时显示未知/不可用）实际未达成。
3. **第三轮新增的两个"最后一公里"缺陷**：双源合并把同一音源的 7 个版本并成一行（"7 源"、7 个酷我按钮、操作列被裁切）；本机播放的时间显示成 **"00:2.109664"**，且播放中按钮图标仍是"播放"。
4. **移动端曲库的卡片化"能看不能用"**：每条歌曲 **241px**，一屏只能看到 **3 首**，且标题/歌手/专辑三行各重复一张封面（同一首歌 3 张相同缩略图）。
5. **剩余缺口集中在"可观测与可恢复"**：扫描不能取消、没有剩余时间；错误提示只有一条全局 toast、没有重试、断网文案是英文 `Failed to fetch`；危险配置（`music_path`）没有影响说明与二次确认。

与前三轮的关系：以下 15 条均不在 `optimization-list.html`（P0-1~P2-10）、`BUG-REPORT-2026-12-15.md`（S/H/M/L）、`REVIEW-2026-12-15-round2` 与第三轮 `R3-01~R3-26` 的已完成范围内；标注为"第三轮剩余"的条目，均为第三轮验收条件未达成或明确延后的部分，附有实测证据。

---

## 二、第三轮 26 条的实测复核（先确认哪些不要再提）

| 第三轮条目 | 本轮实测结论 | 证据 |
|---|---|---|
| R3-01 Bootstrap 本地化 | **通过**：CDP 阻断 `cdn.jsdelivr.net` 后 `typeof bootstrap === "object"`、专辑弹窗可开、侧栏 fixed 正常 | 拦截 CDN 实测 |
| R3-02 移动端播放器分层 | **通过**：390px 下播放条 56px，仅"播放/更多"常驻，更多面板 228px 在视口内 | 播放条 `788–844`，更多面板 `559–788` |
| R3-03 首装设备横幅 | **横幅通过、自动启用未验证**：0 台启用时黄色横幅 + "去启用"常驻；无真机无法验证登录后自动勾选首台 | 390px 截图 |
| R3-04 队列"下一首播放" | **部分通过**：位置已正确插到 `current_index+1`，但仍会**复制**已有曲目（验收要求"只保留一份"未达成） | 队列 10→11，出现两首"晴天"（R4-07） |
| R3-05 封面 404 / ffmpeg 风暴 | **通过**：无封面返回默认图 200，重复请求 2–12ms，`.nocover` 生效 | `/api/music/cover/0` 3 次均 200、≤12ms |
| R3-06 音质选择 | **通过（搜索侧）**：酷我返回真实格式（FLAC/192K/320K/128K）；**但下载侧被"已存在"跳过，见 R4-02** | 搜索结果 formats 与任务格式一致 |
| R3-07 搜索空态/计数 | **通过**：无结果显示"没有匹配结果 + 清除搜索 + 去在线下载"，计数为"筛选 N / 共 M" | 390px 实测 |
| R3-08 收藏五视图一致 | **通过**：`recent/suspects/favorites` 均返回 `favorite` 字段 | `/api/music/recent` 返回 `favorite:false/true` |
| R3-09 设置页分组/保存条 | **通过**：5 个可折叠分组，页高 1461px，保存条 sticky 在视口内；有未保存确认 | 保存条 `top=773/900`，33 个控件 |
| R3-10 拦截诊断卡 | **部分通过**：轨道状态、模式、pending、last_error、最近事件字段齐全；无设备故无事件可验证 | 设备页截图 |
| R3-11 健康度"假绿灯" | **未通过**：全部网关失败仍显示 10/10 可用；酷我无实测状态 | R4-03 |
| R3-12 设备全选/说明 | **部分通过**：全选与说明已上线；**试播、重命名、最近在线时间未做** | R4-11 |
| R3-13 移动歌词面板 | **通过**：390px 面板宽 390、无负偏移，偏移按钮可点 | `left=0,right=390` |
| R3-14 移动音乐库头部 | **通过**：标题横排，8 个 pill 单行横向滚动 | 截图与测量 |
| R3-15 在线搜索"已在库" | **通过**：晴天出现"已在库"绿色徽标 | 搜索结果截图 |
| R3-16 批量播放/设备解析 | **通过**：库头有"播放全部/随机播放"，统一 `resolvePlayDevice` | 代码与页面 |
| R3-17 语音指令页可维护 | **部分通过**：搜索、仅启用、类型补全已做；**"试说"与未命中记录未做** | R4-12 |
| R3-18 Server Host 自检 | **通过**：自动检测填入 `http://10.51.158.0:58092` 并提示确认 | 实测 |
| R3-19 搜索历史 | **通过**：聚焦展开"晴天 / 清空历史"；加载更多未做 | 实测 |
| R3-20 下载时间线/搜索/试听 | **通过**：任务行有创建/完成时间、标题搜索、成功行试听 | 下载页截图 |
| R3-21 歌词 | **按计划延后**：仍只读同名 `.lrc`，无行内入口（R4-15） | 歌词面板文案 |
| R3-22 统一错误反馈 | **部分通过**：62 处 `alert` 已清零；**无重试、无超时区分、离线文案为英文** | R4-13 |
| R3-23 危险操作确认 | **通过**：删除歌曲/歌手/专辑显示影响面（文件数/目录） | 代码 `_deleteImpactText` |
| R3-24 重复歌曲检测 | **明确不做**（第三轮已界定） | — |
| R3-25 PWA/媒体会话 | **部分通过**：Media Session 已接；manifest 192/512 仍指向同一张 1024 图标 | `main.py:86-89` |
| R3-26 内网提示 | **通过**：首次访问横幅 + "我已知晓" | 390px 截图 |

> 结论：第三轮 26 条中 **16 条通过、7 条部分通过、1 条未通过（R3-11）、1 条按计划延后（R3-21）、1 条明确不做（R3-24）**。本轮不重复"首次实现"，只处理下列剩余/新问题。

---

## 三、优先级分布

| 优先级 | 条数 | 定义 | 建议节奏 |
|---|---:|---|---|
| P0 | 3 | 主链路不可用 / 结果与承诺不一致，用户可直接感知 | 下一补丁版立即处理 |
| P1 | 3 | 明显体验缺陷，改动集中在现有前后端结构 | 一个版本内交付 |
| P2 | 9 | 增强与收尾，需要少量新接口或交互设计 | 按需分批 |

---

## 四、P0：主链路的时间与承诺

### R4-01 在线搜索 20–28 秒，失败只说"未找到歌曲"

- **现状**：`/api/search/online` 把酷我、网易云放进 `asyncio.gather`（[download.py:66-84](file:///workspace/MusicNest-sdv6xix1/app/routers/download.py#L66-L84)），但网易云侧 `_netease_request` 是**串行遍历 10 个网关、每个 10 秒超时**（[netease.py:148-200](file:///workspace/MusicNest-sdv6xix1/app/search/netease.py#L148-L200)、网关表 [netease.py:115-127](file:///workspace/MusicNest-sdv6xix1/app/search/netease.py#L115-L127)）。前端 `api()` 是裸 `fetch`，无超时、无取消（[app.js:92-111](file:///workspace/MusicNest-sdv6xix1/app/static/js/app.js#L92-L111)、[app.js:3557-3595](file:///workspace/MusicNest-sdv6xix1/app/static/js/app.js#L3557-L3595)）。
- **实测证据**：
  - 酷我单源 0.5 秒返回 30 条（合并后 24 行）；
  - 网易云单源 **20.1 秒**（UI）/ **26.4 秒**（curl），返回 `data: []`；
  - "全部音源" **28.4 秒**——酷我结果早已就绪，仍要等网易云超时；
  - 结束后页面只显示"共 0 条 / 未找到歌曲"，没有任何"网关不可用 / 未配置 Cookie"的提示；
  - 同样关键词再搜一次仍要 20 秒以上（无缓存）。
- **优化方案**：
  1. 网关探测改为**并发竞速**（`asyncio.wait(FIRST_COMPLETED)` 或按历史成功率排序 + 单网关 3s），整体预算 6–8s，超预算即返回已拿到的最佳结果；
  2. "全部音源"改为**分源逐步返回**：酷我结果先渲染，网易云后到再合并（两次请求或 SSE），不让单源失败阻塞；
  3. 失败要给出**可操作原因**：`未配置网易云 Cookie` / `10 个网关全部超时（最近失败 20:37）` / `网关冷却中`；
  4. 前端加 `AbortController`（8s）+ 取消按钮 + 保留上次结果 + 关键词级缓存（TTL 5 分钟）；
  5. 不引入新依赖，保持单用户内网定位。
- **用户收益**：点搜索 1 秒内看到酷我结果；网易云坏掉时不再"假装没这首歌"，也不会把 28 秒误认为服务卡死。
- **涉及模块**：[app/search/netease.py](file:///workspace/MusicNest-sdv6xix1/app/search/netease.py#L148-L200)、[app/routers/download.py](file:///workspace/MusicNest-sdv6xix1/app/routers/download.py#L56-L84)、[app/static/js/app.js](file:///workspace/MusicNest-sdv6xix1/app/static/js/app.js#L3557-L3595)
- **验收要点**：
  - `source=kuwo` ≤ 3s 出结果；
  - `source=netease` 全部网关不可用时 ≤ 8s 返回且展示具体原因，不再显示"未找到歌曲"；
  - `source=all` 在网易云不可用时 ≤ 3s 即可看到酷我分组；
  - 8s 内可点"取消"，按钮状态恢复；
  - 同关键词二次搜索 ≤ 0.3s（缓存）。

### R4-02 音质升级下载被"文件已存在"静默跳过，前端却承诺"仍会重新下载"

- **现状**：下载前用"目标路径存在 + 大小 ≥ `min_size` + `.id3done` 存在"判定完成（[worker.py:663-691](file:///workspace/MusicNest-sdv6xix1/app/download/worker.py#L663-L691)）；`min_size` 只识别 `flac`(100KB) 与 `mp3`(30KB)，**`320k/192k/128k` 全部落到默认 10KB**（[worker.py:176-185](file:///workspace/MusicNest-sdv6xix1/app/download/worker.py#L176-L185)）。前端"已在库"仍允许下载并明确提示"仍会重新下载"（[app.js:3725-3728](file:///workspace/MusicNest-sdv6xix1/app/static/js/app.js#L3725-L3728)）。
- **实测证据**：对已存在的《晴天》（56,501 字节、7.03 秒、64kbps）提交 `format_type=320k` 下载，任务返回 `success`，`file_path` 指向原文件，但**文件大小与 mtime 完全未变**（仍 56,501 字节 / 7.03 秒）。即：用户以为升级/重下了 320K，实际拿到的是旧文件。
- **优化方案**：
  1. "已存在"判定改为**音质达标**：读取现有文件码率/格式，与目标音质比较，不达标则下载到 `.part` 后**原子替换**（或保留 `.bak`）；
  2. `_min_size_for_format` 补 `320k≥800KB`、`192k≥500KB`、`128k≥300KB`、`flac≥1MB`，并统一在入队时把 `320k/192k/128k` 归一化为 `mp3` 参与判定；
  3. 任务状态区分 `success`（真下载）/`skipped`（已达标）/`upgraded`（替换成功），下载页与 Toast 明确显示；
  4. 前端"已在库"徽标旁补充"现有 128K，可升级 320K"。
- **用户收益**：音质选择真正生效；不再出现"显示已完成，音箱里还是旧音质"的隐形降级。
- **涉及模块**：[app/download/worker.py](file:///workspace/MusicNest-sdv6xix1/app/download/worker.py#L176-L185)、[app/download/tracker.py](file:///workspace/MusicNest-sdv6xix1/app/download/tracker.py)、[app/static/js/app.js](file:///workspace/MusicNest-sdv6xix1/app/static/js/app.js#L3721-L3750)
- **验收要点**：
  - 已有 128K 文件 → 选 320K 下载 → 文件码率 ≥ 300kbps，任务显示"已升级"；
  - 同音质重复下载 → 显示"已存在，已跳过"，不再伪装成新下载；
  - 被截断的文件（小于音质阈值）会重新下载；
  - 替换过程不产生半截文件（可断电恢复）。

### R4-03 健康度仍会"10/10 可用"：全网关失败也全绿

- **现状**：`healthy` 的判定是 `fail_count < 3`，与"最近一次是否成功、失败发生于何时"无关（[netease.py:61-79](file:///workspace/MusicNest-sdv6xix1/app/search/netease.py#L61-L79)）；酷我状态在接口里写死 `enabled: true`（[routers/config.py:79](file:///workspace/MusicNest-sdv6xix1/app/routers/config.py#L79)），没有最近搜索/下载成败记录。
- **实测证据**：在网易云搜索连续失败后查询 `/api/sources/health`：10 个网关全部 `fail_count=1`、`last_fail_at` 为当前时间，但 `healthy` 全为 `true`；仪表盘卡片显示 **"网易云网关 10/10 可用"**，与事实完全相反（酷我显示"未验证"是对的）。
- **优化方案**：
  1. `healthy` 改为"最近一次实测成功"或"`fail_count==0` 且最近成功时间在 10 分钟内"，并返回 `last_ok_at`、`cooldown_until`；
  2. 仪表盘统计改为 **"可用 X/Y · 最近探测 HH:MM"**，有失败时列出"失败 N 次 / 冷却中"；
  3. 酷我记录最近一次搜索/下载的成功与失败时间，失败时显示"最近失败"；
  4. 全部网关失败且无 Cookie 时，仪表盘 + 设置页给一条可操作提示（"粘贴 MUSIC_U 或改用酷我"）；
  5. 顶栏状态点把"音源全灭"纳入黄色告警。
- **用户收益**：断网/网关失效时第一时间知道"是音源坏了"，不用等下载失败或翻 `debug.log`。
- **涉及模块**：[app/search/netease.py](file:///workspace/MusicNest-sdv6xix1/app/search/netease.py#L61-L79)、[app/routers/config.py](file:///workspace/MusicNest-sdv6xix1/app/routers/config.py#L61-L81)、[app/static/js/app.js](file:///workspace/MusicNest-sdv6xix1/app/static/js/app.js#L182-L240)
- **验收要点**：
  - 全部网关失败时卡片不出现"10/10 可用"，而显示"0/10 或不可用 + 失败时间"；
  - 任一网关恢复后 1 个刷新周期内转绿并显示探测时间；
  - 断网时顶栏状态点为黄/红，tooltip 含"音源不可用"；
  - 酷我连续失败后显示"最近失败"，恢复后显示"最近成功"。

---

## 五、P1：第三轮交付的"最后一公里"

### R4-04 双源合并把同一音源的多个版本并成一行："7 源" + 7 个相同按钮 + 操作列裁切

- **现状**：合并键只有归一化的 `title|artist`（[app.js:3599-3617](file:///workspace/MusicNest-sdv6xix1/app/static/js/app.js#L3599-L3617)），同源不同专辑/版本也进同一组；"N 源"直接用 `g.items.length`，每个 item 都渲染一个下载按钮（[app.js:3642-3683](file:///workspace/MusicNest-sdv6xix1/app/static/js/app.js#L3642-L3683)），音质下拉只取 `g.items[0].formats`。
- **实测证据**：酷我搜"晴天"返回 30 条 → 合并成 24 行，第一行是《晴天》周杰伦/**7 个酷我版本**，显示"7 源"、7 个"酷我"下载按钮；表格 `table-layout:fixed` 的 60px 操作列被撑破，"试听/酷我"按钮纵向裁切（截图 `15-search-results.png`）。
- **优化方案**：
  1. 分组键加入专辑（或时长容差）区分版本；"N 源"按 `source` 去重计数，不再等于条目数；
  2. 每个音源只展示**一个最佳版本**，其余折叠为"更多版本（6）"下拉，选择后音质下拉随之切换；
  3. 操作列改为"试听 + 择优下载"主按钮 + 每源下拉，列宽自适应或收进 `dropdown`；
  4. 保持双源时最多 2 个徽标，避免"7 源"误导。
- **用户收益**：结果短、按钮少、不裁切；可以选择"叶惠美版"还是"演唱会版"，而不是被塞 7 个同名按钮。
- **涉及模块**：[app/static/js/app.js](file:///workspace/MusicNest-sdv6xix1/app/static/js/app.js#L3597-L3683)、[app/templates/index.html](file:///workspace/MusicNest-sdv6xix1/app/templates/index.html#L1560-L1575)
- **验收要点**：
  - 同一首歌同源多版本 → 1 行、1 个该源徽标、可展开"更多版本"；
  - 双源命中 → 2 个源徽标，不再出现"N 源"误导；
  - 1280px / 390px 下操作列不裁切、按钮不竖排断字；
  - 音质下拉与实际选中的版本一致。

### R4-05 移动端歌曲卡片每条 241px，一屏 3 首，3 个重复封面

- **现状**：`.mn-cards` 把每个 `td` 变成 `flex` 行并用 `::before` 显示表头（[index.html:578-627](file:///workspace/MusicNest-sdv6xix1/app/templates/index.html#L578-L627)）；而歌曲行本身在标题/歌手/专辑三列各放了一张 28px 封面（[app.js:843-861](file:///workspace/MusicNest-sdv6xix1/app/static/js/app.js#L843-L861)），卡片化后三张相同封面各占一行。
- **实测证据**（390×844，10 首库）：每条卡片 **241px**，视口内只能看到 **3 首**；每张卡片 3 个 `img`、7 行标签；左侧标签列约占 40% 宽度，右侧值靠右对齐；"操作"行贴近播放条。1510 首时分页 300 首/页 → 每页需滚动约 72000px。
- **优化方案**：
  1. 移动端改用**专用紧凑卡片**（不复用表格单元格）：40px 封面 + 标题（单行省略）+ "歌手 · 专辑" 副标题 + 时长/格式小 chip + 右侧"更多"菜单；
  2. 播放/加入歌单/收藏/编辑/删除收进"更多"底部菜单或左滑操作；
  3. 隐藏 `#`、`格式` 单独行；目标单条 **72–88px**；每页 50 首 + 无限滚动；
  4. 桌面表格保持不变。
- **用户收益**：手机上从"一屏 3 首"提升到"一屏 8–10 首"，滚动不再是无意义的封面重复。
- **涉及模块**：[app/templates/index.html](file:///workspace/MusicNest-sdv6xix1/app/templates/index.html#L578-L627)、[app/static/js/app.js](file:///workspace/MusicNest-sdv6xix1/app/static/js/app.js#L834-L886)、[app/static/js/app.js](file:///workspace/MusicNest-sdv6xix1/app/static/js/app.js#L888-L975)
- **验收要点**：
  - 390px 下第一屏可见 ≥ 7 首；
  - 每条只出现一次封面；
  - 播放/收藏/删除仍可 2 次点击内完成；
  - 分页/滚动到底部可加载下一页，且不出现横向滚动条。

### R4-06 本机播放的时间是"00:2.109664"，播放中按钮仍显示"播放"

- **现状**：`formatDuration` 对秒数没有取整（[app.js:827-832](file:///workspace/MusicNest-sdv6xix1/app/static/js/app.js#L827-L832)），本机播放 `timeupdate` 直接传 `audio.currentTime` 浮点（[app.js:2062-2068](file:///workspace/MusicNest-sdv6xix1/app/static/js/app.js#L2062-L2068)）；同时 `updatePlayerUI` 按服务端 `is_playing` 覆盖图标并 `stopProgressPoll()`（[app.js:1592-1601](file:///workspace/MusicNest-sdv6xix1/app/static/js/app.js#L1592-L1601)），本机播放时服务端是暂停态。
- **实测证据**（1440×900，本机播放开启）：进度显示 `00:2.859492 / 00:07`；`#playerPlayIcon` 仍为 `bi bi-play-fill`，但音频确实在播放（时间在走）；点击"下一首"后歌曲切换、时间继续递增，图标仍是 play。
- **优化方案**：
  1. `formatDuration` 用 `Math.floor`，`0` 显示 `00:00`（当前返回 `--:--`）；
  2. `localPlaybackEnabled` 时图标与播放态以 `localAudio.paused` 为准，服务端状态只同步歌名/封面/时长，不再覆盖图标、不再 `stopProgressPoll()`；
  3. 暂停/恢复本机播放时同步更新图标与 Media Session 播放态。
- **用户收益**：本机播放（深夜/电脑听歌）的进度与按钮终于可信，不会误判"没在播"。
- **涉及模块**：[app/static/js/app.js](file:///workspace/MusicNest-sdv6xix1/app/static/js/app.js#L827-L832)、[app/static/js/app.js](file:///workspace/MusicNest-sdv6xix1/app/static/js/app.js#L1554-L1601)、[app/static/js/app.js](file:///workspace/MusicNest-sdv6xix1/app/static/js/app.js#L2056-L2151)
- **验收要点**：
  - 本机播放显示 `mm:ss` 且逐秒递增，无小数；
  - 播放中图标为"暂停"，点击后变"播放"且音频暂停；
  - 切歌后时间从 0 开始；
  - 音箱播放路径的显示不受影响。

---

## 六、P2：增强与收尾

### R4-07 队列"下一首播放"会复制已有曲目（R3-04 验收未达成）

- **现状**：前端只提交歌曲、后端默认插到 `current_index+1`（[app.js:1496-1504](file:///workspace/MusicNest-sdv6xix1/app/static/js/app.js#L1496-L1504)），但没有"移动/去重"语义。
- **实测证据**：`current_index=1`，对第 6 行《晴天》点"下一首播放"，队列由 10 首变 11 首，第 3、4 首都是《晴天》（重复调用后再变 12 首）。第三轮验收写的"队列只保留一份"未达成。
- **优化方案**：若目标曲已在队列中，提供"移动到下一首"（先从原位置删除再插入）；或在插入后提示"队列中已有该曲，已移动/已复制"；按钮文案与行为一致（"下一首播放"→允许重复但明确；"移动到下一首"→去重）。
- **用户收益**：不会出现"点了插队，结果列表里两首一样的歌"。
- **涉及模块**：[app/routers/player.py](file:///workspace/MusicNest-sdv6xix1/app/routers/player.py#L395-L445)、[app/static/js/app.js](file:///workspace/MusicNest-sdv6xix1/app/static/js/app.js#L1496-L1513)
- **验收要点**：对已在队列的曲目执行插队后，队列不出现重复项或明确提示"已复制"；`current_index` 仍指向正在播放的曲目。

### R4-08 在线试听固定解析 FLAC：30 秒试听要拉 55MB

- **现状**：`/api/music/preview/resolve` 不接收音质参数，直接按最高音质解析（[library.py:494+](file:///workspace/MusicNest-sdv6xix1/app/routers/library.py#L494)）；`/api/music/preview` 透传整文件，没有字节/Range 上限（[library.py:447+](file:///workspace/MusicNest-sdv6xix1/app/routers/library.py#L447)）；前端 30 秒停止是纯客户端行为（[app.js:3690-3720](file:///workspace/MusicNest-sdv6xix1/app/static/js/app.js#L3690-L3720)）。
- **实测证据**：`preview/resolve` 返回 `kw-er.kuwo.cn/.../*.flac?bitrate$2000`；通过预览代理一次请求 `200`、**55,397,039 字节**；追加 `&quality=320k/128k` 均被忽略，仍返回 FLAC。
- **优化方案**：试听默认解析 128K/320K MP3（FLAC 作为可选项）；预览接口限制前 1–2MB 或 45 秒，支持 `Range`；前端 30 秒后 `abort()` 并释放。
- **用户收益**：手机流量/弱 NAS 下试听更快，30 秒试听不再拉整张 FLAC。
- **涉及模块**：[app/routers/library.py](file:///workspace/MusicNest-sdv6xix1/app/routers/library.py#L447-L520)、[app/static/js/app.js](file:///workspace/MusicNest-sdv6xix1/app/static/js/app.js#L3686-L3720)
- **验收要点**：试听首字节 < 1s；单次试听流量 < 3MB；FLAC-only 曲目仍可试听；停止后无持续下载。

### R4-09 扫描不能取消、没有剩余时间，且用 GET 触发有副作用的扫描

- **现状**：`GET /api/music/scan` 启动后台扫描（[library.py:75-94](file:///workspace/MusicNest-sdv6xix1/app/routers/library.py#L75-L94)），进度只有 `processed/total/current/added/removed/failed`，没有取消接口与预计剩余时间。
- **实测证据**：1510 个文件扫描耗时约 **51 秒**（31 个/秒）；进度里 `current` 在 `bulk_1154 → bulk_951` 间跳动（并发扫描），无 ETA；扫描中无任何取消入口。
- **优化方案**：改为 `POST /api/music/scan` 并保留 GET 兼容；新增 `POST /api/music/scan/cancel` 与 `cancelled` 状态；进度补充 `elapsed/eta/files_per_sec`；前端"取消扫描"+剩余时间；对 2 万首库给出"预计 X 分钟"。
- **用户收益**：万首库误触扫描可止损，不必等十几分钟；也避免预取/爬虫 GET 触发扫描。
- **涉及模块**：[app/routers/library.py](file:///workspace/MusicNest-sdv6xix1/app/routers/library.py#L75-L100)、[app/music/scanner.py](file:///workspace/MusicNest-sdv6xix1/app/music/scanner.py)、[app/static/js/app.js](file:///workspace/MusicNest-sdv6xix1/app/static/js/app.js#L661-L735)
- **验收要点**：扫描中点击取消 ≤ 5s 停止且索引保持一致；显示速度与剩余时间；GET 不再改变状态。

### R4-10 危险配置项没有影响说明与二次确认

- **现状**：设置页把 `music_path` 与普通文本框同等对待（[index.html:1258-1262](file:///workspace/MusicNest-sdv6xix1/app/templates/index.html#L1258-L1262)），保存时直接提交（[app.js:2313-2358](file:///workspace/MusicNest-sdv6xix1/app/static/js/app.js#L2313-L2358)）；而修改路径会后台重建索引。
- **实测证据**：改 `music_path` 保存后无确认、无"正在重建索引"提示，只有接口 200 与"保存成功"。
- **优化方案**：`music_path`、`poll_interval`、轨道 2 轮询间隔变更时二次确认，文案说明影响（"将清空索引并重新扫描 N 首，期间可能短暂无数据"）；保存后展示重建进度（复用扫描进度条）。
- **用户收益**：避免误改路径导致"曲库突然空了"。
- **涉及模块**：[app/templates/index.html](file:///workspace/MusicNest-sdv6xix1/app/templates/index.html#L1238-L1269)、[app/static/js/app.js](file:///workspace/MusicNest-sdv6xix1/app/static/js/app.js#L2313-L2358)、[app/routers/config.py](file:///workspace/MusicNest-sdv6xix1/app/routers/config.py)
- **验收要点**：更改路径必须确认；取消不落盘；保存后页面出现重建进度并自动刷新列表。

### R4-11 设备页没有"试播 / 重命名 / 最近在线"（R3-12 剩余）

- **现状**：设备行只有启用开关、型号、在线状态；全选与顶部说明已做（[index.html:984-1000](file:///workspace/MusicNest-sdv6xix1/app/templates/index.html#L984-L1000)、[app.js:335-372](file:///workspace/MusicNest-sdv6xix1/app/static/js/app.js#L335-L372)），没有试播、别名、最近在线时间。
- **实测证据**：0 设备环境只能看到"未配置小米账号"；代码中无试播/重命名端点与入口。
- **优化方案**：行内"试播 3 秒/停止"（复用 `/api/device/play` 白名单 URL）；重命名写入本地 `device_aliases`（不依赖 MiOT），全站显示别名；补充"最近在线时间"；离线设备按钮置灰。
- **用户收益**：多音箱家庭能快速确认"这台还能不能放"，也能把 `lamp.xxx` 改成"客厅"。
- **涉及模块**：[app/templates/index.html](file:///workspace/MusicNest-sdv6xix1/app/templates/index.html#L980-L1020)、[app/static/js/app.js](file:///workspace/MusicNest-sdv6xix1/app/static/js/app.js#L335-L412)、[app/routers/config.py](file:///workspace/MusicNest-sdv6xix1/app/routers/config.py#L166-L195)
- **验收要点**：任一台可试播且可停止；重命名后播放器/设备页/仪表盘一致显示别名；离线设备不可试播并有提示。

### R4-12 语音调词闭环缺"试说"与未命中记录（R3-17 剩余）

- **现状**：未命中只写日志（[voice.py:382](file:///workspace/MusicNest-sdv6xix1/app/engine/voice.py#L382)）；语音页只有搜索、仅启用、类型补全（[app.js:2079-2156](file:///workspace/MusicNest-sdv6xix1/app/static/js/app.js#L2079-L2156)），没有试说与未命中列表。
- **实测证据**：语音页 26 条指令渲染 52 行 DOM；类型下拉已含 `play_favorite/play_recent`；找不到任何 dry-run 接口或"最近未命中"入口。
- **优化方案**：新增 `POST /api/voice/test {text}`，返回命中 `type/param/score/source`（不触发真实播放）；页面加"试说"输入；内存环形缓冲记录最近 20 条未命中 query，支持"一键加关键词"。
- **用户收益**：调词有依据，提高"一次说对"的概率，减少反复喊话。
- **涉及模块**：[app/engine/voice.py](file:///workspace/MusicNest-sdv6xix1/app/engine/voice.py#L300-L404)、[app/routers/voice.py](file:///workspace/MusicNest-sdv6xix1/app/routers/voice.py#L212-L300)、[app/static/js/app.js](file:///workspace/MusicNest-sdv6xix1/app/static/js/app.js#L2079-L2156)
- **验收要点**：试说显示命中类型/参数或"未命中"；未命中列表可见且可添加关键词；试说不产生播放/拦截副作用。

### R4-13 错误恢复缺口：单条 toast、无重试、离线文案是英文

- **现状**：`showToast` 只维护一个全局元素，新消息直接覆盖（[app.js:3294-3315](file:///workspace/MusicNest-sdv6xix1/app/static/js/app.js#L3294-L3315)）；`api()` 捕获后统一提示 `网络错误: Failed to fetch`，请求没有超时（[app.js:92-111](file:///workspace/MusicNest-sdv6xix1/app/static/js/app.js#L92-L111)）；没有任何重试入口。
- **实测证据**：服务重启瞬间的页面请求出现 `ERR: API Error: ... TypeError: Failed to fetch`（英文原文），toast 2 秒后消失，用户无法重试。
- **优化方案**：请求级超时（普通 8s / 搜索 30s）与错误分类（离线 / 服务未启动 / 500 / 超时）；错误条内提供"重试"按钮；连续失败合并为一条并显示次数；中文文案。
- **用户收益**：断网/服务重启后能一键恢复，不用刷新整页。
- **涉及模块**：[app/static/js/app.js](file:///workspace/MusicNest-sdv6xix1/app/static/js/app.js#L85-L111)、[app/static/js/app.js](file:///workspace/MusicNest-sdv6xix1/app/static/js/app.js#L3294-L3315)
- **验收要点**：断网点击播放出现"无法连接服务 + 重试"；恢复后重试成功且不重复入队；连续失败只出现一条提示。

### R4-14 空态与危险操作布局：下载空态无 CTA，13 个筛选/清空按钮挤一排

- **现状**：下载空态只有"暂无下载任务"（[app.js:4164-4168](file:///workspace/MusicNest-sdv6xix1/app/static/js/app.js#L4164-L4168)）；页头一行同时放 6 个状态筛选 + 4 个"清空"（已完成/失败/已取消/全部终态）+ 批量重试 + 音源 + 搜索（[index.html:1625-1640](file:///workspace/MusicNest-sdv6xix1/app/templates/index.html#L1625-L1640)）。
- **实测证据**：1280px 截图可见 13 个控件同排，"清空失败/清空全部终态"与状态筛选紧邻；空态无"去在线下载"入口。
- **优化方案**：空态加"去在线下载"按钮；清空类收进"危险操作"下拉并二次确认；状态筛选与清空用分隔线/间距分组；移动端折叠为"筛选"与"更多"。
- **用户收益**：降低误清空概率，空库有明确下一步。
- **涉及模块**：[app/templates/index.html](file:///workspace/MusicNest-sdv6xix1/app/templates/index.html#L1607-L1660)、[app/static/js/app.js](file:///workspace/MusicNest-sdv6xix1/app/static/js/app.js#L4101-L4227)
- **验收要点**：空态可一键跳转在线下载；清空需二次确认且与筛选分离；390px 下工具栏不溢出。

### R4-15 歌词只有同名 `.lrc`，曲库行没有入口（第三轮明确延后，建议只补最小入口）

- **现状**：歌词只在播放后、从同名 `.lrc` 加载（[app.js:1874-1912](file:///workspace/MusicNest-sdv6xix1/app/static/js/app.js#L1874-L1912)）；无歌词时提示"可将同名 .lrc 放到歌曲目录"，曲库行/专辑弹窗没有"看歌词"。
- **实测证据**：《晴天》有 `.lrc` 时显示 4 行并随进度高亮；《你不是真正的快乐》显示"暂无歌词（可将同名 .lrc 放到歌曲目录）"，普通用户无从下手。
- **优化方案**：曲库行"更多"里加"看歌词"（只读弹窗，不改变播放）；无 `.lrc` 时按 `title+artist` 走一次在线歌词并缓存到 `/data/lyrics`（可开关，默认关）；全屏歌词仍不做。
- **用户收益**：不播放也能看歌词；无 `.lrc` 的常见歌不再空白。
- **涉及模块**：[app/static/js/app.js](file:///workspace/MusicNest-sdv6xix1/app/static/js/app.js#L1874-L1937)、[app/music/lyrics.py](file:///workspace/MusicNest-sdv6xix1/app/music/lyrics.py)、[app/routers/player.py](file:///workspace/MusicNest-sdv6xix1/app/routers/player.py#L558-L598)
- **验收要点**：任意歌曲可从行内查看歌词且不影响当前播放；无 lrc 的常见歌能在线显示并写入缓存；关闭开关后不再请求外部。

---

## 七、版本建议

| 版本 | 范围 | 理由 |
|---|---|---|
| 补丁版（立即） | R4-01、R4-02、R4-03 | 搜索主链路 20–28 秒、音质升级静默失效、健康度谎报，都是"用户会认为软件坏了"的点，改动集中在后端单文件 |
| 下一功能版 | R4-04、R4-05、R4-06、R4-13、R4-14 | 搜索结果/移动端曲库/本机播放都是高频界面，改动集中在前端 |
| 按需 | R4-07 ~ R4-12、R4-15 | 需要新接口或交互设计，收益偏增强 |

**明确不做（维持前三轮边界）**：账号鉴权与公网暴露、多用户隔离、新增音源、自动整理/重命名音乐文件、多房间同步、重复歌曲检测视图、全屏歌词、Service Worker 离线壳。

> ⚠️ 全站仍无鉴权，仅限内网单用户使用，请勿将 58092 端口映射到公网。

---

## 八、验证环境与证据索引

- 独立虚拟环境 Python 3.13 + FastAPI/uvicorn；临时目录 `/tmp/mn4`，监听 `127.0.0.1:18093`；`CONFIG_PATH/DB_PATH/SCANNER_CACHE_FILE/MUSIC_PATH` 全部指向临时目录，仓库配置零改动（`git status` 干净）。
- 测试曲库：8 首真实 mp3（含 1 个同名 `.lrc`、1 个无标签、1 组同名重复、2 组乱码标签）+ 1500 个批量文件，共 1510 首。
- 浏览器：`/opt/google/chrome/chrome` headless + CDP；桌面 1440×900，移动 390×844（DPR 2）；控制台全程 0 报错。
- 关键测量：
  - 在线搜索：酷我 0.5s / 30 条；网易云 20.1s（UI）/26.4s（API）/0 条；全部音源 28.4s；无缓存（重复搜索仍 20s+）。
  - 健康度：10 个网关 `fail_count=1, healthy=true`；仪表盘"网易云网关 10/10 可用"；酷我"未验证"。
  - 搜索合并：30 条 → 24 行；首行"7 源"、7 个酷我按钮，操作列裁切。
  - 移动端曲库：卡片 241px/条，一屏 3 条，每卡 3 张相同封面。
  - 本机播放：时间 `00:2.859492 / 00:07`，播放中图标 `bi-play-fill`；切歌后歌曲变化、时间继续递增。
  - 队列插队：10 → 11（出现两首《晴天》），再次调用 → 12。
  - 下载：320K 任务 `success`，文件仍 56,501 字节 / 7.03 秒；`min_size` 对 `320k` 退化为 10KB。
  - 试听：resolve 返回 FLAC，代理单次 55,397,039 字节；`quality` 参数被忽略。
  - 扫描 1510 首：约 51 秒、无取消、无 ETA。
  - 设置页：5 个折叠分组、页高 1461px、33 个控件、保存条 sticky `top=773/900`。
  - 首页空转：10 秒 23 个请求（仪表盘 5s 一轮、下载 3s、播放进度按需）。
- 限制：沙箱无小爱音箱与小米账号，设备侧播放/暂停/拦截/语音真机行为仍未实测；网易云网关不可达属环境事实，恰好用于验证"外部依赖失效"路径；酷我真实可用，搜索/试听/下载为真实请求。

### 附：截图索引（临时目录，未入库）

`01-dashboard`、`02-music`、`03-queue`、`05-mobile-player`、`06-mobile-more`、`08-mobile-music`、`09-mobile-empty`、`11-settings`、`15-search-results`、`17-local-next`、`19-devices-mobile`、`20-downloads`、`24-dashboard`、`27-mobile-cards2`、`30-settings-full`（`/tmp/mn4/shots/`）。
