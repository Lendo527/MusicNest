/**
 * MusicNest 前端脚本（P2-10：由 index.html 内联脚本抽取为原生 ESM 模块）
 *
 * - 模块作用域消除了原来"全局函数互相覆盖"的隐患
 * - 页面内联事件（onclick/onchange/...）通过文件末尾的 window.MN 桥接访问
 */
// H-5: 曲库列表一次拉取的条数上限（后端上限 20000，避免 1000 首截断）
const SONG_FETCH_LIMIT = 20000;

// ===== 页面导航 =====
document.querySelectorAll('.sidebar .nav-link').forEach(link => {
    link.addEventListener('click', e => {
        e.preventDefault();
        const page = link.dataset.page;
        // R3-09: 离开设置页时若有未保存修改给出确认
        const activeSection = document.querySelector('.page-section.active');
        if (activeSection && activeSection.id === 'page-settings' && page !== 'settings'
            && hasUnsaveConfigChanges() && !confirm('设置页有未保存的修改，确定离开吗？')) {
            return;
        }
        document.querySelectorAll('.sidebar .nav-link').forEach(l => l.classList.remove('active'));
        link.classList.add('active');
        document.querySelectorAll('.page-section').forEach(s => s.classList.remove('active'));
        document.getElementById('page-' + page).classList.add('active');
        // R6-02(优化): 设备启用横幅只在仪表盘提示，避免占用音乐库等页面首屏
        const deviceBanner = document.getElementById('deviceEnableBanner');
        if (deviceBanner) deviceBanner.classList.toggle('mn-banner-page-hidden', page !== 'dashboard');
        // 切页时收起窄屏"更多控制"面板，避免面板盖住新页面内容
        closeMobilePlayerMore();

        // 切换页面时刷新数据
        refreshVersion();
        if (page === 'dashboard') refreshDashboard();
        if (page === 'devices') { checkAuthStatus(); refreshDiagnostics(); }
        if (page === 'music') refreshMusicStats();
        if (page === 'playlist') { loadPlaylists(); loadSmartPlaylists(); }
        if (page === 'online-download') { /* on-demand */ }
        // R3-15 / R3-20: 在线下载与下载管理需要曲库索引（已在库标记、试听）
        if ((page === 'online-download' || page === 'download-manager') && !songsCache.length) {
            loadSongList();
        }
        // 下载管理页：启动轮询；其他页：停止轮询
        if (page === 'download-manager') { refreshDownloadTasks(); startDownloadPolling(); }
        else { stopDownloadPolling(); }
        if (page === 'playlist-sync') refreshPlaylistSync();
        if (page === 'voice') loadVoiceCommands();
        if (page === 'settings') { loadConfig(); loadAlarms(); }

        // Mobile: close sidebar after navigation
        closeMobileSidebar();
    });
});

// ===== Mobile Sidebar Toggle =====
function toggleMobileSidebar() {
    const sidebar = document.querySelector('.sidebar');
    const backdrop = document.querySelector('.sidebar-backdrop');
    if (sidebar.classList.contains('open')) {
        closeMobileSidebar();
    } else {
        sidebar.classList.add('open');
        backdrop.classList.add('show');
    }
}

function closeMobileSidebar() {
    document.querySelector('.sidebar').classList.remove('open');
    document.querySelector('.sidebar-backdrop').classList.remove('show');
}

// ===== R3-02: 移动端播放器「更多」面板（bottom sheet） =====
function toggleMobilePlayerMore(force) {
    const panel = document.getElementById('playerMorePanel');
    const btn = document.getElementById('mobilePlayerMoreBtn');
    if (!panel) return;
    const open = (typeof force === 'boolean') ? force : !panel.classList.contains('open');
    panel.classList.toggle('open', open);
    if (btn) btn.classList.toggle('active', open);
}

function closeMobilePlayerMore() {
    toggleMobilePlayerMore(false);
}

// ===== API 工具 =====
// R3-22: 失败统一 toast（同类消息 5s 内只提示一次，避免轮询刷屏）
let _lastApiToast = { msg: '', at: 0 };
function _apiFailToast(msg) {
    const now = Date.now();
    if (_lastApiToast.msg === msg && now - _lastApiToast.at < 5000) return;
    _lastApiToast = { msg: msg, at: now };
    showToast(msg, 'danger');
}

// R4-13: 请求失败统一分类为中文原因（离线/服务未启动/超时/服务器错误）

function _classifyApiError(e, resp) {
    if (resp && resp.status >= 500) return `服务器内部错误 (${resp.status})`;
    if (e && e.name === 'AbortError') return '请求超时（服务响应过慢），可点击重试';
    if (typeof navigator !== 'undefined' && navigator.onLine === false) {
        return '网络已断开，请检查网络连接后重试';
    }
    if (typeof e === 'object' && e && e.name === 'TypeError') {
        return '无法连接服务（服务可能正在重启），可点击重试';
    }
    return '请求失败：' + ((e && e.message) || '未知错误');
}

// R4-13: 失败重试条（连续失败合并计数；GET 与幂等的播放类请求可一键重试）
// R6-11: 用户操作失败条保留 30s/手动关闭；后台轮询首次抖动不弹条，且不被无关请求清除
const _API_BG_POLL_RE = /^\/api\/(player\/state|player\/progress|monitor\/status|download\/tasks|sources\/health|devices|events|music\/scan\/progress|status|config)/;

let _apiFailState = { msg: '', count: 0, at: 0, group: '', bg: false };
let _apiFailAutoHide = null;
let _apiBgFails = 0;

function _urlGroup(url) {
    return (url || '').split('?')[0].split('/').slice(0, 3).join('/');
}

function _clearApiFailState(reason) {
    if (_apiFailAutoHide) { clearTimeout(_apiFailAutoHide); _apiFailAutoHide = null; }
    _apiFailState = { msg: '', count: 0, at: 0, group: '', bg: false };
    const bar = document.getElementById('apiRetryBar');
    if (bar) bar.remove();
    if (reason) showToast(reason);
}

// 只有"同前缀请求成功"或后台恢复才清除，避免无关轮询把用户失败提示吞掉
function _maybeClearApiFailState(url) {
    if (!_apiFailState.msg) { _apiBgFails = 0; return; }
    if (_apiFailState.bg) {
        if (_API_BG_POLL_RE.test(url || '')) {
            _apiBgFails = 0;
            _clearApiFailState('服务已恢复');
        }
        return;
    }
    if (_urlGroup(url) === _apiFailState.group) _clearApiFailState();
}

function _showRetryBar(url, options, msg) {
    const now = Date.now();
    // 后台轮询 = GET + 已知轮询端点；POST /api/config、/api/devices 属用户操作
    const isBg = (!options.method || options.method.toUpperCase() === 'GET') &&
        _API_BG_POLL_RE.test(url || '');
    if (isBg) {
        _apiBgFails += 1;
        // R6-11: 后台轮询首次失败不弹条，连续 2 次才提示，避免瞬时抖动刷屏
        if (_apiBgFails < 2) return;
    } else {
        _apiBgFails = 0;
    }
    if (_apiFailState.msg === msg && now - _apiFailState.at < 8000) {
        if (!isBg) _apiFailState.count += 1;
        _apiFailState.at = now;
    } else {
        _apiFailState = { msg: msg, count: 1, at: now, group: _urlGroup(url), bg: isBg };
    }
    let el = document.getElementById('apiRetryBar');
    if (!el) {
        el = document.createElement('div');
        el.id = 'apiRetryBar';
        el.style.cssText = 'position:fixed;left:50%;transform:translateX(-50%);bottom:88px;z-index:2100;' +
            'max-width:92vw;display:flex;align-items:center;gap:10px;padding:10px 14px;border-radius:8px;' +
            'background:#2a1f22;border:1px solid #7a3b45;color:#ffd7dd;font-size:13px;box-shadow:0 6px 20px rgba(0,0,0,.4);';
        document.body.appendChild(el);
    }
    const countText = _apiFailState.count > 1 ? `（已连续失败 ${_apiFailState.count} 次）` : '';
    // 仅 GET 与播放器幂等 POST 提供"重试"，避免下载/删除类请求重复入队
    const canRetry = (!options.method || options.method.toUpperCase() === 'GET') ||
        /^\/api\/player\//.test(url);
    el.innerHTML = `<i class="bi bi-exclamation-triangle"></i><span>${escHtml(msg)}${countText}</span>` +
        (canRetry ? '<button type="button" class="btn btn-sm btn-accent" data-act="retry">重试</button>' : '') +
        '<button type="button" class="btn btn-sm btn-outline-secondary" data-act="close">关闭</button>';
    el.querySelector('[data-act="close"]').onclick = () => _clearApiFailState();
    const retryBtn = el.querySelector('[data-act="retry"]');
    if (retryBtn) {
        retryBtn.onclick = async () => {
            retryBtn.disabled = true;
            const r = await api(url, { ...options, _retry: true });
            if (r && r.code === 0) {
                _clearApiFailState();
                showToast('重试成功');
                _refreshAfterRetry(url);
            } else {
                retryBtn.disabled = false;
            }
        };
    }
    if (_apiFailAutoHide) { clearTimeout(_apiFailAutoHide); _apiFailAutoHide = null; }
    if (!isBg) {
        // R6-11: 用户操作失败提示保留 30s 或直到手动关闭/重试
        _apiFailAutoHide = setTimeout(() => {
            if (_apiFailState.msg === msg) _clearApiFailState();
        }, 30000);
    }
}

function _refreshAfterRetry(url) {
    try {
        if (url.startsWith('/api/player')) fetchPlayerState();
        else if (url.startsWith('/api/library') || url.startsWith('/api/music')) loadSongList();
        else if (url.startsWith('/api/download')) refreshDownloadTasks();
        else if (url.startsWith('/api/devices') || url.startsWith('/api/config')) refreshDevices();
    } catch (e) { /* 页面未加载对应模块时忽略 */ }
}

async function api(url, options = {}) {
    const { timeout: timeoutMs, _retry, ...fetchOptions } = options;
    const callerSignal = fetchOptions.signal;
    const controller = new AbortController();
    let timer = null;
    const isSearch = url.indexOf('/api/search/online') === 0;
    const timeout = timeoutMs || (isSearch ? 9000 : 8000);
    // 兼容调用方自带的 AbortSignal（搜索取消按钮）
    if (fetchOptions.signal) {
        if (fetchOptions.signal.aborted) controller.abort();
        else fetchOptions.signal.addEventListener('abort', () => controller.abort(), { once: true });
    }
    fetchOptions.signal = controller.signal;
    timer = setTimeout(() => controller.abort(), timeout);
    try {
        const resp = await fetch(url, fetchOptions);
        const text = await resp.text();
        try {
            const data = JSON.parse(text);
            // FastAPI HTTPException 返回 {detail}，统一映射成 msg，前端提示才有可读原因
            if (data && data.detail && !data.msg) {
                data.msg = typeof data.detail === 'string' ? data.detail : JSON.stringify(data.detail);
            }
            // R6-11: 只有同前缀成功/后台恢复才清除错误条，无关轮询不能吞掉用户失败提示
            if (resp.ok) _maybeClearApiFailState(url);
            // 业务错误（code!=0）也纳入错误条，但不影响调用方处理
            return data;
        } catch {
            // 非 JSON 响应（如后端 500 HTML 错误页）
            console.error('API non-JSON response:', url, resp.status, text.slice(0, 200));
            const msg = _classifyApiError(null, resp);
            _apiFailToast(msg);
            _showRetryBar(url, options, msg);
            return { code: 1, msg: msg };
        }
    } catch (e) {
        // R5-17: 调用方主动取消（搜索取消按钮）静默返回，不打印 console.error
        if (callerSignal && callerSignal.aborted) {
            return { code: 1, aborted: true };
        }
        console.error('API Error:', url, e);
        const msg = _classifyApiError(e, null);
        _apiFailToast(msg);
        if (!_retry) _showRetryBar(url, options, msg);
        return { code: 1, msg: msg, aborted: e && e.name === 'AbortError' };
    } finally {
        if (timer) clearTimeout(timer);
    }
}

// ===== 仪表盘 =====
/**
 * R3-11: 顶栏状态点聚合「对话监控 / 小米 token / 设备勾选」三项
 * 绿 = 全正常；黄 = 有可自愈的异常；红 = 服务未运行或 token 失效
 */
function updateStatusDot(status, monitorStatus, healthR, devR) {
    const dot = document.getElementById('statusDot');
    if (!dot) return;
    const svc = (status && status.status) || '';
    const ms = (monitorStatus && monitorStatus.data) || {};
    const miot = ((healthR && healthR.data) || {}).miot || {};
    const devices = (devR && devR.data) || [];
    const enabledCount = devices.filter(d => d.selected).length;
    const onlineEnabled = devices.filter(d => d.selected && d.presence === 'online').length;

    const problems = [];
    if (!ms.is_running) problems.push('对话监控未运行');
    if (miot.token_invalid) problems.push('小米 token 失效');
    if (!enabledCount) problems.push('无启用设备');
    else if (!onlineEnabled) problems.push('启用设备均离线');

    let level = 'online';
    if (svc !== 'running' || (monitorStatus && monitorStatus.code !== 0)) level = 'offline';
    else if (problems.length) level = 'warning';

    dot.className = 'status-dot ' + level;
    dot.title = problems.length ? problems.join('；') : '一切正常';
}

async function refreshDashboard() {
    const [status, stats, monitorStatus, healthR, devR] = await Promise.all([
        api('/api/status'),
        api('/api/music/stats'),
        api('/api/monitor/status'),
        api('/api/sources/health'),
        api('/api/devices')
    ]);

    // R3-11: 顶栏状态点聚合 monitor / token / 设备勾选三项
    updateStatusDot(status, monitorStatus, healthR, devR);

    const s = stats.data || {};
    document.getElementById('statSongs').textContent = s.total_songs || 0;
    document.getElementById('statArtists').textContent = s.total_artists || 0;

    const ms = monitorStatus.data || {};
    document.getElementById('statDevices').textContent = ms.device_count || 0;
    document.getElementById('statMessages').textContent = ms.message_count || 0;

    // 最近对话
    const msgs = await api('/api/monitor/messages?limit=10');
    const container = document.getElementById('recentConversations');
    if (msgs.data && msgs.data.length > 0) {
        container.innerHTML = msgs.data.slice(-10).reverse().map(m =>
            `<div class="mb-2 pb-2 border-bottom border-secondary">
                <small class="text-muted">${escHtml(m.time || formatTs(m.timestamp_ms))}</small>
                <strong class="text-info">${escHtml(m.device_name || m.device_id?.slice(0,8))}</strong>
                <div><span class="text-warning">Q:</span> ${escHtml(m.query || '?')}</div>
                <div><span class="text-success">A:</span> ${escHtml(m.answer || '?')}</div>
            </div>`
        ).join('');
    } else {
        container.innerHTML = '<p class="text-muted">暂无对话记录</p>';
    }

    // P1-3 / P2-6: 下载队列、音源健康、最近播放/添加
    await refreshDashboardExtra();
}

async function refreshDashboardExtra() {
    try {
        const [dlR, healthR, histR, recentR] = await Promise.all([
            api('/api/download/tasks?status=&limit=1'),
            api('/api/sources/health'),
            api('/api/music/history?limit=5'),
            api('/api/music/recent?limit=5'),
        ]);
        const stats = (dlR.data && dlR.data.stats) || {};
        const set = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = v ?? 0; };
        set('dashDlWaiting', stats.waiting);
        set('dashDlLoading', stats.loading);
        set('dashDlSuccess', stats.success);
        set('dashDlError', stats.error);
        // R6-15: 与下载管理页 7 项口径对齐——摘要行说明其余终态
        const extraEl = document.getElementById('dashDlExtra');
        if (extraEl) {
            extraEl.textContent = '另：已跳过 ' + (stats.skipped || 0) +
                ' · 已升级 ' + (stats.upgraded || 0) +
                ' · 已取消 ' + (stats.canceled || 0);
        }

        const h = healthR.data || {};
        const ne = h.netease || {};
        const gateways = ne.gateways || [];
        const healthyCount = (typeof ne.available === 'number') ? ne.available : gateways.filter(g => g.healthy).length;
        const totalGw = ne.total || gateways.length;
        // R5-03(优化): 三态——ok 计入可用，stale（超 10 分钟未探测）单独显示，不混进分母
        const staleCount = (typeof ne.stale === 'number') ? ne.stale : gateways.filter(g => g.state === 'stale').length;
        const failedCount = (typeof ne.failed === 'number') ? ne.failed : gateways.filter(g => g.state === 'failed').length;
        const coolingCount = gateways.filter(g => g.cooldown_until).length;
        const kuwo = h.kuwo || {};
        const miot = h.miot || {};
        const healthEl = document.getElementById('dashSourceHealth');
        const fmtProbe = (ts) => {
            if (!ts) return '';
            try { return new Date(ts * 1000).toLocaleTimeString('zh-CN', {hour: '2-digit', minute: '2-digit'}); }
            catch (e) { return ''; }
        };
        if (healthEl) {
            // R4-03/R6-03: 只认"最近 10 分钟实测成功"；全部 stale（从未探测）用灰色"未验证"，
            // 不能显示成红色"0/N 可用"；netease.enabled=false 直接显示"已停用"。
            const neDisabled = ne.enabled === false;
            const gwProbed = !!ne.last_probe_at || healthyCount > 0 || staleCount > 0 || failedCount > 0;
            const allFailed = totalGw > 0 && healthyCount === 0 && failedCount > 0;
            const allStale = totalGw > 0 && healthyCount === 0 && failedCount === 0;
            const probeAt = fmtProbe(ne.last_probe_at);
            let gwClass = 'text-muted';
            let gwText = '未验证';
            if (neDisabled) {
                gwText = '已停用';
            } else if (allStale) {
                gwText = '未验证 ' + totalGw + ' 个' + (probeAt ? ' · 最近探测 ' + probeAt : '');
            } else if (!gwProbed) {
                gwText = '未验证';
            } else if (healthyCount > 0) {
                gwClass = 'text-success';
                gwText = healthyCount + '/' + totalGw + ' 可用'
                    + (staleCount ? ' · ' + staleCount + ' 个未验证' : '')
                    + (probeAt ? ' · 最近探测 ' + probeAt : '');
            } else {
                gwClass = 'text-danger';
                gwText = (totalGw ? '0/' + totalGw + ' 不可用' : '未配置网关')
                    + (probeAt ? ' · 最近探测 ' + probeAt : '');
            }
            const failExtra = (!allStale && (failedCount > 0 || staleCount > 0))
                ? '<div class="small text-muted mt-1">' +
                  (failedCount > 0 ? '失败 ' + failedCount + ' 个' : '') +
                  (staleCount > 0 ? (failedCount ? '，' : '') + '未验证 ' + staleCount + ' 个' : '') +
                  (coolingCount ? '，冷却中 ' + coolingCount + ' 个' : '') + '</div>' : '';
            let actionTip = '';
            if (allFailed && !neDisabled) {
                actionTip = '<div class="small text-warning mt-1">' +
                    (ne.cookie_set ? '网易云网关不可用，可稍后重试或改用酷我' : '未配置网易云 Cookie：请粘贴 MUSIC_U 或只使用酷我') +
                    '</div>';
            }
            let kuwoText = '未验证';
            let kuwoClass = 'text-muted';
            if (kuwo.healthy) { kuwoText = '最近成功 ' + (fmtProbe(kuwo.last_ok_at) || '刚刚'); kuwoClass = 'text-success'; }
            else if (kuwo.last_fail_at) { kuwoText = '最近失败 ' + (fmtProbe(kuwo.last_fail_at) || ''); kuwoClass = 'text-danger'; }
            healthEl.innerHTML =
                '<div class="d-flex justify-content-between mb-1"><span>网易云网关</span><span class="' +
                    gwClass + '">' + gwText + '</span></div>' +
                '<div class="d-flex justify-content-between mb-1"><span>网易云 Cookie</span><span class="' +
                    (ne.cookie_set ? (ne.last_verify_ok_at ? 'text-success' : 'text-muted') : 'text-muted') + '">' +
                    (ne.cookie_set ? (ne.last_verify_ok_at ? '已配置 · 已验证' : '已配置 · 未验证') : '未配置') + '</span></div>' +
                '<div class="d-flex justify-content-between mb-1"><span>小米账号</span><span class="' +
                    (miot.configured ? (miot.token_invalid ? 'text-warning' : 'text-success') : 'text-muted') + '">' +
                    (miot.configured ? (miot.token_invalid ? 'Token 失效' : '正常') : '未登录') + '</span></div>' +
                '<div class="d-flex justify-content-between"><span>酷我音源</span><span class="' + kuwoClass + '">' + kuwoText + '</span></div>' +
                failExtra + actionTip;
        }

        const renderMini = (elId, songs, emptyText, showTime) => {
            const el = document.getElementById(elId);
            if (!el) return;
            if (!songs || !songs.length) {
                el.innerHTML = '<div class="text-muted small p-3">' + emptyText + '</div>';
                return;
            }
            el.innerHTML = songs.map(s => {
                // B2: 历史列表显示播放时间（设备维度可经 /api/music/history?device_id= 查询）
                let right = s.artist || '';
                if (showTime && s.played_at) {
                    try { right = (right ? right + ' · ' : '') + new Date(s.played_at * 1000).toLocaleTimeString('zh-CN', {hour: '2-digit', minute: '2-digit'}); } catch (e) {}
                }
                return '<div class="px-3 py-2 border-bottom border-secondary small d-flex justify-content-between">' +
                '<span class="text-truncate" style="max-width:70%;">' + escHtml(s.title || '') + '</span>' +
                '<span class="text-muted text-truncate" style="max-width:30%;">' + escHtml(right) + '</span></div>';
            }).join('');
        };
        renderMini('dashRecentPlayed', (histR.data && histR.data.songs) || [], '暂无播放记录', true);
        renderMini('dashRecentAdded', (recentR.data && recentR.data.songs) || [], '暂无数据');
    } catch (e) { /* 静默 */ }
}

function navTo(page) {
    const link = document.querySelector('.sidebar .nav-link[data-page="' + page + '"]');
    if (link) link.click();
}

function formatTs(ts) {
    const d = new Date(ts);
    return d.toLocaleTimeString('zh-CN');
}

function escHtml(s) {
    if (!s) return '';
    const div = document.createElement('div');
    div.textContent = s;
    return div.innerHTML;
}

// ===== 设备管理 =====
async function checkAuthStatus() {
    const r = await api('/api/devices/auth', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({action: 'check'})
    });
    const configured = r.data && r.data.configured;

    if (!configured) {
        // 未配置小米账号
        document.getElementById('authStatusText').textContent = '未配置';
        document.getElementById('authStatusText').className = 'text-muted small';
        document.getElementById('btnQrLogin').style.display = '';
        document.getElementById('btnPwdLogin').style.display = '';
        document.getElementById('btnLogout').style.display = 'none';
        document.getElementById('qrArea').style.display = 'none';
        document.getElementById('pwdLoginForm').style.display = 'none';
        if (qrPollTimer) { clearInterval(qrPollTimer); qrPollTimer = null; }
        qrPollData = null;
        // 清空设备列表
        document.getElementById('deviceTableBody').innerHTML = '<tr><td colspan="4" class="text-muted text-center">未配置小米账号</td></tr>';
        return;
    }

    // 已配置，验证 token 是否真的有效（尝试获取设备列表）
    const dr = await api('/api/devices');
    const hasDevices = dr.code === 0 && dr.data && dr.data.length > 0;

    if (hasDevices) {
        // token 有效
        document.getElementById('authStatusText').textContent = `已登录 · 用户ID: ${r.data.userId}`;
        document.getElementById('authStatusText').className = 'text-success small';
        document.getElementById('btnQrLogin').style.display = 'none';
        document.getElementById('btnPwdLogin').style.display = 'none';
        document.getElementById('btnLogout').style.display = '';
        refreshDevices();
    } else {
        // token 已过期，显示未登录样式
        document.getElementById('authStatusText').textContent = 'Token 已过期，请重新登录';
        document.getElementById('authStatusText').className = 'text-warning small';
        document.getElementById('btnQrLogin').style.display = '';
        document.getElementById('btnPwdLogin').style.display = '';
        document.getElementById('btnLogout').style.display = 'none';
        document.getElementById('qrArea').style.display = 'none';
        document.getElementById('pwdLoginForm').style.display = 'none';
        if (qrPollTimer) { clearInterval(qrPollTimer); qrPollTimer = null; }
        qrPollData = null;
        document.getElementById('deviceTableBody').innerHTML = '<tr><td colspan="4" class="text-warning text-center">Token 已过期，请重新登录</td></tr>';
    }
}

let qrPollTimer = null;
let qrPollData = null;  // { lp_url, device_id }

async function getQRCode() {
    // 隐藏密码登录表单（互斥）
    document.getElementById('pwdLoginForm').style.display = 'none';

    const r = await api('/api/devices/auth', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({action: 'get_qr'})
    });
    if (r.code !== 0 || !r.data) {
        showToast('获取二维码失败: ' + (r.msg || '未知错误'), 'danger');
        return;
    }

    // 保存轮询参数
    qrPollData = {
        lp_url: r.data.lp_url,
        device_id: r.data.device_id
    };

    // 显示二维码图片
    const qrArea = document.getElementById('qrArea');
    qrArea.style.display = '';
    const qrImg = document.getElementById('qrImage');
    const qrLoading = document.getElementById('qrLoading');

    if (r.data.qrcode_url) {
        qrImg.src = r.data.qrcode_url;
        qrImg.style.display = '';
        qrLoading.style.display = 'none';
        qrImg.onerror = function() {
            // 加载失败，隐藏图片，显示提示
            qrImg.style.display = 'none';
            qrLoading.textContent = '二维码图片加载失败，请重试';
            qrLoading.style.display = '';
        };
    } else {
        qrImg.style.display = 'none';
        qrLoading.textContent = '二维码未生成，请重试';
        qrLoading.style.display = '';
    }

    document.getElementById('qrStatus').textContent = '等待扫码...';

    // 开始轮询
    if (qrPollTimer) clearInterval(qrPollTimer);
    qrPollTimer = setInterval(pollQRStatus, 2000);
    // 立即执行一次
    pollQRStatus();
}

async function pollQRStatus() {
    if (!qrPollData) return;

    const pollR = await api('/api/devices/auth', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
            action: 'poll_qr',
            lp_url: qrPollData.lp_url,
            device_id: qrPollData.device_id
        })
    });

    if (pollR.code === 0 && pollR.data && pollR.data.expired) {
        document.getElementById('qrStatus').textContent = pollR.msg || '二维码已过期，请重新获取';
        clearInterval(qrPollTimer);
        qrPollTimer = null;
        qrPollData = null;
        return;
    }

    if (pollR.code === 0 && pollR.msg === '登录成功') {
        document.getElementById('qrStatus').textContent = '登录成功！';
        clearInterval(qrPollTimer);
        qrPollTimer = null;
        qrPollData = null;
        setTimeout(() => {
            document.getElementById('qrArea').style.display = 'none';
            document.getElementById('qrImage').src = '';
            checkAuthStatus();
        }, 1500);
    } else if (pollR.msg && pollR.msg !== '等待扫码...') {
        document.getElementById('qrStatus').textContent = pollR.msg;
    }
}

async function logoutMiot() {
    if (!confirm('确定要登出小米账号吗？')) return;
    await api('/api/devices/auth', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({action: 'logout'})
    });
    checkAuthStatus();
    document.getElementById('deviceTableBody').innerHTML =
        '<tr><td colspan="4" class="text-muted text-center">请先授权小米账号</td></tr>';
}

// R3-03: 0 台启用设备时展示顶部黄色横幅
function updateDeviceEnableBanner(devices) {
    const el = document.getElementById('deviceEnableBanner');
    if (!el) return;
    const list = devices || [];
    const enabled = list.filter(d => d.selected).length;
    el.classList.toggle('d-none', enabled > 0);
}

async function refreshDevices() {
    const r = await api('/api/devices');
    const tb = document.getElementById('deviceTableBody');
    if (r.code !== 0 || !r.data || r.data.length === 0) {
        // R3-03: 拉取失败/无设备时隐藏横幅
        updateDeviceEnableBanner([]);
        tb.innerHTML = '<tr><td colspan="6" class="text-center">' +
            '<div class="mn-empty"><i class="bi bi-speaker"></i>' +
            (r.code !== 0 ? escHtml(r.msg || '获取设备失败') : '未发现设备') +
            '<div class="mn-empty-actions">' +
            '<button class="btn btn-sm btn-outline-accent" onclick="MN.rescanDevices()"><i class="bi bi-arrow-clockwise"></i> 重新扫描设备</button>' +
            '<button class="btn btn-sm btn-accent" onclick="MN.getQRCode()"><i class="bi bi-qr-code"></i> 去登录</button>' +
            '</div></div></td></tr>';
        const allCb = document.getElementById('deviceSelectAll');
        if (allCb) allCb.checked = false;
        return;
    }
    window._devices = r.data;
    updateDeviceEnableBanner(r.data);
    tb.innerHTML = r.data.map(d => {
        const online = d.presence === 'online';
        const name = d.display_name || d.name || '-';
        const lastSeen = d.last_online_at ? _fmtClock(d.last_online_at) : '本次启动后未在线';
        return `
        <tr>
            <td class="text-center" style="width:60px;">
                <div class="form-check form-switch mb-0 d-inline-flex">
                    <input class="form-check-input" type="checkbox" role="switch"
                           id="deviceSelect_${escHtml(d.deviceID)}"
                           data-device-id="${escHtml(d.deviceID)}"
                           ${d.selected ? 'checked' : ''}
                           onchange="MN.toggleDeviceSelect(this)">
                </div>
            </td>
            <td><strong>${escHtml(name)}</strong>${d.alias ? ' <span class="badge bg-secondary" style="font-size:9px;">别名</span>' : ''}<br><small class="text-muted">${escHtml((d.deviceID || '').slice(0, 12))}...</small></td>
            <td><span class="badge bg-secondary">${escHtml(d.hardware || d.model || '-')}</span></td>
            <td><span class="badge ${online ? 'badge-online' : 'badge-offline'}">${escHtml(online ? '在线' : (d.presence || 'unknown'))}</span></td>
            <td><small class="text-muted">${escHtml(lastSeen)}</small></td>
            <td>
                <div class="d-flex flex-wrap gap-1">
                    <button class="btn btn-sm btn-outline-accent" onclick="MN.testPlayDevice('${escAttr(d.deviceID)}')"
                            ${online ? '' : 'disabled'} title="${online ? '播放曲库第一首 3 秒' : '设备离线，无法试播'}">
                        <i class="bi bi-play-fill"></i> 试播
                    </button>
                    <button class="btn btn-sm btn-outline-secondary" onclick="MN.stopTestPlay('${escAttr(d.deviceID)}')" ${online ? '' : 'disabled'}>
                        <i class="bi bi-stop-fill"></i> 停止
                    </button>
                    <button class="btn btn-sm btn-outline-secondary" onclick="MN.renameDevice('${escAttr(d.deviceID)}', '${escAttr(d.alias || '')}')">
                        <i class="bi bi-pencil"></i> 重命名
                    </button>
                </div>
            </td>
        </tr>`;
    }).join('');
    // 全选框状态：全选=checked，部分选=indeterminate
    const allCb = document.getElementById('deviceSelectAll');
    if (allCb) {
        const selected = r.data.filter(d => d.selected).length;
        allCb.checked = selected > 0 && selected === r.data.length;
        allCb.indeterminate = selected > 0 && selected < r.data.length;
    }
}

// R4-11: 设备试播 / 停止 / 重命名
async function testPlayDevice(deviceId) {
    const r = await api('/api/devices/test_play', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({device_id: deviceId})
    });
    if (r.code === 0) showToast('正在试播 3 秒...');
    else showToast('试播失败: ' + (r.msg || '未知错误'), 'danger');
}

async function stopTestPlay(deviceId) {
    const r = await api('/api/devices/test_play/stop', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({device_id: deviceId})
    });
    showToast(r.code === 0 ? '已停止' : ('停止失败: ' + (r.msg || '未知错误')), r.code === 0 ? 'success' : 'danger');
}

async function renameDevice(deviceId, currentAlias) {
    const alias = prompt('设备别名（留空恢复原名，最多 20 字）', currentAlias || '');
    if (alias === null) return;
    const r = await api('/api/devices/alias', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({device_id: deviceId, alias: alias})
    });
    if (r.code === 0) {
        showToast('别名已保存');
        await refreshDevices();
        await refreshPlayerDeviceSelect();
    } else {
        showToast('保存失败: ' + (r.msg || '未知错误'), 'danger');
    }
}

// R3-12: 批量启用/停用（逐个调用 /api/devices/select）
async function toggleAllDevices(checked) {
    const devices = window._devices || [];
    if (!devices.length) {
        showToast('没有可操作的设备', 'danger');
        return;
    }
    let ok = 0;
    for (const d of devices) {
        const r = await api('/api/devices/select', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({device_id: d.deviceID, selected: !!checked})
        });
        if (r.code === 0) ok++;
    }
    showToast((checked ? '已全部启用 ' : '已全部停用 ') + ok + ' 台设备');
    await refreshDevices();
}

async function toggleDeviceSelect(cb) {
    const deviceId = cb.dataset.deviceId;
    const selected = cb.checked;
    const r = await api('/api/devices/select', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({device_id: deviceId, selected: selected})
    });
    if (r.code !== 0) {
        showToast('保存失败: ' + (r.msg || '未知错误'), 'danger');
        cb.checked = !selected; // 回滚
        return;
    }
    // 本地同步勾选状态 → 横幅与状态点
    if (window._devices) {
        const d = window._devices.find(x => x.deviceID === deviceId);
        if (d) d.selected = selected;
        updateDeviceEnableBanner(window._devices);
    }
}

// A9: 最近事件时间线（拦截/下载/异常）
async function refreshEvents() {
    const el = document.getElementById('eventsList');
    if (!el) return;
    const r = await api('/api/events?limit=50');
    const list = (r.data || []).slice().reverse();
    if (!list.length) {
        el.innerHTML = '<span class="text-muted">暂无事件</span>';
        return;
    }
    const labelMap = { intercept: '拦截', download: '下载', play: '播放', error: '异常' };
    el.innerHTML = list.map(e => {
        const t = new Date((e.ts || 0) * 1000).toLocaleTimeString('zh-CN');
        let detail = '';
        if (e.event === 'intercept') detail = (e.query || '') + (e.device_id ? ' @' + String(e.device_id).slice(0, 8) : '');
        else if (e.event === 'download') detail = (e.status || '') + (e.file_path ? ' ' + String(e.file_path).split('/').pop() : '');
        else detail = e.error || e.path || '';
        return '<div class="d-flex justify-content-between gap-2 py-1" style="border-bottom:1px solid var(--border-color);">' +
            '<span class="text-truncate"><span class="badge bg-secondary me-1">' + escHtml(labelMap[e.event] || e.event) + '</span>' + escHtml(detail) + '</span>' +
            '<span class="text-muted flex-shrink-0">' + t + '</span></div>';
    }).join('');
}

// ===== R3-10: 拦截诊断 =====
async function rescanDevices() {
    showToast('正在重新扫描设备...');
    await checkAuthStatus();
    await refreshDevices();
}

function _fmtClock(ts) {
    if (!ts) return '-';
    try {
        return new Date(ts * 1000).toLocaleTimeString('zh-CN');
    } catch (e) { return '-'; }
}

async function refreshDiagnostics() {
    const el = document.getElementById('interceptDiagnostics');
    if (!el) return;
    const r = await api('/api/monitor/status');
    if (r.code !== 0 || !r.data) {
        el.innerHTML = '<div class="text-danger small">获取诊断信息失败：' + escHtml(r.msg || '未知错误') + '</div>';
        return;
    }
    window._diagData = r.data;
    renderDiagnostics(r.data);
}

function renderDiagnostics(data) {
    const el = document.getElementById('interceptDiagnostics');
    if (!el) return;
    const track1 = data || {};
    const mw = track1.media_watcher || {};
    const devices = mw.devices || [];
    const events = mw.recent_events || [];

    const statusBadge = (ok, onText, offText) => ok
        ? '<span class="badge bg-success">' + onText + '</span>'
        : '<span class="badge bg-secondary">' + offText + '</span>';

    let html = '<div class="row g-2 mb-2">';
    html += '<div class="col-md-6"><div class="diag-kv"><span>轨道1 对话监控</span>' +
        statusBadge(!!track1.is_running, '运行中', '未运行') + '</div>' +
        '<div class="diag-kv"><span>轨道2 媒体拦截</span>' + statusBadge(!!mw.is_running, '运行中', '未运行') + '</div>' +
        '<div class="diag-kv"><span>native_guard_mode</span><span>' + escHtml(mw.native_guard_mode || '-') + '</span></div>' +
        '<div class="diag-kv"><span>pending_intercepts</span><span>' + (mw.pending_intercepts ?? 0) + '</span></div></div>';
    html += '<div class="col-md-6"><div class="diag-kv"><span>监控设备数</span><span>' + (track1.device_count ?? 0) + '</span></div>' +
        '<div class="diag-kv"><span>对话消息数</span><span>' + (track1.message_count ?? 0) + '</span></div>' +
        '<div class="diag-kv"><span>轮询间隔</span><span>' + escHtml(String(mw.poll_interval ?? '-')) + 's</span></div>' +
        '<div class="diag-kv"><span>last_error</span><span class="' +
            ((track1.last_error || mw.last_error) ? 'text-danger' : 'text-muted') + '">' +
            escHtml(track1.last_error || mw.last_error || '无') + '</span></div></div>';
    html += '</div>';

    html += '<div class="small text-muted mb-1">设备状态</div>';
    if (!devices.length) {
        html += '<div class="text-muted small mb-2">暂无受监控设备（请先在设备页启用设备）</div>';
    } else {
        html += '<div class="table-responsive"><table class="table table-dark table-sm mb-2"><thead><tr>' +
            '<th>设备</th><th>state</th><th>failures</th><th>last_error</th></tr></thead><tbody>';
        html += devices.map(d => '<tr>' +
            '<td class="small"><code>' + escHtml((d.device_id || '').slice(0, 12)) + '</code></td>' +
            '<td class="small">' + escHtml(d.state || '-') + '</td>' +
            '<td class="small">' + (d.failures ?? 0) + '</td>' +
            '<td class="small ' + (d.last_error ? 'text-danger' : 'text-muted') + '">' +
            escHtml(d.last_error || '-') + '</td></tr>').join('');
        html += '</tbody></table></div>';
    }

    html += '<div class="small text-muted mb-1">最近拦截事件（最多 20 条）</div>';
    if (!events.length) {
        html += '<div class="text-muted small">暂无事件</div>';
    } else {
        html += '<div class="diag-events">' + events.slice().reverse().map(ev => {
            const when = ev.at ? new Date(ev.at * 1000).toLocaleString('zh-CN') : '-';
            return '<div class="diag-ev"><span class="text-muted">' + escHtml(when) + '</span> ' +
                '<span class="text-info">' + escHtml(ev.device || (ev.device_id || '').slice(0, 12)) + '</span> ' +
                '<span class="text-warning">' + escHtml(ev.action || '-') + '</span> ' +
                '<span>' + escHtml(ev.query || '') + '</span>' +
                (ev.reason ? ' <span class="text-muted">(' + escHtml(ev.reason) + ')</span>' : '') +
                '</div>';
        }).join('') + '</div>';
    }
    el.innerHTML = html;
}

function _diagnosticsText() {
    const data = window._diagData || {};
    const mw = data.media_watcher || {};
    const lines = [];
    lines.push('MusicNest 诊断信息 ' + new Date().toLocaleString('zh-CN'));
    lines.push('轨道1 对话监控: ' + (data.is_running ? '运行中' : '未运行'));
    lines.push('轨道2 媒体拦截: ' + (mw.is_running ? '运行中' : '未运行'));
    lines.push('native_guard_mode: ' + (mw.native_guard_mode || '-'));
    lines.push('pending_intercepts: ' + (mw.pending_intercepts ?? 0));
    lines.push('last_error: ' + (data.last_error || mw.last_error || '无'));
    (mw.devices || []).forEach(d => {
        lines.push('设备 ' + (d.device_id || '').slice(0, 12) + ' state=' + d.state +
            ' failures=' + d.failures + ' last_error=' + (d.last_error || '-'));
    });
    (mw.recent_events || []).slice(-20).forEach(ev => {
        lines.push('事件 ' + (ev.at ? new Date(ev.at * 1000).toLocaleString('zh-CN') : '-') +
            ' ' + (ev.device || '') + ' ' + (ev.action || '') + ' ' + (ev.query || ''));
    });
    return lines.join('\n');
}

async function copyDiagnostics() {
    const text = _diagnosticsText();
    try {
        if (navigator.clipboard && navigator.clipboard.writeText) {
            await navigator.clipboard.writeText(text);
            showToast('诊断信息已复制');
            return;
        }
        throw new Error('clipboard unavailable');
    } catch (e) {
        try {
            const ta = document.createElement('textarea');
            ta.value = text;
            ta.style.cssText = 'position:fixed;left:-9999px;top:0;';
            document.body.appendChild(ta);
            ta.select();
            document.execCommand('copy');
            document.body.removeChild(ta);
            showToast('诊断信息已复制');
        } catch (e2) {
            showToast('复制失败，请手动选择文本', 'danger');
        }
    }
}

// ===== 音乐库 =====
async function refreshMusicStats() {
    const r = await api('/api/music/stats');
    if (r.data && r.data.total_songs > 0) {
        document.getElementById('scanStatus').innerHTML = `
            <div class="d-flex gap-4 align-items-center">
                <span><strong style="font-size:1.1rem;color:var(--accent);">${r.data.total_songs}</strong> 首歌曲</span>
                <span><strong style="font-size:1.1rem;color:var(--accent);">${r.data.total_artists}</strong> 位艺术家</span>
                <span><strong style="font-size:1.1rem;color:var(--accent);">${r.data.total_albums}</strong> 张专辑</span>
                ${r.data.last_scan ? `<span class="text-muted small">上次扫描: ${new Date(r.data.last_scan*1000).toLocaleString('zh-CN')}</span>` : ''}
            </div>
        `;
    }
    // 无论是否有歌曲，都尝试加载列表（兼容后台扫描未完成的情况）
    loadSongList();
    // P1-10: 页面加载时若后台正在扫描，继续显示进度
    try {
        const p = await api('/api/music/scan/progress');
        if (p.data && p.data.running) {
            renderScanProgress(p.data);
            _setScanButtons(true);
            startScanPolling();
        }
    } catch (e) { /* 静默 */ }
}

let scanPollTimer = null;
let scanSeenRunning = false;

// 扫描按钮状态（桌面 + 窄屏两个按钮共用）
function _setScanButtons(running) {
    document.querySelectorAll('#btnScan, .js-scan-btn').forEach(b => {
        b.disabled = running;
        b.innerHTML = running
            ? '<i class="bi bi-hourglass-split"></i> 扫描中...'
            : '<i class="bi bi-arrow-repeat"></i> 开始扫描';
    });
}

async function scanMusic() {
    // R4-09: 扫描改为 POST（GET 只读，避免预取/爬虫误触发）
    const r = await api('/api/music/scan', { method: 'POST' });
    if (r.code !== 0) {
        showToast('扫描失败: ' + (r.msg || '未知错误'), 'danger');
        return;
    }
    _setScanButtons(true);
    if (r.data && r.data.started === false) {
        showToast(r.data.msg || '已有扫描在进行中');
    }
    if (r.data && r.data.progress) renderScanProgress(r.data.progress);
    startScanPolling();
}

async function cancelScan() {
    const r = await api('/api/music/scan/cancel', { method: 'POST' });
    if (r.code === 0 && r.data && r.data.cancelled) {
        showToast('已请求取消扫描（将保留原索引）');
    } else {
        showToast(r.msg || '当前没有正在进行的扫描', 'warning');
    }
}

function _fmtScanEta(seconds) {
    const s = Math.max(0, Math.round(seconds || 0));
    if (s < 60) return s + ' 秒';
    return Math.floor(s / 60) + ' 分 ' + (s % 60) + ' 秒';
}

function renderScanProgress(p) {
    const el = document.getElementById('scanStatus');
    if (!el) return;
    const total = p.total || 0;
    const done = p.processed || 0;
    const pct = total > 0 ? Math.min(100, Math.round(done * 100 / total)) : 0;
    const name = (p.current || '').split('/').pop();
    const speed = Number(p.files_per_sec || 0);
    const eta = Number(p.eta || 0);
    // R4-09: 显示扫描速度与预计剩余时间，并提供取消入口
    const extra = [
        speed > 0 ? speed.toFixed(1) + ' 首/秒' : '',
        eta > 0 ? '预计剩余 ' + _fmtScanEta(eta) : ''
    ].filter(Boolean).join(' · ');
    el.innerHTML = `
        <div class="progress mb-2" style="height:6px;background:#181a1f">
            <div class="progress-bar" style="width:${pct}%;background:var(--accent);transition:width .3s"></div>
        </div>
        <div class="small d-flex align-items-center flex-wrap gap-2" style="color:#c8ccd4;">
            <span>扫描中 ${done}/${total}（${pct}%）${name ? '：' + escHtml(name) : ''}${extra ? ' · ' + extra : ''}</span>
            <button class="btn btn-sm btn-outline-secondary py-0" onclick="MN.cancelScan()">
                <i class="bi bi-x-circle"></i> 取消扫描
            </button>
        </div>`;
}

function startScanPolling() {
    stopScanPolling();
    // N-2: 必须“确实看到过 running=true”或“本轮拿到 finished_at”才判定扫描完成，
    // 否则扫描刚启动时首个 800ms 窗口 running 仍为 false 会被误判为已完成并停止轮询。
    scanSeenRunning = false;
    scanPollTimer = setInterval(async () => {
        const r = await api('/api/music/scan/progress');
        const p = (r.data || {});
        if (p.running) {
            scanSeenRunning = true;
            renderScanProgress(p);
            return;
        }
        const finishedAt = Number(p.finished_at || 0);
        if (!scanSeenRunning && finishedAt <= 0) {
            // 首个轮询窗口还没有结果：继续等待，不结束轮询
            return;
        }
        stopScanPolling();
        _setScanButtons(false);
        const el = document.getElementById('scanStatus');
        const secs = (p.finished_at && p.started_at) ? Math.max(0, Math.round(p.finished_at - p.started_at)) : 0;
        if (el) {
            el.innerHTML = `<div class="small" style="color:#c8ccd4;">
                ${p.cancelled ? '扫描已取消（索引保持不变）' :
                  '扫描完成：新增 <span class="text-success">' + (p.added || 0) + '</span>，' +
                  '移除 <span class="text-warning">' + (p.removed || 0) + '</span>，' +
                  '解析失败 <span class="text-danger">' + (p.failed || 0) + '</span>'}
                ${secs ? '，耗时 ' + secs + ' 秒' : ''}
            </div>`;
        }
        await refreshMusicStats();
    }, 800);
}

function stopScanPolling() {
    if (scanPollTimer) { clearInterval(scanPollTimer); scanPollTimer = null; }
}

async function loadSongList() {
    const r = await api('/api/music/songs?limit=' + SONG_FETCH_LIMIT);
    songsCache = (r.data?.songs || []).map((s, i) => ({...s, _idx: i}));
    _localSongKeys = null;  // R3-15: 曲库变化后重建「已在库」索引
    // P1-7: 收藏状态；R3-08 后端已在 /favorites 等接口返回 favorite，这里只作兜底
    try {
        const fr = await api('/api/music/favorites/ids');
        favoritePaths = new Set((fr.data && fr.data.paths) || []);
    } catch (e) { /* 静默 */ }
    // R6-B5: 专辑/歌手收藏（专辑卡片/歌手卡片的爱心状态）
    loadFavoriteEntities();
    songsCache.forEach(s => {
        if (typeof s.favorite !== 'boolean') s.favorite = favoritePaths.has(s.filepath);
    });
    updatePlayerFavorite(currentSongObj);
    document.getElementById('songCount').textContent = r.data?.truncated
        ? `共 ${r.data?.total || 0} 首（列表仅加载前 ${SONG_FETCH_LIMIT} 首，可用搜索定位）`
        : `共 ${r.data?.total || 0} 首`;
    document.getElementById('viewToggleGroup').style.display = songsCache.length > 0 ? '' : 'none';
    if (songsCache.length === 0) {
        document.getElementById('songTableBody').innerHTML = '<tr><td colspan="7" class="text-muted text-center">暂无歌曲</td></tr>';
        document.getElementById('songPagination').innerHTML = '';
        return;
    }
    // 恢复排序
    const savedSortOrder = localStorage.getItem('musicnest_songSortOrder') || 'asc';
    sortOrder = savedSortOrder;
    document.getElementById('sortTitleBtn').innerHTML = `<i class="bi bi-arrow-${sortOrder === 'asc' ? 'down' : 'up'}"></i>`;
    allArtistsCache = []; // 歌曲库变更，清空歌手缓存
    filterSongs(document.getElementById('searchKeyword').value);
}

let sortOrder = 'asc';
let songsCache = [];
let filteredCache = [];
let currentMusicView = 'all';  // all / favorites / history / recent

// P1-7: 音乐库快捷视图（收藏 / 最近播放 / 最近添加）
async function setMusicView(view) {
    currentMusicView = view;
    document.querySelectorAll('#quickViewGroup button').forEach(b => {
        b.classList.toggle('active', b.dataset.view === view);
    });
    // R3-14: 窄屏 pill 同步高亮
    document.querySelectorAll('#musicFilterPills [data-musicview]').forEach(b => {
        b.classList.toggle('active', b.dataset.musicview === view);
    });
    if (view === 'all') {
        await loadSongList();
        return;
    }
    if (view === 'duplicates') {
        // R6-B4: 重复歌曲单独渲染分组视图（只建议不删除）
        setSongView('list');
        document.getElementById('songTableContainer').classList.add('d-none');
        document.getElementById('duplicatesContainer').classList.remove('d-none');
        await loadDuplicates();
        return;
    }
    setSongView('list');
    const urls = {
        favorites: '/api/music/favorites',
        history: '/api/music/history?limit=200',
        recent: '/api/music/recent?limit=200',
        suspects: '/api/music/suspects?limit=200',
    };
    const r = await api(urls[view]);
    const songs = (r.data && r.data.songs) || [];
    songsCache = songs.map((s, i) => ({...s, _idx: (s._idx !== undefined && s._idx !== null) ? s._idx : i}));
    // R3-08: 后端已返回 favorite，缺失时用本地收藏集合兜底
    songsCache.forEach(s => {
        if (typeof s.favorite !== 'boolean') s.favorite = favoritePaths.has(s.filepath);
    });
    _localSongKeys = null;
    document.getElementById('songCount').textContent = `共 ${songs.length} 首`;
    if (!songs.length) {
        const tips = {
            favorites: '还没有收藏歌曲，点击播放器或歌曲行的爱心即可收藏',
            history: '还没有播放记录',
            recent: '还没有扫描到歌曲',
            suspects: '没有发现缺歌手/缺专辑/乱码的歌曲',
        };
        document.getElementById('songTableBody').innerHTML =
            '<tr><td colspan="7" class="text-muted text-center">' + (tips[view] || '暂无数据') + '</td></tr>';
        document.getElementById('songPagination').innerHTML = '';
        return;
    }
    sortOrder = 'asc';
    filterSongs(document.getElementById('searchKeyword').value);
}

// ===== R6-B4: 重复歌曲检测（按 歌名+歌手+时长 分组，只建议保留项） =====
function _fmtSize(bytes) {
    const n = Number(bytes) || 0;
    if (n >= 1024 * 1024 * 1024) return (n / 1024 / 1024 / 1024).toFixed(2) + ' GB';
    if (n >= 1024 * 1024) return (n / 1024 / 1024).toFixed(1) + ' MB';
    if (n >= 1024) return (n / 1024).toFixed(0) + ' KB';
    return n + ' B';
}

async function loadDuplicates() {
    const body = document.getElementById('duplicatesBody');
    if (body) body.innerHTML = '<div class="text-muted small">加载中...</div>';
    const r = await api('/api/music/duplicates?limit=200');
    if (r.code !== 0) {
        if (body) body.innerHTML = '<div class="text-danger small">' + escHtml(r.msg || '加载失败') + '</div>';
        return;
    }
    renderDuplicates(r.data || {});
}

function renderDuplicates(data) {
    const body = document.getElementById('duplicatesBody');
    const countEl = document.getElementById('dupCount');
    if (!body) return;
    const groups = data.groups || [];
    if (countEl) {
        countEl.textContent = groups.length
            ? `共 ${data.group_count || groups.length} 组，可清理 ${data.duplicate_songs || 0} 首`
            : '';
    }
    if (!groups.length) {
        body.innerHTML = '<div class="text-muted text-center py-4">没有发现重复歌曲（按歌名+歌手+时长±2秒分组）</div>';
        return;
    }
    body.innerHTML = '<div class="small text-warning mb-2"><i class="bi bi-info-circle"></i> 仅给出保留建议，不会自动删除；删除按钮只删单个文件，请确认后再操作。</div>' +
        groups.map((g, gi) => `
        <div class="card-dark mb-2" style="border:1px solid var(--border-color);">
            <div class="px-3 py-2 d-flex justify-content-between align-items-center flex-wrap gap-2" style="background:var(--bg-tertiary);border-radius:6px 6px 0 0;">
                <span style="font-size:14px;color:#fff;">${escHtml(g.title || '未知标题')} <span class="text-muted">· ${escHtml(g.artist || '未知歌手')} · ${formatDuration(g.duration)}</span></span>
                <span class="badge bg-warning text-dark">${g.count} 个版本</span>
            </div>
            <div class="px-3 py-2">
                ${(g.items || []).map(it => `
                <div class="d-flex align-items-center gap-2 py-1 flex-wrap" style="border-bottom:1px dashed var(--border-color);">
                    <span class="badge ${it.suggest_keep ? 'bg-success' : 'bg-secondary'}">${it.suggest_keep ? '建议保留' : '建议删除'}</span>
                    <span class="badge bg-secondary">${escHtml(it.format || '?')}</span>
                    <span class="small">${_fmtSize(it.size)}</span>
                    <span class="small text-muted text-truncate" style="max-width:420px;" title="${escAttr(it.filepath || '')}">${escHtml(it.filepath || '')}</span>
                    <span class="ms-auto d-flex gap-1">
                        <button class="btn btn-sm btn-outline-accent" onclick="MN.playSong(${Number(it._idx) || 0})" title="播放"><i class="bi bi-play-fill"></i></button>
                        <button class="btn btn-sm btn-outline-danger" data-filepath="${escAttr(it.filepath || '')}" onclick="MN.deleteSong(this.dataset.filepath)" title="删除该文件"><i class="bi bi-trash"></i></button>
                    </span>
                </div>`).join('')}
            </div>
        </div>`).join('');
}

// ===== R6-B5: 专辑/歌手收藏 =====
let favoriteEntities = {album: new Set(), artist: new Set()};

async function loadFavoriteEntities() {
    try {
        const r = await api('/api/music/favorites/entities');
        const items = (r.data && r.data.items) || [];
        favoriteEntities = {album: new Set(), artist: new Set()};
        items.forEach(it => {
            if (it.kind === 'album' || it.kind === 'artist') favoriteEntities[it.kind].add(it.name);
        });
    } catch (e) { /* 忽略 */ }
}

function _isFavoriteEntity(kind, name) {
    const set = favoriteEntities[kind];
    return !!(set && set.has(name));
}

async function toggleFavoriteEntity(kind, name) {
    const r = await api('/api/music/favorite/entity', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({kind: kind, name: name})
    });
    if (r.code !== 0) { showToast(r.msg || '操作失败', 'danger'); return; }
    const set = favoriteEntities[kind];
    if (r.data.favorite) set.add(name); else set.delete(name);
    showToast(r.data.favorite ? (kind === 'album' ? '已收藏专辑' : '已收藏歌手') : '已取消收藏');
    if (kind === 'album') renderAlbumGrid(); else renderArtistList(document.getElementById('searchKeyword').value);
}

let allArtistsCache = []; // 全量歌手缓存（用于前端搜索过滤，避免每次按键都请求 API）
let _localSongKeys = null;  // R3-15: title+artist 归一化索引，用于在线搜索「已在库」判断
let currentPage = 1;
let songPageSize = parseInt(localStorage.getItem('songPageSize')) || 300;
const SONG_PAGE_SIZES = [100, 200, 300, 400, 500];
let albumPageSize = parseInt(localStorage.getItem('albumPageSize')) || 300;
const ALBUM_PAGE_SIZES = [100, 200, 300, 400, 500];

function formatDuration(seconds) {
    // R4-06: 秒数必须取整（本机播放 currentTime 是浮点，曾显示 "00:2.109664"）
    if (seconds === null || seconds === undefined || isNaN(Number(seconds))) return '--:--';
    const total = Math.floor(Math.max(0, Number(seconds)));
    const m = Math.floor(total / 60);
    const s = total % 60;
    return `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
}

function renderSongs(songs) {
    const tb = document.getElementById('songTableBody');
    if (!songs || !songs.length) {
        tb.innerHTML = _musicEmptyStateRow(7);
        return;
    }
    tb.innerHTML = songs.map((s, i) => `
        <tr id="songRow_${s._idx}">
            <td style="width:40px;vertical-align:middle;color:var(--text-primary);">${i+1}</td>
            <td style="vertical-align:middle;">
                <div class="d-flex align-items-center gap-2">
                    <img src="/api/music/cover/${s._idx}" style="width:28px;height:28px;object-fit:cover;border-radius:4px;flex-shrink:0;" onerror="this.src='/static/vinyl.svg'" loading="lazy">
                    <span style="font-size:14px">${escHtml(s.title)}</span>
                    ${s.suspect_reason ? '<span class="badge bg-warning text-dark ms-1" style="font-size:10px;">' + escHtml(s.suspect_reason) + '</span>' : ''}
                </div>
            </td>
            <td style="vertical-align:middle;">
                <div class="d-flex align-items-center gap-2">
                    <img src="${s.artist ? '/api/music/artist_cover?artist=' + encodeURIComponent(s.artist) : '/static/vinyl.svg'}" style="width:28px;height:28px;object-fit:cover;border-radius:50%;flex-shrink:0;" onerror="this.src='/static/vinyl.svg'" loading="lazy">
                    <span style="font-size:14px">${escHtml(s.artist || '-')}</span>
                </div>
            </td>
            <td style="vertical-align:middle;">
                <div class="d-flex align-items-center gap-2">
                    <img src="${s.artist && s.album ? '/api/music/album_cover?artist=' + encodeURIComponent(s.artist) + '&album=' + encodeURIComponent(s.album) : '/static/vinyl.svg'}" style="width:28px;height:28px;object-fit:cover;border-radius:4px;flex-shrink:0;" onerror="this.src='/static/vinyl.svg'" loading="lazy">
                    <span style="font-size:14px">${escHtml(s.album || '-')}</span>
                </div>
            </td>
            <td style="width:90px;vertical-align:middle;font-size:14px">${formatDuration(s.duration)}</td>
            <td style="width:80px;vertical-align:middle"><span class="badge bg-secondary">${escHtml(s.format || '?')}</span></td>
            <td style="vertical-align:middle;">
                <div class="d-flex gap-1">
                <button class="btn btn-sm btn-outline-accent play-btn" onclick="MN.playSong(${s._idx})" title="通过小爱音箱播放">
                    <i class="bi bi-play-fill"></i>
                </button>
                <button class="btn btn-sm btn-outline-accent add-to-pl-btn" data-filepath="${escAttr(s.filepath)}" onclick="MN.showAddToPlaylist(this.dataset.filepath, event)" title="加入歌单">
                    <i class="bi bi-plus-circle"></i>
                </button>
                <button class="btn btn-sm btn-outline-accent fav-btn" data-filepath="${escAttr(s.filepath)}" onclick="MN.toggleFavoriteRow(this)" title="收藏">
                    <i class="bi ${s.favorite ? 'bi-heart-fill' : 'bi-heart'}" style="${s.favorite ? 'color:#ef4444;' : ''}"></i>
                </button>
                <button class="btn btn-sm btn-outline-accent" data-filepath="${escAttr(s.filepath)}" data-title="${escAttr(s.title || '')}" data-artist="${escAttr(s.artist || '')}" onclick="MN.showSongLyrics(this.dataset.filepath,this.dataset.title,this.dataset.artist)" title="查看歌词">
                    <i class="bi bi-music-note-list"></i>
                </button>
                <button class="btn btn-sm btn-outline-accent" data-filepath="${escAttr(s.filepath)}" onclick="MN.showMetadataEditor(this.dataset.filepath)" title="编辑元数据">
                    <i class="bi bi-pencil"></i>
                </button>
                <button class="btn btn-sm btn-outline-danger del-song-btn" data-filepath="${escAttr(s.filepath)}" onclick="MN.deleteSong(this.dataset.filepath)" title="删除">
                    <i class="bi bi-trash"></i>
                </button>
                </div>
            </td>
        </tr>
    `).join('');
    highlightCurrentSong();
}

function renderCurrentSongPage() {
    const tb = document.getElementById('songTableBody');
    if (!filteredCache.length) {
        // R3-07: 搜索无结果统一空态
        tb.innerHTML = _musicEmptyStateRow(7);
        renderSongPagination();
        return;
    }
    const totalPages = Math.ceil(filteredCache.length / songPageSize) || 1;
    if (currentPage > totalPages) currentPage = totalPages;
    const start = (currentPage - 1) * songPageSize;
    const pageSongs = filteredCache.slice(start, start + songPageSize);
    // Renumber for display (1-based within page, but we need global offset for display)
    // Actually, for display numbering we use the global position
    const offsetDisplay = start;
    tb.innerHTML = pageSongs.map((s, i) => `
        <tr id="songRow_${s._idx}">
            <td style="width:40px;vertical-align:middle;color:var(--text-primary);">${offsetDisplay + i + 1}</td>
            <td style="vertical-align:middle;">
                <div class="d-flex align-items-center gap-2">
                    <img src="/api/music/cover/${s._idx}" style="width:28px;height:28px;object-fit:cover;border-radius:4px;flex-shrink:0;" onerror="this.src='/static/vinyl.svg'" loading="lazy">
                    <span style="font-size:14px">${escHtml(s.title)}</span>
                    ${s.suspect_reason ? '<span class="badge bg-warning text-dark ms-1" style="font-size:10px;">' + escHtml(s.suspect_reason) + '</span>' : ''}
                </div>
            </td>
            <td style="vertical-align:middle;">
                <div class="d-flex align-items-center gap-2">
                    <img src="${s.artist ? '/api/music/artist_cover?artist=' + encodeURIComponent(s.artist) : '/static/vinyl.svg'}" style="width:28px;height:28px;object-fit:cover;border-radius:50%;flex-shrink:0;" onerror="this.src='/static/vinyl.svg'" loading="lazy">
                    <span style="font-size:14px">${escHtml(s.artist || '-')}</span>
                </div>
            </td>
            <td style="vertical-align:middle;">
                <div class="d-flex align-items-center gap-2">
                    <img src="${s.artist && s.album ? '/api/music/album_cover?artist=' + encodeURIComponent(s.artist) + '&album=' + encodeURIComponent(s.album) : '/static/vinyl.svg'}" style="width:28px;height:28px;object-fit:cover;border-radius:4px;flex-shrink:0;" onerror="this.src='/static/vinyl.svg'" loading="lazy">
                    <span style="font-size:14px">${escHtml(s.album || '-')}</span>
                </div>
            </td>
            <td style="width:90px;vertical-align:middle;font-size:14px">${formatDuration(s.duration)}</td>
            <td style="width:80px;vertical-align:middle"><span class="badge bg-secondary">${escHtml(s.format || '?')}</span></td>
            <td>
                <div class="d-flex gap-1">
                <button class="btn btn-sm btn-outline-accent play-btn" onclick="MN.playSong(${s._idx})" title="通过小爱音箱播放">
                    <i class="bi bi-play-fill"></i>
                </button>
                <button class="btn btn-sm btn-outline-accent add-to-pl-btn" data-filepath="${escAttr(s.filepath)}" onclick="MN.showAddToPlaylist(this.dataset.filepath, event)" title="加入歌单">
                    <i class="bi bi-plus-circle"></i>
                </button>
                <button class="btn btn-sm btn-outline-accent fav-btn" data-filepath="${escAttr(s.filepath)}" onclick="MN.toggleFavoriteRow(this)" title="收藏">
                    <i class="bi ${s.favorite ? 'bi-heart-fill' : 'bi-heart'}" style="${s.favorite ? 'color:#ef4444;' : ''}"></i>
                </button>
                <button class="btn btn-sm btn-outline-accent" data-filepath="${escAttr(s.filepath)}" data-title="${escAttr(s.title || '')}" data-artist="${escAttr(s.artist || '')}" onclick="MN.showSongLyrics(this.dataset.filepath,this.dataset.title,this.dataset.artist)" title="查看歌词">
                    <i class="bi bi-music-note-list"></i>
                </button>
                <button class="btn btn-sm btn-outline-accent" data-filepath="${escAttr(s.filepath)}" onclick="MN.showMetadataEditor(this.dataset.filepath)" title="编辑元数据">
                    <i class="bi bi-pencil"></i>
                </button>
                <button class="btn btn-sm btn-outline-danger del-song-btn" data-filepath="${escAttr(s.filepath)}" onclick="MN.deleteSong(this.dataset.filepath)" title="删除">
                    <i class="bi bi-trash"></i>
                </button>
                </div>
            </td>
        </tr>
    `).join('');
    renderSongPagination();
    highlightCurrentSong();
}

function renderSongPagination() {
    const container = document.getElementById('songPagination');
    const totalPages = Math.ceil(filteredCache.length / songPageSize) || 1;
    if (totalPages <= 1 && filteredCache.length <= Math.min(...SONG_PAGE_SIZES)) {
        container.innerHTML = '';
        return;
    }
    let html = '<div class="d-flex align-items-center justify-content-center gap-2 flex-wrap">';
    html += `<button class="btn btn-sm btn-outline-accent" onclick="MN.goToSongPage(1)" ${currentPage === 1 ? 'disabled' : ''} title="首页"><i class="bi bi-chevron-double-left"></i></button>`;
    html += `<button class="btn btn-sm btn-outline-accent" onclick="MN.goToSongPage(${currentPage - 1})" ${currentPage === 1 ? 'disabled' : ''} title="上一页"><i class="bi bi-chevron-left"></i></button>`;
    html += `<span class="px-2 small" style="color:var(--text-primary);">第 ${currentPage} / ${totalPages} 页</span>`;
    html += `<button class="btn btn-sm btn-outline-accent" onclick="MN.goToSongPage(${currentPage + 1})" ${currentPage === totalPages ? 'disabled' : ''} title="下一页"><i class="bi bi-chevron-right"></i></button>`;
    html += `<button class="btn btn-sm btn-outline-accent" onclick="MN.goToSongPage(${totalPages})" ${currentPage === totalPages ? 'disabled' : ''} title="末页"><i class="bi bi-chevron-double-right"></i></button>`;
    // 每页数量选择器
    html += '<div class="d-flex align-items-center gap-1"><small style="color:var(--text-secondary);">每页</small>';
    html += '<select class="form-select form-select-dark form-select-sm" style="width:auto;display:inline-block;" onchange="MN.changePageSize(this.value)">';
    SONG_PAGE_SIZES.forEach(s => {
        html += `<option value="${s}" ${s === songPageSize ? 'selected' : ''}>${s}</option>`;
    });
    html += '</select><small style="color:var(--text-secondary);">条</small></div>';
    html += '</div>';
    container.innerHTML = html;
}

function goToSongPage(page) {
    const totalPages = Math.ceil(filteredCache.length / songPageSize) || 1;
    if (page < 1 || page > totalPages) return;
    currentPage = page;
    renderCurrentSongPage();
}

function changePageSize(newSize) {
    songPageSize = parseInt(newSize);
    localStorage.setItem('songPageSize', songPageSize);
    currentPage = 1;
    renderCurrentSongPage();
}

function sortSongs(field) {
    sortOrder = sortOrder === 'asc' ? 'desc' : 'asc';
    filteredCache.sort((a, b) => {
        const va = (a[field] || '').toLowerCase();
        const vb = (b[field] || '').toLowerCase();
        return sortOrder === 'asc' ? va.localeCompare(vb) : vb.localeCompare(va);
    });
    currentPage = 1;
    renderCurrentSongPage();
    document.getElementById('sortTitleBtn').innerHTML =
        `<i class="bi bi-arrow-${sortOrder === 'asc' ? 'down' : 'up'}"></i>`;
    localStorage.setItem('musicnest_songSortOrder', sortOrder);
}

// ===== 专辑网格视图 =====
let currentView = 'list';

function setSongView(view) {
    currentView = view;
    document.getElementById('viewSongBtn').classList.toggle('active', view === 'list');
    document.getElementById('viewAlbumBtn').classList.toggle('active', view === 'grid');
    document.getElementById('viewArtistBtn').classList.toggle('active', view === 'artist');
    // R3-14: 窄屏 pill 同步高亮
    document.querySelectorAll('#musicFilterPills [data-mview-type]').forEach(b => {
        b.classList.toggle('active', b.dataset.mviewType === view);
    });
    document.getElementById('songTableContainer').classList.toggle('d-none', view !== 'list');
    document.getElementById('albumGridContainer').classList.toggle('d-none', view !== 'grid');
    document.getElementById('artistGridContainer').classList.toggle('d-none', view !== 'artist');
    const dupContainer = document.getElementById('duplicatesContainer');
    if (dupContainer) dupContainer.classList.add('d-none');

    // Move search box to the appropriate header slot
    const searchGroup = document.getElementById('searchGroup');
    let targetSlot;
    if (view === 'list') targetSlot = document.getElementById('songListSearchSlot');
    else if (view === 'grid') targetSlot = document.getElementById('albumListSearchSlot');
    else targetSlot = document.getElementById('artistListSearchSlot');
    if (searchGroup.parentElement !== targetSlot) {
        targetSlot.appendChild(searchGroup);
    }
    localStorage.setItem("musicnest_currentView", view);
    const placeholders = { list: '搜索歌曲...', grid: '搜索专辑...', artist: '搜索歌手...' };
    document.getElementById('searchKeyword').placeholder = placeholders[view] || '搜索...';

    if (view === 'artist') {
        renderArtistList(document.getElementById('searchKeyword').value);
    } else {
        filterSongs(document.getElementById('searchKeyword').value);
    }
}

// R3-14: 窄屏「更多」面板
function toggleMusicMore() {
    const panel = document.getElementById('musicMorePanel');
    if (!panel) return;
    panel.classList.toggle('d-none');
}

function renderAlbumGrid() {
    const albums = {};
    filteredCache.forEach((s, i) => {
        const albumKey = (s.album || '未知专辑') + '|||' + (s.artist || '');
        if (!albums[albumKey]) {
            albums[albumKey] = {album: s.album || '未知专辑', artist: s.artist || '', songs: [], origIdx: s._idx};
        }
        albums[albumKey].songs.push(s);
    });

    let albumList = Object.values(albums);
    const sortVal = document.getElementById('albumSortSelect').value;
    if (sortVal === 'album-asc') {
        albumList.sort((a, b) => a.album.localeCompare(b.album, 'zh'));
    } else if (sortVal === 'album-desc') {
        albumList.sort((a, b) => b.album.localeCompare(a.album, 'zh'));
    } else if (sortVal === 'songs-desc') {
        albumList.sort((a, b) => b.songs.length - a.songs.length);
    } else if (sortVal === 'artist-asc') {
        albumList.sort((a, b) => a.artist.localeCompare(b.artist, 'zh'));
    }

    const container = document.getElementById('albumGridView');
    const _akw = _searchKeyword();
    document.getElementById('albumCount').textContent = _akw
        ? `筛选 ${albumList.length} 张` : `共 ${albumList.length} 张`;
    if (!albumList.length) {
        // R3-07: 专辑视图空态
        container.innerHTML = _musicEmptyStateBlock();
        const pagContainer = document.getElementById('albumPagination');
        if (pagContainer) pagContainer.innerHTML = '';
        return;
    }

    // Album pagination
    const totalAlbumPages = Math.ceil(albumList.length / albumPageSize) || 1;
    if (currentPage > totalAlbumPages) currentPage = totalAlbumPages;
    const start = (currentPage - 1) * albumPageSize;
    const pageAlbums = albumList.slice(start, start + albumPageSize);

    container.innerHTML = pageAlbums.map((a, i) => `
        <div class="col">
            <div class="album-card" data-album="${escAttr(a.album)}" data-artist="${escAttr(a.artist)}" onclick="MN.showAlbumSongs(this.dataset.album, this.dataset.artist)">
                <div style="position:relative;">
                    <img src="/api/music/cover/${a.origIdx}" alt="${escAttr(a.album)}"
                         onerror="this.src='/static/vinyl.svg'" loading="lazy">
                    <span style="position:absolute;top:4px;left:4px;background:var(--accent);color:#000;border-radius:4px;padding:1px 7px;font-size:11px;font-weight:700;line-height:1.4;z-index:1;">${start + i + 1}</span>
                </div>
                <div class="album-card-body">
                    <div class="album-card-title">${escHtml(a.album)}</div>
                    <div class="album-card-artist">${escHtml(a.artist) || '-'} · ${a.songs.length}首</div>
                    <button class="btn btn-sm btn-accent w-100 mt-1" data-album="${escAttr(a.album)}" data-artist="${escAttr(a.artist)}" onclick="event.stopPropagation();MN.playAlbumSongs(this.dataset.album, this.dataset.artist)">
                        <i class="bi bi-play-fill"></i> 播放全部
                    </button>
                    <button class="btn btn-sm btn-outline-accent w-100 mt-1" data-album="${escAttr(a.album)}" onclick="event.stopPropagation();MN.toggleFavoriteEntity('album', this.dataset.album)" title="收藏专辑">
                        <i class="bi ${_isFavoriteEntity('album', a.album) ? 'bi-heart-fill' : 'bi-heart'}" style="${_isFavoriteEntity('album', a.album) ? 'color:#ef4444;' : ''}"></i> 收藏专辑
                    </button>
                    <button class="btn btn-sm btn-outline-danger w-100 mt-1" data-album="${encodeURIComponent(a.album)}" data-artist="${encodeURIComponent(a.artist)}" onclick="event.stopPropagation();MN.deleteAlbum(this.dataset.album, this.dataset.artist)">
                        <i class="bi bi-trash"></i> 删除
                    </button>
                </div>
            </div>
        </div>
    `).join('');

    // Render album pagination
    const pagContainer = document.getElementById('albumPagination');
    if (totalAlbumPages <= 1 && albumList.length <= Math.min(...ALBUM_PAGE_SIZES)) {
        pagContainer.innerHTML = '';
    } else {
        pagContainer.innerHTML = `<div class="d-flex align-items-center justify-content-center gap-2 flex-wrap">
            <button class="btn btn-sm btn-outline-accent" onclick="MN.goToAlbumPage(1)" ${currentPage === 1 ? 'disabled' : ''} title="首页"><i class="bi bi-chevron-double-left"></i></button>
            <button class="btn btn-sm btn-outline-accent" onclick="MN.goToAlbumPage(${currentPage - 1})" ${currentPage === 1 ? 'disabled' : ''} title="上一页"><i class="bi bi-chevron-left"></i></button>
            <span class="px-2 small" style="color:var(--text-primary);">第 ${currentPage} / ${totalAlbumPages} 页</span>
            <button class="btn btn-sm btn-outline-accent" onclick="MN.goToAlbumPage(${currentPage + 1})" ${currentPage === totalAlbumPages ? 'disabled' : ''} title="下一页"><i class="bi bi-chevron-right"></i></button>
            <button class="btn btn-sm btn-outline-accent" onclick="MN.goToAlbumPage(${totalAlbumPages})" ${currentPage === totalAlbumPages ? 'disabled' : ''} title="末页"><i class="bi bi-chevron-double-right"></i></button>
            <div class="d-flex align-items-center gap-1"><small style="color:var(--text-secondary);">每页</small>
            <select class="form-select form-select-dark form-select-sm" style="width:auto;display:inline-block;" onchange="MN.changeAlbumPageSize(this.value)">
            ${ALBUM_PAGE_SIZES.map(s => `<option value="${s}" ${s === albumPageSize ? 'selected' : ''}>${s}</option>`).join('')}
            </select><small style="color:var(--text-secondary);">张</small></div>
        </div>`;
    }
}

function goToAlbumPage(page) {
    const albums = {};
    filteredCache.forEach((s) => {
        const albumKey = (s.album || '未知专辑') + '|||' + (s.artist || '');
        if (!albums[albumKey]) albums[albumKey] = true;
    });
    const totalAlbumPages = Math.ceil(Object.keys(albums).length / albumPageSize) || 1;
    if (page < 1 || page > totalAlbumPages) return;
    currentPage = page;
    renderAlbumGrid();
}

function changeAlbumPageSize(newSize) {
    albumPageSize = parseInt(newSize);
    localStorage.setItem('albumPageSize', albumPageSize);
    currentPage = 1;
    renderAlbumGrid();
}

function escAttr(s) {
    if (!s) return '';
    return s.replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/'/g, '&#39;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}

function showArtistSongs(artist) {
    const songs = songsCache.filter(s => (s.artist || '') === artist);
    document.getElementById('albumSongsModalTitle').textContent =
        artist + ' 共 ' + songs.length + ' 首';
    document.getElementById('albumSongsTableBody').innerHTML = songs.map((s, i) => `
        <tr>
            <td style="width:40px;color:var(--text-primary);vertical-align:middle;">${i + 1}</td>
            <td style="vertical-align:middle;"><i class="bi bi-file-earmark-music me-2 text-accent"></i>${escHtml(s.title)}</td>
            <td class="small" style="vertical-align:middle;">${formatDuration(s.duration)}</td>
            <td style="vertical-align:middle;"><span class="badge bg-secondary">${escHtml(s.format || '?')}</span></td>
            <td style="vertical-align:middle;">
                <button class="btn btn-sm btn-outline-accent play-btn" onclick="MN.playSongFromList(${i}, '_artistSongsList')">
                    <i class="bi bi-play-fill"></i>
                </button>
            </td>
        </tr>
    `).join('');
    window._artistSongsList = songs;
    const modal = bootstrap.Modal.getOrCreateInstance(document.getElementById('albumSongsModal'));
    modal.show();
}

function showAlbumSongs(album, artist) {
    const songs = songsCache.filter(s =>
        (s.album || '未知专辑') === album && (s.artist || '') === artist
    );
    document.getElementById('albumSongsModalTitle').textContent =
        album + ' - ' + (artist || '未知歌手') + ' 共 ' + songs.length + ' 首';
    document.getElementById('albumSongsTableBody').innerHTML = songs.map((s, i) => `
        <tr>
            <td style="width:40px;color:var(--text-primary);vertical-align:middle;">${i + 1}</td>
            <td style="vertical-align:middle;"><i class="bi bi-file-earmark-music me-2 text-accent"></i>${escHtml(s.title)}</td>
            <td class="small" style="vertical-align:middle;">${formatDuration(s.duration)}</td>
            <td style="vertical-align:middle;"><span class="badge bg-secondary">${escHtml(s.format || '?')}</span></td>
            <td style="vertical-align:middle;">
                <button class="btn btn-sm btn-outline-accent play-btn" onclick="MN.playSongFromList(${i}, '_albumSongsList')">
                    <i class="bi bi-play-fill"></i>
                </button>
            </td>
        </tr>
    `).join('');
    window._albumSongsList = songs;
    const modal = bootstrap.Modal.getOrCreateInstance(document.getElementById('albumSongsModal'));
    modal.show();
}

// 从指定列表播放（替换播放列表，非增量）
async function playSongFromList(index, listVar) {
    const songs = window[listVar] || [];
    if (songs.length === 0) { showToast('没有可播放的歌曲', 'danger'); return; }
    playSongByList(songs, index);
}

// ===== P2-2: 播放设备选择 =====
async function refreshPlayerDeviceSelect() {
    const sel = document.getElementById('playerDeviceSelect');
    if (!sel) return;
    try {
        const [devR, cfgR] = await Promise.all([api('/api/devices'), api('/api/config')]);
        // R3-03: 顺带更新「0 台启用设备」横幅（接口失败时隐藏）
        if (devR.code === 0 && Array.isArray(devR.data)) {
            window._devices = devR.data;
            updateDeviceEnableBanner(devR.data);
        } else {
            updateDeviceEnableBanner([]);
        }
        const devices = (devR.data || []).filter(d => d.selected || d.presence === 'online');
        const preferred = (cfgR.data && cfgR.data.preferred_device_id) || '';
        if (!devices.length) {
            sel.innerHTML = '<option value="">无可用设备</option>';
            return;
        }
        sel.innerHTML = devices.map(d => {
            // R4-11: 全站优先显示本地别名
            const rawName = d.display_name || d.name || d.deviceID || '';
            const label = rawName.slice(0, 14) + (d.presence === 'online' ? '' : '（离线）');
            return '<option value="' + escAttr(d.deviceID) + '">' + escHtml(label) + '</option>';
        }).join('');
        if (preferred && devices.some(d => d.deviceID === preferred)) {
            sel.value = preferred;
        }
    } catch (e) { /* 静默 */ }
}

async function changePreferredDevice(deviceId) {
    if (!deviceId) return;
    const r = await api('/api/config', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({preferred_device_id: deviceId})
    });
    if (r.code === 0) showToast('已切换播放设备');
    else showToast(r.msg || '切换失败', 'danger');
}

// ===== R3-16: 统一播放设备解析 =====
// 优先 #playerDeviceSelect（preferred_device_id），否则第一台 online 且 selected 的设备
async function resolvePlayDevice() {
    const sel = document.getElementById('playerDeviceSelect');
    const preferredId = (sel && sel.value) || '';
    const devR = await api('/api/devices');
    const devices = devR.data || [];
    if (preferredId) {
        const pref = devices.find(d => d.deviceID === preferredId);
        if (pref && pref.presence === 'online' && pref.selected) {
            return {device: pref, devices: devices};
        }
    }
    const fallback = devices.find(d => d.presence === 'online' && d.selected);
    return {device: fallback || null, devices: devices};
}

function _noDeviceToast(devices) {
    const list = devices || [];
    if (!list.some(d => d.presence === 'online')) {
        showToast('没有在线的小爱音箱设备，请先确保设备已连接', 'danger');
    } else if (!list.some(d => d.selected)) {
        showToast('没有已启用的设备，请前往设备管理页启用', 'danger');
    } else {
        showToast('没有已启用且在线的小爱音箱设备', 'danger');
    }
}

// ===== 播放 =====
async function playSong(index) {
    const btn = document.querySelector(`.play-btn[onclick="MN.playSong(${index})"]`);
    if (btn) {
        btn.disabled = true;
        btn.innerHTML = '<i class="bi bi-hourglass-split"></i>';
    }

    try {
        // 使用当前显示的歌曲列表（filteredCache），而非全库
        const songs = filteredCache || [];
        if (songs.length === 0) {
            showToast('没有可播放的歌曲', 'danger');
            return;
        }
        // index 是库索引（_idx），需转换为在 filteredCache 中的位置
        const playIndex = songs.findIndex(s => s._idx === index);
        if (playIndex === -1) {
            showToast('歌曲不在当前列表中', 'danger');
            return;
        }

        // O4/R5-11(优化): 已开启本机播放时不再依赖音箱/设备选择——浏览器直接出声，
        // 同时把队列同步给后端（失败不影响本机播放），语音/状态页仍可看到当前队列。
        if (localPlaybackEnabled) {
            const song = songs[playIndex];
            window._currentPlaylist = songs;
            window._currentPlaylistOffset = 0;
            currentPlaylistIndex = playIndex;
            currentLibraryIdx = song._idx;
            currentSongObj = song;
            highlightCurrentSong();
            document.getElementById('bottomPlayer').classList.remove('d-none');
            updatePlayerUI({
                song: song,
                current_index: song._idx,
                playlist_length: songs.length,
                is_playing: true,
                duration: song.duration || 0,
                stale: false,
            });
            _playLocalIndex(song._idx, 0);
            api('/api/player/playlist', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({action: 'set', songs: songs}),
            }).then(() => _reportLocalState({is_playing: true}));
            return;
        }

        // R3-16: 统一走 resolvePlayDevice
        const {device: targetDevice, devices} = await resolvePlayDevice();
        if (!targetDevice) {
            _noDeviceToast(devices);
            return;
        }

        // 调用播放器 API（songs 非空时整体替换播放列表）
        const r = await api('/api/player/play', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({
                song_index: playIndex,
                songs: songs,
                device_id: targetDevice.deviceID
            })
        });

        if (r.code === 0) {
            // 显示底部播放器
            updatePlayerUI(r.data);
            document.getElementById('bottomPlayer').classList.remove('d-none');
            // 转码进度展示
            if (r.data.needs_transcode && r.data.transcode_real_index !== undefined) {
                startTranscodePolling(r.data.transcode_real_index);
            } else {
                stopTranscodePolling();
            }
        } else {
            showToast('播放失败: ' + (r.msg || '未知错误'), 'danger');
        }
    } catch (e) {
        showToast('播放出错: ' + e.message, 'danger');
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.innerHTML = '<i class="bi bi-play-fill"></i>';
        }
    }
}

// ===== 本地实时过滤 =====
function _searchKeyword() {
    const el = document.getElementById('searchKeyword');
    return ((el && el.value) || '').trim();
}

// R3-07: 统一空态（图标 + 没有匹配结果 + 清除搜索 / 去在线下载）
function _musicEmptyStateRow(colspan) {
    const kw = _searchKeyword();
    if (kw) {
        return '<tr><td colspan="' + colspan + '"><div class="mn-empty">' +
            '<i class="bi bi-search"></i>没有匹配结果' +
            '<div class="small mt-1">关键词「' + escHtml(kw) + '」在本地曲库中没有命中</div>' +
            '<div class="mn-empty-actions">' +
            '<button class="btn btn-sm btn-outline-accent" onclick="MN.clearSearch()">清除搜索</button>' +
            '<button class="btn btn-sm btn-accent" onclick="MN.goOnlineDownload()">去在线下载</button>' +
            '</div></div></td></tr>';
    }
    return '<tr><td colspan="' + colspan + '"><div class="mn-empty"><i class="bi bi-music-note-list"></i>' +
        '暂无歌曲<div class="small mt-1">点击「开始扫描」索引 NAS 音乐库</div></div></td></tr>';
}

function _musicEmptyStateBlock() {
    const kw = _searchKeyword();
    if (kw) {
        return '<div class="col-12"><div class="mn-empty"><i class="bi bi-search"></i>没有匹配结果' +
            '<div class="small mt-1">关键词「' + escHtml(kw) + '」在本地曲库中没有命中</div>' +
            '<div class="mn-empty-actions">' +
            '<button class="btn btn-sm btn-outline-accent" onclick="MN.clearSearch()">清除搜索</button>' +
            '<button class="btn btn-sm btn-accent" onclick="MN.goOnlineDownload()">去在线下载</button>' +
            '</div></div></div>';
    }
    return '<div class="col-12"><div class="mn-empty"><i class="bi bi-collection"></i>暂无数据</div></div>';
}

// R3-07: 计数改为「筛选 N / 共 M」并同步清除按钮
function _updateMusicCounts() {
    const kw = _searchKeyword();
    const el = document.getElementById('songCount');
    if (el) {
        el.textContent = kw
            ? `筛选 ${filteredCache.length} / 共 ${songsCache.length}`
            : `共 ${songsCache.length} 首`;
    }
    const clearBtn = document.getElementById('searchClearBtn');
    if (clearBtn) clearBtn.classList.toggle('d-none', !kw);
}

function clearSearch() {
    const input = document.getElementById('searchKeyword');
    if (input) input.value = '';
    filterSongs('');
}

function goOnlineDownload() {
    const kw = _searchKeyword();
    navTo('online-download');
    const input = document.getElementById('onlineSearchKeyword');
    if (input) {
        input.value = kw;
        try { input.focus(); } catch (e) { /* 忽略 */ }
    }
}

function filterSongs(kw) {
    kw = (kw || '').toLowerCase().trim();
    if (!kw) {
        filteredCache = [...songsCache];
    } else {
        filteredCache = songsCache.filter(s => {
            const title = (s.title || '').toLowerCase();
            const artist = (s.artist || '').toLowerCase();
            const album = (s.album || '').toLowerCase();
            return title.includes(kw) || artist.includes(kw) || album.includes(kw);
        });
    }
    // R3-07: 不再把关键词写进 localStorage（刷新后不自动恢复上次搜索）
    localStorage.removeItem('musicnest_searchKeyword');
    // 应用当前排序
    filteredCache.sort((a, b) => {
        const va = (a.title || '').toLowerCase();
        const vb = (b.title || '').toLowerCase();
        return sortOrder === 'asc' ? va.localeCompare(vb) : vb.localeCompare(va);
    });
    currentPage = 1;
    if (currentView === 'grid') {
        renderAlbumGrid();
    } else if (currentView === 'artist') {
        renderArtistList(kw);
    } else {
        renderCurrentSongPage();
    }
    _updateMusicCounts();
}

// ===== 播放器控制 =====

// 播放模式图标映射
const PLAY_MODE_ICONS = {
    'single': 'bi-music-note',
    'single_loop': 'bi-arrow-repeat',
    'list': 'bi-list',
    'list_loop': 'bi-arrow-repeat',
    'shuffle': 'bi-shuffle',
    'random': 'bi-shuffle',
};

// 播放模式标题映射
const PLAY_MODE_TITLES = {
    'single': '单曲播放',
    'single_loop': '单曲循环',
    'list': '列表播放',
    'list_loop': '列表循环',
    'shuffle': '随机播放',
    'random': '随机播放',
};

let progressTimer = null;
let progressPollDelay = 500;  // R5-16: 进度轮询当前间隔（stale 降频/本地模式 8s）
let isDragging = false;
let currentDuration = 0;
let localPosition = 0;
let localTimer = null;
let apiStarted = false;  // API position 是否开始走了
let currentPlaylistIndex = null;  // 追踪当前播放歌曲在播放列表中的索引（用于检测歌曲切换）
let currentLibraryIdx = null;    // 追踪当前播放歌曲在音乐库中的 _idx（用于高亮行匹配）
let _lastPlaylistSignature = '';  // 追踪播放列表变化（长度+当前索引），用于自动刷新面板

// 始终更新播放模式图标（即使没有歌曲在播）
function updateModeIcon(state) {
    if (!state || !state.mode) return;
    // 后端可能返回 random，归一化为 shuffle 显示
    const mode = state.mode === 'random' ? 'shuffle' : state.mode;
    window._playerMode = mode;  // O4: 本机播放切歌时复用当前模式
    const modeIcon = document.getElementById('playerModeIcon');
    if (modeIcon) {
        modeIcon.className = 'bi ' + (PLAY_MODE_ICONS[mode] || 'bi-music-note');
    }
    const modeBtn = document.getElementById('playerModeBtn');
    if (modeBtn) {
        modeBtn.title = '播放模式: ' + (PLAY_MODE_TITLES[mode] || mode);
    }
}

// 从已获取的 state 渲染播放列表面板（避免重复请求 /api/player/state）
// P1-4: 播放列表编辑（插入下一首 / 移除 / 清空）
async function _playlistOp(action, payload) {
    const r = await api('/api/player/playlist', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(Object.assign({action: action}, payload || {}))
    });
    if (r.code !== 0) {
        showToast(r.msg || '操作失败', 'danger');
        return r;
    }
    if (r.data) {
        updatePlayerUI(r.data);
        // R5-10: 接口返回的是 60 首窗口，面板展开时重新拉完整队列，避免被窗口数据截断
        const panel = document.getElementById('playlistPanel');
        if (panel && !panel.classList.contains('d-none')) {
            await refreshPlaylistPanel();
        } else {
            renderPlaylistPanelFromState(r.data);
        }
    }
    return r;
}

async function playlistInsertNext(index) {
    const list = window._currentPlaylist || [];
    // Q-5: 面板可能是窗口化数据，index 是全局序号，需要减去窗口偏移
    const localIdx = parseInt(index) - (window._currentPlaylistOffset || 0);
    const item = list[localIdx];
    if (!item) return;
    // R4-07: "下一首播放"改为去重移动——队列已有该曲时先从原位置移除，
    // 再插到当前曲之后，避免同一首歌出现两份。
    const r = await _playlistOp('move_next', {songs: [item], mode: 'move'});
    if (r && r.code === 0) {
        // R6-07: "当前播放曲"后端返回 moved=false/removed=0，优先用后端文案，避免误导
        if (r.msg) showToast(r.msg);
        else showToast((r.data && r.data.moved) ? '已移动到下一首（队列已去重）' : '已加入下一首');
    }
}

async function playlistRemoveAt(index) {
    await _playlistOp('remove', {index: parseInt(index)});
}

async function playlistClear() {
    if (!confirm('确定清空播放列表吗？')) return;
    await _playlistOp('clear');
}

function renderPlaylistPanelFromState(state) {
    if (!state) return;
    const songs = state.playlist || [];
    // Q-5: 轮询返回的是 current_index 附近的窗口，需带上偏移量显示全局序号
    const offset = state.playlist_offset || 0;
    window._currentPlaylist = songs;
    window._currentPlaylistOffset = offset;
    const currentIdx = state.current_index;

    document.getElementById('playlistCount').textContent =
        state.playlist_length ? `共 ${state.playlist_length} 首` : '';

    if (songs.length === 0) {
        document.getElementById('playlistItems').innerHTML =
            '<li class="text-muted px-3 py-2">暂无歌曲</li>';
        return;
    }

    document.getElementById('playlistItems').innerHTML = songs.map((s, i) => {
        const gi = i + offset;
        return `
        <li class="${gi === currentIdx ? 'current' : ''}" data-index="${gi}" onclick="MN.playlistPlaySong(this.dataset.index)">
            <span class="pl-index">${gi + 1}</span>
            <span class="pl-title">${escHtml(s.title)}</span>
            <span class="pl-artist">${escHtml(s.artist || '-')}</span>
            <span class="pl-ops d-flex gap-1 ms-2">
                <button class="btn btn-sm btn-link p-0" data-index="${gi}" onclick="event.stopPropagation();MN.playlistInsertNext(this.dataset.index)" title="${gi === currentIdx ? '当前播放曲无需移动' : '下一首播放'}" style="color:#9ca3b0;" ${gi === currentIdx ? 'disabled' : ''}>
                    <i class="bi bi-arrow-up-circle"></i>
                </button>
                <button class="btn btn-sm btn-link p-0" data-index="${gi}" onclick="event.stopPropagation();MN.playlistRemoveAt(this.dataset.index)" title="从列表移除" style="color:#9ca3b0;">
                    <i class="bi bi-x-circle"></i>
                </button>
            </span>
        </li>
    `;
    }).join('');

    // 仅在当前歌曲索引变化时滚动到当前播放歌曲（避免每次刷新都触发滚动）
    const currentEl = document.querySelector('#playlistItems li.current');
    if (currentEl && currentIdx !== window._lastScrolledIdx) {
        currentEl.scrollIntoView({behavior: 'smooth', block: 'center'});
        window._lastScrolledIdx = currentIdx;
    }
}

function updatePlayerUI(state) {
    if (!state) return;

    const hasSong = state.current_index !== null && state.current_index !== undefined && state.song;

    // If speaker is playing independently (no MusicNest playlist), still show player
    if (!hasSong && !state.is_playing) {
        return;
    }

    // 检测歌曲切换：仅在歌曲变化时重启进度轮询，避免每 5 秒重复重启
    const song = state.song;
    const songChanged = hasSong && state.current_index !== currentPlaylistIndex;
    if (hasSong) {
        currentPlaylistIndex = state.current_index;
        // 更新高亮用的 _idx：优先用 song._idx，否则用 filepath 匹配
        if (song && song._idx !== undefined && song._idx !== null) {
            currentLibraryIdx = song._idx;
        } else if (song && song.filepath && songsCache.length > 0) {
            const matched = songsCache.find(s => s.filepath === song.filepath);
            if (matched) currentLibraryIdx = matched._idx;
        }
    }

    const songTitle = hasSong ? (song ? (song.display_title || song.title || '未知歌曲') : '未知歌曲') : '音箱正在播放';
    document.getElementById('playerSongName').textContent = songTitle;
    document.getElementById('playerSongArtist').textContent = hasSong ? (song ? (song.display_artist || song.artist || '-') : '-') : '（非 MusicNest 发起的播放）';
    currentSongObj = hasSong ? song : null;
    maybeLoadLyrics(currentSongObj);
    updatePlayerFavorite(currentSongObj);

    // Update mobile now-playing indicator
    const mobileEl = document.getElementById('mobileNowPlaying');
    if (mobileEl) {
        mobileEl.textContent = hasSong ? ((song.artist ? song.artist + ' - ' : '') + (song ? song.title : '')) : '音箱正在播放';
    }

    // 播放/暂停图标
    // R4-06: 本机播放时以浏览器音频的 paused 为准，服务端状态只同步歌名/封面/时长，
    // 不能再用服务端 is_playing（本机播放时音箱是暂停态）把图标改回"播放"并停掉进度轮询
    const icon = document.getElementById('playerPlayIcon');
    if (localPlaybackEnabled && localAudio) {
        icon.className = localAudio.paused ? 'bi bi-play-fill' : 'bi bi-pause-fill';
        if (!localAudio.paused && !progressTimer) startProgressPoll();
    } else if (state.is_playing) {
        icon.className = 'bi bi-pause-fill';
        if (state.source === 'local') {
            // R6-05: 其它标签页看到"本机正在播放"，但没有本地 audio，别用设备进度覆盖
            stopProgressPoll();
        } else if (songChanged || !progressTimer) {
            startProgressPoll();
        }
    } else {
        icon.className = 'bi bi-play-fill';
        stopProgressPoll();
    }
    
    // 封面
    const coverEl = document.getElementById('playerCover');
    if (hasSong && song && song.cover_url) {
        coverEl.src = song.cover_url;
        coverEl.style.display = 'block';
    } else if (hasSong) {
        coverEl.src = `/api/music/cover/${state.current_index}`;
        coverEl.style.display = 'block';
    } else {
        coverEl.src = '/static/vinyl.svg';
        coverEl.style.display = 'block';
    }
    
    // 进度条初始显示（来自 state.duration）
    if (state.duration > 0) {
        document.getElementById('playerTotalTime').textContent = formatDuration(state.duration);
    }

    // 播放模式图标由 updateModeIcon 在 fetchPlayerState 中无条件调用，此处不再重复设置

    // 音量
    // R6-07(优化): 本机播放时音量条的真相源是 audio.volume（后端只做回写）
    let shownVolume = state.volume;
    if (localPlaybackEnabled && localAudio) shownVolume = Math.round(localAudio.volume * 100);
    if (shownVolume !== undefined) {
        document.getElementById('playerVolume').value = shownVolume;
    }
    // 高亮当前播放歌曲
    highlightCurrentSong();
}

function highlightCurrentSong() {
    document.querySelectorAll('#songTableBody tr').forEach(tr => {
        tr.classList.remove('table-active');
    });
    if (currentLibraryIdx !== null && currentLibraryIdx !== undefined) {
        const row = document.getElementById('songRow_' + currentLibraryIdx);
        if (row) row.classList.add('table-active');
    }
}

async function fetchPlayerState() {
    const r = await api('/api/player/state');
    if (r.code === 0 && r.data) {
        const data = r.data;

        // 始终更新播放模式图标（语音指令切换模式后，即使没有歌曲在播也要同步图标）
        updateModeIcon(data);

        // R6-05: 本机播放中，设备/旧歌单状态（source!=local）不能覆盖本机歌名/封面/高亮
        if (localPlaybackEnabled && localAudio && !localAudio.paused && data.source !== 'local') {
            return data;
        }

        if (data.current_index !== null && data.current_index !== undefined) {
            updatePlayerUI(data);
            document.getElementById('bottomPlayer').classList.remove('d-none');
        } else if (data.is_playing) {
            // 音箱独立播放（非 MusicNest 发起），但仍在播放
            updatePlayerUI(data);
            document.getElementById('bottomPlayer').classList.remove('d-none');
        } else if (localPlaybackEnabled && localAudio && !localAudio.paused) {
            // R6-06: 本机播放中，后端状态可能还没回写完成，不要清封面/高亮
            const song = currentSongObj || null;
            updatePlayerUI({
                song: song,
                current_index: song ? song._idx : currentLibraryIdx,
                playlist_length: (window._currentPlaylist || []).length,
                is_playing: true,
                duration: song ? (song.duration || 0) : currentDuration,
                volume: Math.round(localAudio.volume * 100),
                stale: false,
            });
            document.getElementById('bottomPlayer').classList.remove('d-none');
        } else {
            // 没有正在播放的歌曲
            stopProgressPoll();
            stopTranscodePolling();
            updateProgress(0, 0);
            document.getElementById('playerCover').style.display = 'none';
            // 重置高亮状态，避免残留高亮行
            currentLibraryIdx = null;
            currentPlaylistIndex = null;
            highlightCurrentSong();
        }

        // 检测播放列表变化：当 playlist 长度或 current_index 变化时，
        // 若播放列表面板已展开则自动刷新（语音指令改了播放列表/模式后自动同步）
        const sig = (data.playlist || []).map(s => s.filepath || s.title).join(',') + ':' + (data.current_index ?? '') + ':' + (data.mode || '');
        if (sig !== _lastPlaylistSignature) {
            _lastPlaylistSignature = sig;
            const panel = document.getElementById('playlistPanel');
            if (panel && !panel.classList.contains('d-none')) {
                // R5-10/R5-09(优化): state 只带 60 首窗口。若面板已经展示完整队列且
                // 队列长度没变，只更新当前行高亮，不用 60 首窗口覆盖完整 200 首。
                const fullLen = window._playlistPanelFullLength;
                if (fullLen !== undefined && fullLen === (data.playlist_length ?? 0)) {
                    _highlightPlaylistPanelRow(data.current_index);
                } else {
                    window._playlistPanelFullLength = undefined;
                    renderPlaylistPanelFromState(data);
                }
            }
        }

        return data;
    }
    return null;
}

// ===== 进度轮询 =====

function startProgressPoll() {
    stopProgressPoll();
    apiStarted = false;
    progressPollDelay = 500;
    pollProgressApi();  // 立即拉一次 API 获取当前状态
    // 先高频轮询 API，等音箱真正开始播（R5-16: 改为可调度延时，stale 时降频）
    _scheduleProgressPoll(500);
}

function _scheduleProgressPoll(ms) {
    if (progressTimer) { clearTimeout(progressTimer); progressTimer = null; }
    progressPollDelay = ms;
    progressTimer = setTimeout(async () => {
        progressTimer = null;
        await pollProgressApi();
        _scheduleProgressPoll(progressPollDelay);
    }, ms);
}

function stopProgressPoll() {
    if (progressTimer) {
        clearTimeout(progressTimer);
        progressTimer = null;
    }
    if (localTimer) {
        clearInterval(localTimer);
        localTimer = null;
    }
    // 暂停时不重置 localPosition/apiStarted，保留以便恢复时对比
    // 切歌/停止播放时停止转码轮询
    stopTranscodePolling();
}

async function pollProgressApi() {
    const r = await api('/api/player/progress');
    if (r.code !== 0 || !r.data) return;
    currentDuration = r.data.duration;
    const apiPos = r.data.position;
    // R5-16: 设备状态 stale（设备离线/长时间无变化）时把轮询降到 2.5s，别每 0.5s 打后端
    progressPollDelay = r.data.stale ? 2500 : (apiStarted ? 8000 : 500);

    if (!apiStarted) {
        // 等 API position 开始走，音箱确认开始播了
        if (apiPos > 0) {
            apiStarted = true;
            localPosition = apiPos;
            updateProgress(Math.floor(localPosition), currentDuration);
            // 切本地平滑计时（只清本地计时器，不重置 apiStarted/localPosition）
            progressPollDelay = 8000;  // 降频到 8s 纠偏
            if (localTimer) { clearInterval(localTimer); localTimer = null; }
            localTimer = setInterval(() => {
                if (isDragging) return;
                if (currentDuration > 0) {
                    localPosition += 0.2;
                    if (localPosition > currentDuration) {
                        localPosition = currentDuration;
                        // 到达末尾时立即拉一次 API，快速检测单曲循环（position 回到 0）
                        pollProgressApi();
                        return;
                    }
                    updateProgress(Math.floor(localPosition), currentDuration);
                }
                // duration=0时不累加localPosition，只显示--:--
            }, 200);
        }
        return;
    }

    // 已进入本地模式：检测循环/切歌（apiPos 明显回退 → 重置到 apiPos）
    if (apiPos < localPosition - 3) {
        // 单曲循环、上一首、手动切歌等情况：设备 position 回到小值，本地需同步回退
        localPosition = apiPos;
        apiStarted = true;
    } else if (apiPos > localPosition + 2) {
        // 正向纠偏（设备比本地快，如拖动后恢复）
        localPosition = apiPos;
    }
    // 更新 duration
    updateProgress(Math.floor(localPosition), currentDuration);
}

// ===== P1-7: 收藏 =====
let favoritePaths = new Set();
let currentSongObj = null;

async function refreshFavoritePaths() {
    try {
        const r = await api('/api/music/favorites');
        const songs = (r.data && r.data.songs) || [];
        favoritePaths = new Set(songs.map(s => s.filepath));
        updatePlayerFavorite(currentSongObj);
    } catch (e) { /* 静默 */ }
}

function updatePlayerFavorite(song) {
    const btn = document.getElementById('playerFavBtn');
    const icon = document.getElementById('playerFavIcon');
    if (!btn || !icon) return;
    const hasPath = song && song.filepath;
    btn.classList.toggle('d-none', !hasPath);
    if (!hasPath) return;
    // R3-08: 优先用歌曲自带的 favorite（后端统一返回），本地集合兜底
    const fav = (typeof song.favorite === 'boolean') ? song.favorite : favoritePaths.has(song.filepath);
    icon.className = fav ? 'bi bi-heart-fill' : 'bi bi-heart';
    btn.style.color = fav ? '#ef4444' : '#9ca3b0';
}

// R3-08: 收藏切换后同步所有在展示的列表与计数
function _syncFavoriteFlag(filepath, fav) {
    songsCache.forEach(s => { if (s.filepath === filepath) s.favorite = fav; });
    filteredCache.forEach(s => { if (s.filepath === filepath) s.favorite = fav; });
    if (window._currentPlaylist) {
        window._currentPlaylist.forEach(s => { if (s.filepath === filepath) s.favorite = fav; });
    }
    if (currentSongObj && currentSongObj.filepath === filepath) {
        currentSongObj.favorite = fav;
        updatePlayerFavorite(currentSongObj);
    }
    document.querySelectorAll('.fav-btn').forEach(b => {
        if (b.dataset.filepath !== filepath) return;
        const icon = b.querySelector('i');
        if (!icon) return;
        icon.className = 'bi ' + (fav ? 'bi-heart-fill' : 'bi-heart');
        icon.style.color = fav ? '#ef4444' : '';
    });
}

async function toggleFavoriteCurrent() {
    if (!currentSongObj || !currentSongObj.filepath) return;
    const r = await api('/api/music/favorite', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({filepath: currentSongObj.filepath})
    });
    if (r.code === 0) {
        const fav = !!(r.data && r.data.favorite);
        if (fav) favoritePaths.add(currentSongObj.filepath);
        else favoritePaths.delete(currentSongObj.filepath);
        _syncFavoriteFlag(currentSongObj.filepath, fav);
        updatePlayerFavorite(currentSongObj);
        showToast(fav ? '已收藏' : '已取消收藏');
        refreshSongTableFavorite(currentSongObj.filepath);
    } else {
        showToast(r.msg || '操作失败', 'danger');
    }
}

async function toggleFavoriteRow(btn) {
    const fp = btn.dataset.filepath;
    if (!fp) return;
    const r = await api('/api/music/favorite', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({filepath: fp})
    });
    if (r.code !== 0) {
        showToast(r.msg || '操作失败', 'danger');
        return;
    }
    const fav = !!(r.data && r.data.favorite);
    if (fav) favoritePaths.add(fp); else favoritePaths.delete(fp);
    _syncFavoriteFlag(fp, fav);
    showToast(fav ? '已收藏' : '已取消收藏');
    if (!fav && currentMusicView === 'favorites') refreshSongTableFavorite(fp);
}

function refreshSongTableFavorite(filepath) {
    // 收藏视图下取消收藏需要把该行移除
    if (currentMusicView !== 'favorites') return;
    songsCache = songsCache.filter(s => s.filepath !== filepath);
    filteredCache = filteredCache.filter(s => s.filepath !== filepath);
    renderSongs(filteredCache.slice((currentPage - 1) * songPageSize, currentPage * songPageSize));
    _updateMusicCounts();
}

// ===== P0-2: 歌词面板 =====
let lyricsLines = [];
let lyricsSongPath = '';
let lyricsSongSize = 0;
let lyricsOffset = 0;
let lyricsActiveIdx = -1;

// B4a: 歌词偏移按歌曲持久化（localStorage），切歌/刷新后不用重新手动校准
// R6-14: 键改为「相对音乐库路径|文件大小」，并做真正的 LRU（先删后写），改名/换挂载点仍可命中
const LYRICS_OFFSET_KEY = 'musicnest_lyricsOffsetMap';
let _musicRootCache = '';

function _musicRootPath() {
    if (_musicRootCache) return _musicRootCache;
    const sample = (songsCache || []).find(s => s && s.filepath) || currentSongObj;
    const p = (sample && sample.filepath) || '';
    const m = p.match(/^(.*\/music)(\/|$)/i);
    return m ? m[1] : '';
}

function _lyricsOffsetKey(path, size) {
    if (!path) return '';
    const root = _musicRootPath();
    let rel = path;
    if (root && path.indexOf(root + '/') === 0) rel = path.slice(root.length + 1);
    else rel = path.split('/').filter(Boolean).slice(-2).join('/');
    return rel + '|' + (size || 0);
}

function _offsetEntryValue(entry) {
    if (entry && typeof entry === 'object') {
        const v = Number(entry.v || 0);
        return isFinite(v) ? v : 0;
    }
    const v = Number(entry || 0);
    return isFinite(v) ? v : 0;
}

function _offsetEntryTime(entry) {
    if (entry && typeof entry === 'object') {
        const t = Number(entry.t || 0);
        return isFinite(t) ? t : 0;
    }
    return 0;
}

function _loadLyricsOffset(path, size) {
    try {
        const all = JSON.parse(localStorage.getItem(LYRICS_OFFSET_KEY) || '{}') || {};
        const key = _lyricsOffsetKey(path, size);
        if (key && all[key] !== undefined) return _offsetEntryValue(all[key]);
        // 兼容旧版：绝对路径键 / 纯数字值
        if (all[path] !== undefined) return _offsetEntryValue(all[path]);
        // 改名兜底：同文件大小且唯一命中时沿用（避免换名后偏移丢失）
        if (size) {
            const matches = Object.keys(all).filter(k => k.endsWith('|' + size));
            if (matches.length === 1) return _offsetEntryValue(all[matches[0]]);
        }
        return 0;
    } catch (e) { return 0; }
}

function _saveLyricsOffset(path, value, size) {
    if (!path) return;
    try {
        const all = JSON.parse(localStorage.getItem(LYRICS_OFFSET_KEY) || '{}') || {};
        const key = _lyricsOffsetKey(path, size);
        delete all[path];  // 迁移旧绝对路径键，避免两套键并存
        delete all[key];   // 先删后写 = 真正的"最近使用"顺序
        if (Math.abs(value) >= 0.05) {
            all[key] = {v: Math.round(value * 10) / 10, t: Date.now()};
        }
        // 只保留最近 300 首（按写入时间淘汰），避免 localStorage 无限增长
        const keys = Object.keys(all);
        if (keys.length > 300) {
            keys.sort((a, b) => _offsetEntryTime(all[a]) - _offsetEntryTime(all[b]));
            keys.slice(0, keys.length - 300).forEach(k => delete all[k]);
        }
        localStorage.setItem(LYRICS_OFFSET_KEY, JSON.stringify(all));
    } catch (e) { /* 忽略 */ }
}

function _updateLyricsOffsetText() {
    const el = document.getElementById('lyricsOffsetText');
    if (el) el.textContent = (lyricsOffset > 0 ? '+' : '') + lyricsOffset + 's';
}

function toggleLyrics() {
    const panel = document.getElementById('lyricsPanel');
    const show = panel.classList.contains('d-none');
    panel.classList.toggle('d-none', !show);
    closeMobilePlayerMore();
    if (show) {
        renderLyrics();
        syncLyrics(localPosition || 0);
    }
}

function nudgeLyricsOffset(delta) {
    lyricsOffset = Math.round((lyricsOffset + delta) * 10) / 10;
    _updateLyricsOffsetText();
    _saveLyricsOffset(lyricsSongPath, lyricsOffset, lyricsSongSize);
    renderLyrics();
    syncLyrics(localPosition || 0);
}

async function maybeLoadLyrics(song) {
    const path = song && song.filepath ? song.filepath : '';
    if (!path) {
        if (lyricsSongPath !== '') {
            lyricsSongPath = '';
            lyricsLines = [];
            lyricsActiveIdx = -1;
            renderLyrics();
        }
        return;
    }
    if (path === lyricsSongPath) return;
    lyricsSongPath = path;
    lyricsSongSize = Number((song && song.size) || 0);
    lyricsLines = [];
    lyricsActiveIdx = -1;
    // B4a/R6-14: 恢复该歌曲上次的偏移（相对路径 + 文件大小）
    lyricsOffset = _loadLyricsOffset(path, lyricsSongSize);
    _updateLyricsOffsetText();
    try {
        const r = await api('/api/lyrics/file?filepath=' + encodeURIComponent(path));
        if (lyricsSongPath !== path) return;  // 加载期间已切歌
        lyricsLines = (r.code === 0 && r.data && r.data.lines) ? r.data.lines : [];
    } catch (e) {
        lyricsLines = [];
    }
    renderLyrics();
    syncLyrics(localPosition || 0);
}

function renderLyrics() {
    const body = document.getElementById('lyricsBody');
    if (!body) return;
    if (!lyricsLines.length) {
        body.innerHTML = '<div class="text-muted small">' +
            (lyricsSongPath ? '暂无歌词（可将同名 .lrc 放到歌曲目录）' : '播放歌曲后自动加载歌词') + '</div>';
        return;
    }
    body.innerHTML = lyricsLines.map((l, i) =>
        '<div class="lyric-line" data-i="' + i + '" style="padding:4px 0;font-size:14px;color:#c8ccd4;line-height:1.5;transition:color .2s;">' +
        (escHtml(l.text) || '&nbsp;') + '</div>'
    ).join('');
}

// R4-15: 曲库行查看歌词（只读弹窗，不影响当前播放）
async function showSongLyrics(filepath, title, artist) {
    const r = await api('/api/lyrics/file?filepath=' + encodeURIComponent(filepath || '') +
        '&title=' + encodeURIComponent(title || '') +
        '&artist=' + encodeURIComponent(artist || ''));
    if (r.code !== 0) {
        showToast(r.msg || '歌词加载失败', 'danger');
        return;
    }
    const data = r.data || {};
    const lines = data.lines || [];

    let el = document.getElementById('songLyricsModal');
    if (!el) {
        el = document.createElement('div');
        el.id = 'songLyricsModal';
        el.className = 'modal fade';
        el.innerHTML = '<div class="modal-dialog modal-dialog-scrollable modal-lg">' +
            '<div class="modal-content" style="background:var(--bg-secondary);color:var(--text-primary);">' +
            '<div class="modal-header"><h6 class="modal-title"></h6>' +
            '<button type="button" class="btn-close btn-close-white" data-bs-dismiss="modal"></button></div>' +
            '<div class="modal-body" id="songLyricsModalBody" style="line-height:1.9;font-size:14px;"></div>' +
            '</div></div>';
        document.body.appendChild(el);
    }
    el.querySelector('.modal-title').textContent = (title || '歌词') + (artist ? ' - ' + artist : '');
    const body = el.querySelector('#songLyricsModalBody');
    if (!lines.length) {
        body.innerHTML = '<div class="text-muted">暂无歌词。可在设置中开启「无 .lrc 时在线获取歌词」，或把同名 .lrc 放到歌曲目录。</div>';
    } else {
        body.innerHTML = lines.map(l =>
            '<div style="color:#c8ccd4;">' + (escHtml(l.text) || '&nbsp;') + '</div>'
        ).join('') + (data.source === 'online' ? '<div class="small text-muted mt-2">来源：网易云（已缓存）</div>' : '');
    }
    if (window.bootstrap && bootstrap.Modal) {
        bootstrap.Modal.getOrCreateInstance(el).show();
    } else {
        el.classList.add('show');
        el.style.display = 'block';
    }
}

function syncLyrics(position) {    const panel = document.getElementById('lyricsPanel');
    if (!panel || panel.classList.contains('d-none') || !lyricsLines.length) return;
    const pos = (position || 0) + lyricsOffset;
    let idx = -1;
    for (let i = 0; i < lyricsLines.length; i++) {
        if ((lyricsLines[i].time || 0) <= pos) idx = i;
        else break;
    }
    if (idx === lyricsActiveIdx) return;
    lyricsActiveIdx = idx;
    const body = document.getElementById('lyricsBody');
    body.querySelectorAll('.lyric-line').forEach(el => {
        const i = parseInt(el.dataset.i);
        const active = i === idx;
        el.style.color = active ? 'var(--accent)' : '#c8ccd4';
        el.style.fontWeight = active ? '600' : '400';
        el.style.fontSize = active ? '15px' : '14px';
        if (active) {
            const top = el.offsetTop - body.clientHeight / 2 + el.clientHeight / 2;
            body.scrollTo({ top: Math.max(0, top), behavior: 'smooth' });
        }
    });
}

function updateProgress(position, duration) {
    const posEl = document.getElementById('playerCurrentTime');
    const totalEl = document.getElementById('playerTotalTime');
    const barEl = document.getElementById('playerProgress');

    totalEl.textContent = formatDuration(duration);
    posEl.textContent = formatDuration(position);

    if (duration > 0) {
        const pct = Math.min(100, (position / duration) * 100);
        barEl.style.width = pct + '%';
    } else {
        barEl.style.width = '0%';
    }
    // P0-2: 歌词同步（面板关闭时 syncLyrics 内部直接返回）
    syncLyrics(position);
}

// ===== 进度条拖动/点击跳转 =====
function _getSeekPosition(event) {
    const bar = document.getElementById('playerProgressBar');
    const rect = bar.getBoundingClientRect();
    const x = event.clientX - rect.left;
    const pct = Math.max(0, Math.min(1, x / rect.width));
    return Math.floor(pct * currentDuration);
}

function seekProgress(event) {
    const seconds = _getSeekPosition(event);
    seekTo(seconds);
}

let _seekDebounceTimer = null;
function seekTo(seconds) {
    // seek 边界 clamp：position 必须落在 [0, duration]，duration 未知(NaN/0/负)按 0 处理，
    // 防止 NaN/负数/超大值下发给后端或播放器
    seconds = Math.max(0, Math.min(Number(seconds) || 0, currentDuration > 0 ? currentDuration : 0));
    // 立即更新本地UI，让用户即时看到进度变化
    localPosition = seconds;
    updateProgress(seconds, currentDuration);
    // P1-8: 本机播放时直接 seek 浏览器音频
    if (localPlaybackEnabled && localAudio) {
        try { localAudio.currentTime = seconds; } catch (e) { /* 忽略 */ }
        return;
    }
    // 去抖300ms请求API，防止拖动/快速点击时疯狂请求
    if (_seekDebounceTimer) clearTimeout(_seekDebounceTimer);
    _seekDebounceTimer = setTimeout(async () => {
        _seekDebounceTimer = null;
        const r = await api('/api/player/seek', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({position: seconds})
        });
        if (r.code === 0) {
            // 立即更新进度显示，重置本地计时
            localPosition = seconds;
            updateProgress(seconds, currentDuration);
        }
    }, 300);
}

function startSeekDrag(event) {
    event.preventDefault();
    isDragging = true;
    // 立即跳转（更新UI + 去抖请求API）
    seekProgress(event);

    // 安全释放：鼠标移出窗口等情况下 mouseup 可能丢失
    const safetyTimer = setTimeout(() => {
        isDragging = false;
        document.removeEventListener('mousemove', onMove);
        document.removeEventListener('mouseup', onUp);
    }, 5000);

    const onMove = (e) => {
        // 拖动时只更新本地UI，不调用seekTo（避免疯狂请求API）
        const seconds = _getSeekPosition(e);
        localPosition = seconds;
        updateProgress(seconds, currentDuration);
    };
    const onUp = (e) => {
        isDragging = false;
        clearTimeout(safetyTimer);
        document.removeEventListener('mousemove', onMove);
        document.removeEventListener('mouseup', onUp);
        // 释放时才发一次seekTo请求
        seekTo(_getSeekPosition(e));
    };
    document.addEventListener('mousemove', onMove);
    document.addEventListener('mouseup', onUp);
}

// ===== 音量控制 =====
let _volumeDebounceTimer = null;
function playerSetVolume(vol) {
    const value = Math.min(Math.max(parseInt(vol) || 0, 0), 100);
    // R6-07(优化): 本机播放时音量直接作用在 audio.volume，并回写状态
    if (localPlaybackEnabled && localAudio) {
        localAudio.volume = value / 100;
        localStorage.setItem('musicnest_localVolume', String(value));
        _reportLocalState({volume: value});
        return;
    }
    if (_volumeDebounceTimer) clearTimeout(_volumeDebounceTimer);
    _volumeDebounceTimer = setTimeout(async () => {
        _volumeDebounceTimer = null;
        await api('/api/player/volume', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({volume: value})
        });
    }, 200);
}

// 播放控制类按钮防抖（500ms内忽略重复点击，避免并发请求）
let _playerActionLock = false;
function _lockPlayerAction() {
    if (_playerActionLock) return false;
    _playerActionLock = true;
    setTimeout(() => { _playerActionLock = false; }, 500);
    return true;
}

// ===== P1-8: 本机播放（浏览器出声，不占用音箱）=====
let localAudio = null;
let localPlaybackEnabled = localStorage.getItem('musicnest_localPlayback') === '1';

function _ensureLocalAudio() {
    if (localAudio) return localAudio;
    localAudio = new Audio();
    // R6-07(优化): 本机音量与播放器音量条联动，刷新后保持
    const savedVol = parseInt(localStorage.getItem('musicnest_localVolume') || '100', 10);
    localAudio.volume = Math.min(Math.max(isNaN(savedVol) ? 100 : savedVol, 0), 100) / 100;
    localAudio.addEventListener('timeupdate', () => {
        if (!localPlaybackEnabled) return;
        const dur = isFinite(localAudio.duration) ? localAudio.duration : currentDuration;
        localPosition = localAudio.currentTime;
        currentDuration = dur;
        apiStarted = true;
        // R4-06: 传整秒，避免进度显示小数
        updateProgress(Math.floor(localAudio.currentTime), Math.floor(dur));
    });
    localAudio.addEventListener('ended', () => {
        if (localPlaybackEnabled) playerNext();
    });
    localAudio.addEventListener('error', () => {
        showToast('本机播放失败（该格式浏览器不支持，可尝试下载 MP3）', 'danger');
    });
    return localAudio;
}

// R6-06: 本机播放状态回写后端（current_index/is_playing/volume），
// 让 /api/player/state 轮询不再把封面与高亮清空，语音"什么歌"也能对上。
function _reportLocalState(extra) {
    if (!localPlaybackEnabled) return;
    const payload = Object.assign({
        is_playing: localAudio ? !localAudio.paused : true,
    }, extra || {});
    if (payload.song_index === undefined && currentLibraryIdx !== null && currentLibraryIdx !== undefined) {
        payload.song_index = currentLibraryIdx;
    }
    if (payload.song_index === undefined && payload.volume === undefined) return;
    api('/api/player/local-state', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(payload),
    }).catch(() => { /* 本机播放不依赖后端，失败忽略 */ });
}

function updateLocalPlayButton() {
    ['localPlayBtn', 'localPlayBtnM'].forEach(id => {
        const btn = document.getElementById(id);
        if (!btn) return;
        btn.style.color = localPlaybackEnabled ? 'var(--accent)' : '#9ca3b0';
        btn.title = localPlaybackEnabled ? '本机播放中（点击关闭）' : '本机播放（浏览器出声）';
    });
}

// ===== R3-25: Media Session（本机播放时上报元数据与媒体键）=====
let _mediaSessionBound = false;

function _bindMediaSessionHandlers() {
    if (!('mediaSession' in navigator) || _mediaSessionBound) return;
    _mediaSessionBound = true;
    const set = (action, fn) => {
        try { navigator.mediaSession.setActionHandler(action, fn); } catch (e) { /* 浏览器不支持该 action */ }
    };
    set('play', () => { if (localAudio) localAudio.play().catch(() => {}); });
    set('pause', () => { if (localAudio) localAudio.pause(); });
    set('previoustrack', () => { playerPrev(); });
    set('nexttrack', () => { playerNext(); });
}

function _updateMediaSession(idx) {
    if (!('mediaSession' in navigator)) return;
    const song = (songsCache || []).find(s => s._idx === idx) || currentSongObj || null;
    const title = (song && (song.display_title || song.title)) || 'MusicNest';
    const artist = (song && (song.display_artist || song.artist)) || '';
    const artworkSrc = (song && song.cover_url) ? song.cover_url : ('/api/music/cover/' + idx);
    try {
        if (typeof MediaMetadata !== 'undefined') {
            navigator.mediaSession.metadata = new MediaMetadata({
                title: title,
                artist: artist,
                album: (song && song.album) || '',
                artwork: [{src: artworkSrc, sizes: '512x512', type: 'image/png'}]
            });
        }
    } catch (e) { /* 忽略 */ }
    _bindMediaSessionHandlers();
}

function _playLocalIndex(idx, startAt) {
    if (idx === null || idx === undefined) return;
    const audio = _ensureLocalAudio();
    audio.src = '/api/music/play/' + idx + '?transcode=1';
    audio.currentTime = startAt || 0;
    _updateMediaSession(idx);
    audio.play().then(() => {
        showToast('本机播放中');
        if ('mediaSession' in navigator) navigator.mediaSession.playbackState = 'playing';
    }).catch(() => {
        showToast('本机播放被浏览器拦截，请再点一次', 'danger');
    });
}

async function toggleLocalPlayback() {
    localPlaybackEnabled = !localPlaybackEnabled;
    localStorage.setItem('musicnest_localPlayback', localPlaybackEnabled ? '1' : '0');
    updateLocalPlayButton();
    if (!localPlaybackEnabled) {
        if (localAudio) localAudio.pause();
        // R6-06/R6-05: 关闭本机播放时同步"暂停"状态并切回设备模式
        api('/api/player/local-state', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({is_playing: false, source: 'device'}),
        }).catch(() => {});
        showToast('已关闭本机播放');
        return;
    }
    // 静音音箱，避免双声道
    try { await api('/api/player/pause', {method: 'POST'}); } catch (e) { /* 忽略 */ }
    if (currentLibraryIdx === null || currentLibraryIdx === undefined) {
        showToast('没有正在播放的歌曲', 'danger');
        return;
    }
    _playLocalIndex(currentLibraryIdx, localPosition || 0);
    _reportLocalState({is_playing: true});
}

async function _localMoveAfterServer(r, action) {
    if (localPlaybackEnabled) {
        try { await api('/api/player/pause', {method: 'POST'}); } catch (e) { /* 忽略 */ }
        const song = r.data && r.data.song;
        let idx = song && song._idx;
        if ((idx === undefined || idx === null) && song && song.filepath) {
            const m = songsCache.find(x => x.filepath === song.filepath);
            if (m) idx = m._idx;
        }
        _playLocalIndex(idx, 0);
    }
}

// O4: 本机播放的队列切歌（不依赖后端/设备）
async function _localStep(dir) {
    const list = (window._currentPlaylist || []).length ? window._currentPlaylist : filteredCache;
    if (!list || !list.length) return;
    let i = currentPlaylistIndex;
    if (i === null || i === undefined || i < 0 || i >= list.length) {
        i = list.findIndex(s => s._idx === currentLibraryIdx);
    }
    if (i < 0) i = 0;
    let next = i + dir;
    const mode = window._playerMode || 'list_loop';
    if (mode === 'single_loop' || mode === 'single') next = i;  // 单曲/单曲循环
    else if (next < 0) next = list.length - 1;
    else if (next >= list.length) next = 0;  // list_loop/仅列表播放都按循环处理
    const song = list[next];
    if (!song) return;
    currentPlaylistIndex = next;
    currentLibraryIdx = song._idx;
    currentSongObj = song;
    highlightCurrentSong();
    updatePlayerUI({
        song: song,
        current_index: song._idx,
        playlist_length: list.length,
        is_playing: true,
        duration: song.duration || 0,
        stale: false,
    });
    _playLocalIndex(song._idx, 0);
    _reportLocalState({song_index: song._idx, is_playing: true});
}

async function playerToggle() {
    if (localPlaybackEnabled && localAudio) {
        if (localAudio.paused) {
            localAudio.play().catch(() => {});
            document.getElementById('playerPlayIcon').className = 'bi bi-pause-fill';
            if ('mediaSession' in navigator) navigator.mediaSession.playbackState = 'playing';
            _reportLocalState({is_playing: true});
        } else {
            localAudio.pause();
            document.getElementById('playerPlayIcon').className = 'bi bi-play-fill';
            if ('mediaSession' in navigator) navigator.mediaSession.playbackState = 'paused';
            _reportLocalState({is_playing: false});
        }
        return;
    }
    if (!_lockPlayerAction()) return;
    const r = await api('/api/player/toggle_play', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({})
    });
    if (r.code === 0 && r.data) {
        updatePlayerUI(r.data);
    } else {
        showToast('操作失败: ' + (r.msg || '未知错误'), 'danger');
    }
}

async function playerNext() {
    // O4: 本机播放时切歌只走浏览器队列，不要求设备在线
    if (localPlaybackEnabled) return _localStep(1);
    if (!_lockPlayerAction()) return;
    const r = await api('/api/player/next', { method: 'POST' });
    if (r.code === 0 && r.data) {
        updatePlayerUI(r.data);
        await _localMoveAfterServer(r, 'next');
        if (r.msg) {
            console.log(r.msg);
        }
    } else {
        showToast('操作失败: ' + (r.msg || '未知错误'), 'danger');
    }
}

async function playerPrev() {
    // O4: 本机播放时切歌只走浏览器队列
    if (localPlaybackEnabled) return _localStep(-1);
    if (!_lockPlayerAction()) return;
    const r = await api('/api/player/prev', { method: 'POST' });
    if (r.code === 0 && r.data) {
        updatePlayerUI(r.data);
        await _localMoveAfterServer(r, 'prev');
    } else {
        showToast('操作失败: ' + (r.msg || '未知错误'), 'danger');
    }
}

async function playerCycleMode() {
    if (!_lockPlayerAction()) return;
    const r = await api('/api/player/mode', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({mode: 'cycle'})
    });
    if (r.code === 0 && r.data) {
        updatePlayerUI(r.data);
    }
}

function togglePlaylist() {
    const panel = document.getElementById('playlistPanel');
    closeMobilePlayerMore();
    if (panel.classList.contains('d-none')) {
        panel.classList.remove('d-none');
        refreshPlaylistPanel();
    } else {
        panel.classList.add('d-none');
    }
}

async function refreshPlaylistPanel() {
    const state = await fetchPlayerState();
    // Q-5: 5s 轮询只带 current_index 附近的窗口；面板展开时按需拉一次完整队列并覆盖渲染
    try {
        const plR = await api('/api/player/playlist');
        if (plR.code === 0 && plR.data) {
            renderPlaylistPanelFromState({
                playlist: plR.data.playlist || [],
                playlist_length: plR.data.playlist_length || 0,
                playlist_offset: 0,
                current_index: plR.data.current_index
            });
            // R5-10: 记录"面板已展示完整队列"的长度，后续 state 轮询不再用窗口覆盖
            window._playlistPanelFullLength = plR.data.playlist_length || 0;
            return;
        }
    } catch (e) { /* 拉取失败时回退到轮询窗口 */ }
    if (!state) {
        document.getElementById('playlistItems').innerHTML =
            '<li class="text-muted px-3 py-2">暂无播放列表</li>';
        return;
    }
    window._playlistPanelFullLength = undefined;
    renderPlaylistPanelFromState(state);
}

function _highlightPlaylistPanelRow(currentIndex) {
    const box = document.getElementById('playlistItems');
    if (!box) return;
    box.querySelectorAll('li[data-index]').forEach(li => {
        li.classList.toggle('current', String(li.dataset.index) === String(currentIndex));
    });
}

async function playlistPlaySong(index) {
    // 使用缓存的当前播放列表（由 refreshPlaylistPanel 写入），统一走 playSongByList
    const songs = window._currentPlaylist || [];
    const i = parseInt(index);
    if (isNaN(i) || i < 0) return;
    // Q-5: 队列面板点击播放只按全局索引切歌，不能用窗口化数组替换整个队列
    await playSongByList(songs, i, false);
    refreshPlaylistPanel();
}

// ===== 版本号（从后端动态获取）=====
async function refreshVersion() {
    try {
        const r = await api('/api/config');
        if (r.data && r.data.version) {
            document.getElementById('appVersion').textContent = 'v' + r.data.version;
        }
    } catch(e) { /* 静默忽略 */ }
}

// ===== 设置 =====
let neteaseCookieConfigured = false;

// ===== R6-A9: 音源状态与插件启停（search_sources） =====
async function loadSearchSources() {
    const box = document.getElementById('cfgSearchSources');
    if (!box) return;
    const r = await api('/api/search/plugins');
    if (r.code !== 0 || !r.data) {
        box.textContent = '音源信息加载失败（可稍后刷新）';
        return;
    }
    const d = r.data;
    const configured = Array.isArray(d.search_sources) ? d.search_sources : [];
    const plugins = d.available_plugins || [];
    const stateText = {ok: '可用', stale: '未验证', failed: '不可用', unknown: '未知'};
    let html = '';
    (d.providers || []).forEach(p => {
        const st = (p.health && p.health.state) || 'unknown';
        const cls = st === 'ok' ? 'text-success' : (st === 'failed' ? 'text-danger' : 'text-muted');
        const color = p.color || 'secondary';
        const badgeCls = 'bg-' + color + ((color === 'warning' || color === 'info') ? ' text-dark' : '');
        html += '<div class="d-flex align-items-center flex-wrap gap-2 mb-1">'
            + '<span class="badge ' + badgeCls + '">' + escHtml(p.label || p.name) + '</span>'
            + '<span class="' + cls + '">' + (stateText[st] || st) + '</span>'
            + '<span class="text-muted">' + (p.kind === 'builtin' ? '内置' : ('插件' + (p.source ? ' · ' + escHtml(p.source) : ''))) + '</span>'
            + (p.enabled === false ? '<span class="text-warning">已停用</span>' : '')
            + '</div>';
    });
    if (plugins.length) {
        html += '<div class="mt-2 text-muted">插件音源（app/search/plugins/）</div><div class="d-flex flex-wrap gap-3">';
        plugins.forEach(name => {
            const checked = !configured.length || configured.indexOf(name) >= 0;
            html += '<label class="form-check form-check-inline mb-0">'
                + '<input class="form-check-input cfg-plugin-source" type="checkbox" value="' + escAttr(name) + '"'
                + (checked ? ' checked' : '') + ' onchange="MN.onConfigFieldChanged()">'
                + '<span class="form-check-label">' + escHtml(name) + '</span></label>';
        });
        html += '</div><div class="mt-1">不勾选任何插件=自动启用全部；全部取消=只保留内置音源。</div>';
    } else {
        html += '<div class="mt-2">插件目录为空（放入 .py 文件后刷新设置页即可发现）</div>';
    }
    box.innerHTML = html;
}

async function loadConfig() {
    const r = await api('/api/config');
    if (r.data) {
        document.getElementById('cfgServerHost').value = r.data.server_host || '';
        document.getElementById('cfgMusicPath').value = r.data.music_path || '/music';
        _musicRootCache = (r.data.music_path || '').replace(/\/+$/, '');
        document.getElementById('cfgPollInterval').value = r.data.poll_interval ?? 0.5;
        document.getElementById('cfgAutoScanInterval').value = r.data.auto_scan_interval || 0;
        document.getElementById('cfgMonitorEnabled').checked = r.data.conversation_monitor_enabled || false;
        document.getElementById('cfgVoiceEnabled').checked = r.data.voice_engine_enabled !== false;
        document.getElementById('cfgDebugLogging').checked = r.data.debug_logging !== false;
        document.getElementById('cfgOnlineOnlyVoice').checked = !!r.data.online_only_voice;
        // S-2: Cookie 不回显明文，仅提示"已配置"，输入框留空保存不会清空
        neteaseCookieConfigured = !!r.data.netease_cookie_set;
        document.getElementById('cfgNeteaseCookie').value = '';
        const cookieHint = document.getElementById('cookieSetHint');
        if (cookieHint) cookieHint.classList.toggle('d-none', !neteaseCookieConfigured);
        document.getElementById('cfgFlacPriority').checked = (r.data.download || {}).flac_priority !== false;
        document.getElementById('cfgMaxConcurrent').value = (r.data.download || {}).max_concurrent ?? 2;
        document.getElementById('cfgNamingPreset').value = (r.data.download || {}).naming_preset || 'artist_album_title';
        document.getElementById('cfgMediaWatcher').checked = r.data.media_watcher_enabled !== false;
        document.getElementById('cfgMediaWatcherInterval').value = r.data.media_watcher_interval ?? 1.5;
        document.getElementById('cfgVoiceFeedback').checked = !!r.data.voice_feedback_enabled;
        document.getElementById('cfgNativeGuardMode').value = r.data.native_guard_mode || 'enforce';
        document.getElementById('cfgTtsDuck').checked = !!r.data.tts_duck_enabled;
        document.getElementById('cfgTtsDuckVolume').value = r.data.tts_duck_volume ?? 15;
        document.getElementById('cfgAggregateSearch').checked = r.data.aggregate_search_enabled !== false;
        document.getElementById('cfgOnlineLyrics').checked = r.data.online_lyrics_enabled === true;
        document.getElementById('cfgNeteaseEnabled').checked = (r.data.netease || {}).enabled !== false;
        document.getElementById('cfgWebhookEnabled').checked = r.data.webhook_enabled === true;
        document.getElementById('cfgWebhookUrl').value = r.data.webhook_url || '';
        // R6-C4: 事件 → 音箱 TTS 播报
        document.getElementById('cfgEventTtsEnabled').checked = !!r.data.event_tts_enabled;
        document.getElementById('cfgEventTtsEvents').value = (r.data.event_tts_events || []).join(',');
        document.getElementById('cfgEventTtsMinPriority').value = r.data.event_tts_min_priority || 'normal';
        document.getElementById('cfgEventTtsQuietHours').value = r.data.event_tts_quiet_hours || '';
        document.getElementById('cfgEventTtsTargetDevice').value = r.data.event_tts_target_device || '';
        document.getElementById('cfgEventTtsCooldown').value = r.data.event_tts_cooldown ?? 20;
        document.getElementById('cfgEventTtsSkipPlaying').checked = r.data.event_tts_skip_when_playing !== false;
        refreshEvents();
        loadSearchSources();
        document.getElementById('cfgAutoMusicApi').checked = r.data.auto_music_api !== false;
        document.getElementById('cfgPlaylistSyncInterval').value = r.data.playlist_sync_interval ?? 600;
        document.getElementById('cfgLogLines').value = r.data.log_lines ?? 200;
        document.getElementById('cookieStatusText').textContent = neteaseCookieConfigured ? '已配置（不回显）' : '未配置';
    }
    takeConfigSnapshot();
    checkConfigChanged();
}

async function saveConfig() {
    const cookieInput = document.getElementById('cfgNeteaseCookie').value.trim();
    const data = {
        server_host: document.getElementById('cfgServerHost').value.trim(),
        music_path: document.getElementById('cfgMusicPath').value.trim(),
        poll_interval: parseFloat(document.getElementById('cfgPollInterval').value) || 0.5,
        auto_scan_interval: parseInt(document.getElementById('cfgAutoScanInterval').value) || 0,
        conversation_monitor_enabled: document.getElementById('cfgMonitorEnabled').checked,
        voice_engine_enabled: document.getElementById('cfgVoiceEnabled').checked,
        debug_logging: document.getElementById('cfgDebugLogging').checked,
        online_only_voice: document.getElementById('cfgOnlineOnlyVoice').checked,
        media_watcher_enabled: document.getElementById('cfgMediaWatcher').checked,
        media_watcher_interval: parseFloat(document.getElementById('cfgMediaWatcherInterval').value) || 1.5,
        voice_feedback_enabled: document.getElementById('cfgVoiceFeedback').checked,
        native_guard_mode: document.getElementById('cfgNativeGuardMode').value,
        tts_duck_enabled: document.getElementById('cfgTtsDuck').checked,
        tts_duck_volume: parseInt(document.getElementById('cfgTtsDuckVolume').value) || 0,
        aggregate_search_enabled: document.getElementById('cfgAggregateSearch').checked,
        online_lyrics_enabled: document.getElementById('cfgOnlineLyrics').checked,
        webhook_enabled: document.getElementById('cfgWebhookEnabled').checked,
        webhook_url: document.getElementById('cfgWebhookUrl').value.trim(),
        // R6-C4: 事件播报配置
        event_tts_enabled: document.getElementById('cfgEventTtsEnabled').checked,
        event_tts_events: _splitCsv(document.getElementById('cfgEventTtsEvents').value),
        event_tts_min_priority: document.getElementById('cfgEventTtsMinPriority').value,
        event_tts_quiet_hours: document.getElementById('cfgEventTtsQuietHours').value.trim(),
        event_tts_target_device: document.getElementById('cfgEventTtsTargetDevice').value.trim(),
        event_tts_cooldown: parseInt(document.getElementById('cfgEventTtsCooldown').value) || 0,
        event_tts_skip_when_playing: document.getElementById('cfgEventTtsSkipPlaying').checked,
        auto_music_api: document.getElementById('cfgAutoMusicApi').checked,
        playlist_sync_interval: parseInt(document.getElementById('cfgPlaylistSyncInterval').value) || 600,
        log_lines: parseInt(document.getElementById('cfgLogLines').value) || 200,
        download: {
            flac_priority: document.getElementById('cfgFlacPriority').checked,
            max_concurrent: parseInt(document.getElementById('cfgMaxConcurrent').value) || 2,
            naming_preset: document.getElementById('cfgNamingPreset').value,
        },
    };
    // S-2: 只有用户真正输入了新 Cookie 才提交，避免空值覆盖已存凭据
    data.netease = {enabled: document.getElementById('cfgNeteaseEnabled').checked};
    if (cookieInput) {
        data.netease.cookie = cookieInput;
    }
    // R6-A9: 插件音源启停——全勾选提交 []（自动启用全部，后续新增插件也生效），
    // 全不勾选提交内置音源名（只保留内置音源），其余提交明确列表
    const pluginBoxes = Array.from(document.querySelectorAll('.cfg-plugin-source'));
    if (pluginBoxes.length) {
        const checked = pluginBoxes.filter(b => b.checked).map(b => b.value);
        if (!checked.length) {
            data.search_sources = ['kuwo', 'netease'];
        } else if (checked.length === pluginBoxes.length) {
            data.search_sources = [];
        } else {
            data.search_sources = checked;
        }
    }

    // R4-10: 危险配置二次确认（目录/轮询间隔变更影响索引与监控频率）
    const curFields = _configFields();
    const danger = [];
    if (configSnapshot.cfgMusicPath !== undefined && configSnapshot.cfgMusicPath !== curFields.cfgMusicPath) {
        danger.push('音乐目录：保存后会清空索引并重新扫描，扫描期间曲库可能暂时为空');
    }
    if (configSnapshot.cfgPollInterval !== undefined && configSnapshot.cfgPollInterval !== curFields.cfgPollInterval) {
        danger.push('对话轮询间隔：过小会增加音箱/路由负载，保存后监控会重启');
    }
    if (configSnapshot.cfgMediaWatcherInterval !== undefined && configSnapshot.cfgMediaWatcherInterval !== curFields.cfgMediaWatcherInterval) {
        danger.push('轨道2 轮询间隔：保存后拦截监控会重启');
    }
    if (danger.length) {
        const ok = confirm('以下设置影响较大，确定保存吗？\n\n- ' + danger.join('\n- '));
        if (!ok) {
            showToast('已取消保存');
            return;
        }
    }
    const musicPathChanged = configSnapshot.cfgMusicPath !== undefined &&
        configSnapshot.cfgMusicPath !== curFields.cfgMusicPath;

    const r = await api('/api/config', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(data)
    });
    if (r.code !== 0) {
        showToast('保存失败: ' + (r.msg || '未知错误'), 'danger');
        return;
    }
    // 保存成功后重新加载（同步脱敏状态与规范化后的值）
    await loadConfig();
    if (musicPathChanged) {
        // R4-10: 目录变更后展示重建进度，让用户知道曲库为什么暂时变空
        showToast('音乐目录已更新，正在重建索引...');
        startScanPolling();
        setTimeout(() => loadSongList(), 1500);
    }
    const el = document.getElementById('configSavedMsg');
    el.style.display = '';
    setTimeout(() => el.style.display = 'none', 2000);
}

// ===== 配置变更追踪 =====
let configSnapshot = {};

function _configFields() {
    const ids = [
        'cfgServerHost', 'cfgMusicPath', 'cfgPollInterval', 'cfgAutoScanInterval',
        'cfgMonitorEnabled', 'cfgVoiceEnabled', 'cfgDebugLogging', 'cfgOnlineOnlyVoice',
        'cfgNeteaseCookie', 'cfgFlacPriority', 'cfgMaxConcurrent', 'cfgNamingPreset', 'cfgMediaWatcher',
        'cfgMediaWatcherInterval', 'cfgVoiceFeedback', 'cfgAggregateSearch',
        'cfgAutoMusicApi', 'cfgPlaylistSyncInterval', 'cfgLogLines',
        'cfgNativeGuardMode', 'cfgTtsDuck', 'cfgTtsDuckVolume', 'cfgOnlineLyrics',
        'cfgWebhookEnabled', 'cfgWebhookUrl', 'cfgNeteaseEnabled',
        'cfgEventTtsEnabled', 'cfgEventTtsEvents', 'cfgEventTtsMinPriority',
        'cfgEventTtsQuietHours', 'cfgEventTtsTargetDevice', 'cfgEventTtsCooldown',
        'cfgEventTtsSkipPlaying',
    ];
    const out = {};
    for (const id of ids) {
        const el = document.getElementById(id);
        if (!el) continue;
        out[id] = (el.type === 'checkbox') ? el.checked : el.value;
    }
    // R6-A9: 插件音源勾选状态纳入"未保存修改"检测
    const pluginBoxes = Array.from(document.querySelectorAll('.cfg-plugin-source'));
    if (pluginBoxes.length) {
        out.cfgSearchSources = pluginBoxes.filter(b => b.checked).map(b => b.value).join(',');
    }
    return out;
}

function takeConfigSnapshot() {
    configSnapshot = _configFields();
}

function onConfigFieldChanged() {
    checkConfigChanged();
}

// R3-09: 是否存在未保存的配置改动（离开设置页时用于 confirm）
function hasUnsaveConfigChanges() {
    const cur = _configFields();
    for (const k in cur) {
        if (cur[k] !== configSnapshot[k]) return true;
    }
    return false;
}

function checkConfigChanged() {
    const changed = hasUnsaveConfigChanges();
    const btn = document.getElementById('btnSaveConfig');
    if (btn) btn.disabled = !changed;
    const dirty = document.getElementById('configDirtyHint');
    if (dirty) dirty.style.display = changed ? '' : 'none';
}

// ===== R3-18: Server Host 自动检测 / 连通测试 =====
async function detectServerHost() {
    const btn = document.getElementById('btnDetectHost');
    if (btn) { btn.disabled = true; btn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span>检测中'; }
    const r = await api('/api/config/server_host/detect');
    if (btn) { btn.disabled = false; btn.innerHTML = '<i class="bi bi-magic"></i> 自动检测'; }
    if (r.code === 0 && r.data && r.data.server_host) {
        const input = document.getElementById('cfgServerHost');
        if (input) input.value = r.data.server_host;
        onConfigFieldChanged();
        showToast('检测到 ' + r.data.server_host + '，请确认后保存');
    } else {
        showToast(r.msg || '未检测到可用的局域网地址，请手动填写', 'danger');
    }
}

async function testServerHost() {
    const input = document.getElementById('cfgServerHost');
    let val = ((input && input.value) || '').trim().replace(/\/+$/, '');
    if (!val) { showToast('请先填写 Server Host', 'danger'); return; }
    const btn = document.getElementById('btnTestHost');
    if (btn) { btn.disabled = true; btn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span>测试中'; }
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), 3000);
    try {
        const resp = await fetch(val + '/api/status', {signal: ctrl.signal});
        clearTimeout(timer);
        if (resp.ok) showToast('连通正常：' + val);
        else showToast('请求返回 HTTP ' + resp.status + '：' + val, 'danger');
    } catch (e) {
        clearTimeout(timer);
        showToast('无法连接 ' + val + '（3 秒超时）', 'danger');
    } finally {
        if (btn) { btn.disabled = false; btn.innerHTML = '<i class="bi bi-plug"></i> 测试连通'; }
    }
}

// ===== P2-8: 配置导入导出 / 日志 / 更新检查 =====
async function exportConfig() {
    try {
        const resp = await fetch('/api/config/export');
        if (!resp.ok) throw new Error('HTTP ' + resp.status);
        const blob = await resp.blob();
        const a = document.createElement('a');
        a.href = URL.createObjectURL(blob);
        a.download = 'musicnest-config.yaml';
        a.click();
        setTimeout(() => URL.revokeObjectURL(a.href), 2000);
    } catch (e) {
        showToast('导出失败: ' + e.message, 'danger');
    }
}

function importConfig(input) {
    const file = input.files && input.files[0];
    if (!file) return;
    const reader = new FileReader();
    reader.onload = async () => {
        if (!confirm('导入配置会覆盖当前可导入项（凭据与歌单保持不变），确认继续？')) {
            input.value = '';
            return;
        }
        const r = await api('/api/config/import', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({yaml: String(reader.result || '')})
        });
        if (r.code === 0) {
            await loadConfig();
            showToast('配置已导入');
        } else {
            showToast('导入失败: ' + (r.msg || '未知错误'), 'danger');
        }
        input.value = '';
    };
    reader.readAsText(file);
}

// ===== R6-B6: 全量备份 / 恢复（配置 + DB + 歌单） =====
async function exportBackup() {
    try {
        const resp = await fetch('/api/backup/export');
        if (!resp.ok) throw new Error('HTTP ' + resp.status);
        const blob = await resp.blob();
        const a = document.createElement('a');
        a.href = URL.createObjectURL(blob);
        const cd = resp.headers.get('Content-Disposition') || '';
        const m = /filename="?([^";]+)"?/.exec(cd);
        a.download = m ? m[1] : 'musicnest-backup.zip';
        a.click();
        setTimeout(() => URL.revokeObjectURL(a.href), 2000);
        showToast('备份已导出（含凭据，请妥善保管）');
    } catch (e) {
        showToast('导出备份失败: ' + e.message, 'danger');
    }
}

function _readFileAsBase64(file) {
    return new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => {
            const result = String(reader.result || '');
            const idx = result.indexOf(',');
            resolve(idx >= 0 ? result.slice(idx + 1) : result);
        };
        reader.onerror = () => reject(reader.error || new Error('读取文件失败'));
        reader.readAsDataURL(file);
    });
}

async function importBackup(input) {
    const file = input.files && input.files[0];
    if (!file) return;
    if (!confirm('恢复备份会覆盖当前配置/下载记录/歌单，并先自动备份当前状态。确认继续？')) {
        input.value = '';
        return;
    }
    if (file.size > 200 * 1024 * 1024) {
        showToast('备份文件过大（上限 200MB）', 'danger');
        input.value = '';
        return;
    }
    showToast('正在恢复备份，请勿关闭页面...');
    try {
        const data = await _readFileAsBase64(file);
        const r = await api('/api/backup/import', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({data: data}),
            timeout: 120000
        });
        if (r.code !== 0) {
            showToast('恢复失败: ' + (r.msg || '未知错误'), 'danger');
        } else {
            const d = r.data || {};
            const warn = (d.warnings || []).length ? '（' + d.warnings.join('；') + '）' : '';
            showToast('恢复完成，建议重启服务' + warn);
            await loadConfig();
            await loadAlarms();
        }
    } catch (e) {
        showToast('恢复失败: ' + e.message, 'danger');
    } finally {
        input.value = '';
    }
}

async function showLogs() {
    const lines = parseInt(document.getElementById('cfgLogLines').value) || 200;
    const el = document.getElementById('logViewer');
    el.classList.remove('d-none');
    el.textContent = '加载中...';
    const r = await api('/api/logs?lines=' + lines);
    const data = r.data || {};
    el.textContent = (data.lines || []).join('\n') || ('暂无日志（' + (data.path || '/data/debug.log') + '）');
    el.scrollTop = el.scrollHeight;
}

async function checkUpdate() {
    const statusEl = document.getElementById('opsStatusText');
    statusEl.textContent = '检查中...';
    const r = await api('/api/update/check');
    const d = r.data || {};
    if (!d.latest) {
        statusEl.textContent = '当前 v' + (d.current || '?') + '，无法获取最新版本（可检查网络）';
    } else if (d.update_available) {
        statusEl.innerHTML = '发现新版本 v' + escHtml(d.latest) +
            ' <a href="' + escAttr(d.url) + '" target="_blank" class="text-accent">查看</a>';
    } else {
        statusEl.textContent = '已是最新版本 v' + d.current;
    }
}

// ===== 密码登录 =====
function showPasswordLogin() {
    document.getElementById('pwdLoginForm').style.display = '';
    document.getElementById('qrArea').style.display = 'none';
    if (qrPollTimer) { clearInterval(qrPollTimer); qrPollTimer = null; }
    qrPollData = null;
}

function hidePasswordLogin() {
    document.getElementById('pwdLoginForm').style.display = 'none';
    document.getElementById('pwdLoginMsg').style.display = 'none';
}

async function doPasswordLogin() {
    const username = document.getElementById('pwdUsername').value.trim();
    const password = document.getElementById('pwdPassword').value;
    if (!username || !password) {
        document.getElementById('pwdLoginMsg').textContent = '请输入账号和密码';
        document.getElementById('pwdLoginMsg').style.display = '';
        return;
    }
    const msgEl = document.getElementById('pwdLoginMsg');
    msgEl.textContent = '登录中...';
    msgEl.style.display = '';
    msgEl.className = 'text-info small mt-2 mb-0';

    const r = await api('/api/devices/auth', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({action: 'password_login', username, password})
    });

    if (r.code === 0) {
        msgEl.textContent = '登录成功！';
        msgEl.className = 'text-success small mt-2 mb-0';
        document.getElementById('pwdPassword').value = '';
        setTimeout(() => {
            hidePasswordLogin();
            checkAuthStatus();
        }, 1000);
    } else {
        msgEl.textContent = r.msg || '登录失败';
        msgEl.className = 'text-warning small mt-2 mb-0';
    }
}

// ===== 语音指令 CRUD =====
let vcEditKw = {}; // maps cmdId -> [keyword strings]
let voiceCmdsCache = [];  // R3-17: 最近一次拉取的指令，用于动态类型下拉与筛选

// R3-17: 已知类型的中文标签（含 play_favorite / play_recent）
// A4: 类型标签以 /api/voice/types 为准，这里只保留离线兜底
let VOICE_TYPE_LABELS = {
    play_song: '播放歌曲',
    play_playlist: '播放歌单',
    set_play_mode: '设置播放模式',
    set_volume: '设置音量',
    next: '下一首',
    previous: '上一首',
    stop: '停止播放',
    download_current: '下载当前歌曲',
    download: '下载指定歌曲',
    create_alarm: '设置闹钟',
    sleep_timer: '睡眠定时(正则)',
    sleep_timer_end_song: '播完这首歌停(正则)',
    sleep_timer_end_album: '播完专辑停(正则)',
    cancel_timer: '取消定时(正则)',
    query_current_song: '查询当前歌曲(正则)',
    seek_forward: '快进(正则)',
    seek_backward: '后退(正则)',
    seek_start: '回到开头(正则)',
    play_artist: '按歌手播放(正则)',
    play_album: '按专辑播放(正则)',
    play_style: '按年代/风格播放(正则)',
    play_favorite: '播放我喜欢的',
    play_recent: '播放最近播放',
};

// 由数据中实际出现的 type + 内置标签动态生成选项
function voiceTypeOptionsHtml(selected) {
    const types = Object.keys(VOICE_TYPE_LABELS);
    (voiceCmdsCache || []).forEach(c => {
        if (c && c.type && types.indexOf(c.type) === -1) types.push(c.type);
    });
    return types.map(t => {
        const label = VOICE_TYPE_LABELS[t] || t;
        const sel = (selected && selected === t) ? ' selected' : '';
        return '<option value="' + escAttr(t) + '"' + sel + '>' + escHtml(label) + '（' + escHtml(t) + '）</option>';
    }).join('');
}

function renderVcKwTags(key) {
    if (!vcEditKw[key]) vcEditKw[key] = [];
    const container = document.getElementById('vcKwTags_' + key);
    if (!container) return;
    container.innerHTML = vcEditKw[key].map((k, j) =>
        `<span class="badge me-1 mb-1" style="background:var(--accent);font-size:13px;cursor:default">${escHtml(k)}<button type="button" class="btn-close btn-close-white ms-1" style="font-size:0.6rem" data-vc-key="${escAttr(key)}" data-vc-kw-idx="${j}" onclick="MN.removeVoiceKw(this.dataset.vcKey, parseInt(this.dataset.vcKwIdx))"></button></span>`
    ).join('');
}

function addVoiceKw(key) {
    const input = document.getElementById('vcKwInput_' + key);
    if (!input) return;
    const val = input.value.trim();
    if (!val) return;
    if (!vcEditKw[key]) vcEditKw[key] = [];
    vcEditKw[key].push(val);
    input.value = '';
    renderVcKwTags(key);
}

function removeVoiceKw(key, kwIdx) {
    if (!vcEditKw[key]) return;
    vcEditKw[key].splice(kwIdx, 1);
    renderVcKwTags(key);
}

async function loadVoiceTypes() {
    // A4: 从后端注册表同步类型与标签（失败时沿用内置兜底）
    const r = await api('/api/voice/types');
    if (r.code !== 0 || !Array.isArray(r.data)) return;
    const merged = { ...VOICE_TYPE_LABELS };
    r.data.forEach(item => {
        if (item && item.type) merged[item.type] = item.label || item.type;
    });
    VOICE_TYPE_LABELS = merged;
}

async function loadVoiceCommands() {
    const r = await api('/api/voice/commands');
    voiceCmdsCache = r.data || [];
    _renderVoiceCmds();
    // A4/R4-12: 类型枚举与未命中列表
    try { await Promise.all([loadVoiceTypes(), refreshVoiceMisses()]); } catch (e) { /* 忽略 */ }
}

// R4-12: 试说（dry-run）+ 最近未命中
async function runVoiceTest() {
    const input = document.getElementById('voiceTestInput');
    const out = document.getElementById('voiceTestResult');
    const text = (input && input.value || '').trim();
    if (!text) { showToast('请输入要试说的文本', 'danger'); return; }
    const btn = document.getElementById('voiceTestBtn');
    if (btn) btn.disabled = true;
    const r = await api('/api/voice/test', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({text: text})
    });
    if (btn) btn.disabled = false;
    if (r.code !== 0) {
        out.innerHTML = '<span class="text-danger">' + escHtml(r.msg || '试说失败') + '</span>';
        return;
    }
    const d = r.data || {};
    if (!d.matched) {
        out.innerHTML = '<span class="text-warning"><i class="bi bi-x-circle"></i> 未命中：' + escHtml(text) + '</span>';
    } else {
        out.innerHTML = '<span class="text-success"><i class="bi bi-check-circle"></i> 命中</span> ' +
            '<code>' + escHtml(d.type) + '</code> · 关键词 <code>' + escHtml(d.keyword || '') + '</code>' +
            (d.argument ? ' · 参数 <code>' + escHtml(d.argument) + '</code>' : '') +
            (d.param ? ' · param <code>' + escHtml(d.param) + '</code>' : '') +
            ' · 匹配长度 ' + (d.score || 0) +
            // R5-16: 命中但参数不可执行时明确提示，避免"试说命中、真机不动"
            (d.executable === false
                ? '<div class="small text-warning mt-1"><i class="bi bi-exclamation-triangle"></i> ' +
                  escHtml(d.warning || '该说法命中但无法执行') + '</div>'
                : '');
    }
    await refreshVoiceMisses();
}

async function refreshVoiceMisses() {
    const el = document.getElementById('voiceMissList');
    if (!el) return;
    const r = await api('/api/voice/misses');
    const list = r.data || [];
    if (!list.length) {
        el.innerHTML = '<span class="text-muted">暂无未命中记录</span>';
        return;
    }
    el.innerHTML = list.map((m, i) =>
        '<div class="d-flex align-items-center justify-content-between gap-2 py-1" style="border-bottom:1px solid var(--border-color);">' +
            '<span class="text-truncate" style="max-width:70%;">' + escHtml(m.query) + '</span>' +
            '<button class="btn btn-sm btn-outline-accent py-0" onclick="MN.addVoiceMissKeyword(' + i + ')">加关键词</button>' +
        '</div>'
    ).join('');
    window._voiceMisses = list;
}

async function addVoiceMissKeyword(index) {
    const list = window._voiceMisses || [];
    const miss = list[index];
    if (!miss) return;
    const cmdsR = await api('/api/voice/commands');
    const cmds = cmdsR.data || [];
    const idx = cmds.findIndex(c => c.type === 'play_song');
    if (idx < 0) { showToast('未找到 play_song 类型指令，请先新增', 'danger'); return; }
    const kw = prompt('要添加到 play_song 的关键词', (miss.query || '').slice(0, 12));
    if (kw === null) return;
    const keyword = kw.trim();
    if (!keyword) { showToast('关键词不能为空', 'danger'); return; }
    const keywords = Array.from(new Set([...(cmds[idx].keywords || []), keyword]));
    const r = await api('/api/voice/commands/' + idx, {
        method: 'PUT',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({keywords: keywords})
    });
    if (r.code === 0) {
        showToast('已添加关键词：' + keyword);
        await loadVoiceCommands();
    } else {
        showToast('添加失败: ' + (r.msg || '未知错误'), 'danger');
    }
}

// R3-17: 关键词搜索 + 仅启用筛选
function filterVoiceCmds() {
    _renderVoiceCmds();
}

function _voiceCmdRowHtml(c, i) {
    const cmdId = c.id || c._id || i;
    return `
        <tr id="vcRow_${i}">
            <td>${i}</td>
            <td><code>${escHtml(c.type)}</code></td>
            <td>${(c.keywords || []).map(k => `<span class="badge bg-secondary me-1">${escHtml(k)}</span>`).join('')}</td>
            <td><small class="text-info">${escHtml(c.param || '-')}</small></td>
            <td><span class="badge ${c.enabled !== false ? 'badge-online' : 'badge-offline'}">${c.enabled !== false ? '启用' : '停用'}</span></td>
            <td>
                <button class="btn btn-sm btn-outline-accent" onclick="MN.editVoiceCmd(${i})" title="编辑"><i class="bi bi-pencil"></i></button>
                <button class="btn btn-sm btn-outline-accent" onclick="MN.deleteVoiceCmd(${i})" title="删除"><i class="bi bi-trash"></i></button>
            </td>
        </tr>
        <tr class="edit-row" id="editRow_${cmdId}" style="display:none"><td colspan="6">
            <div class="card-dark mb-0" style="margin:4px">
                <div class="card-body" style="padding:12px">
                <div class="mb-2" id="vcKwTags_${cmdId}"></div>
                <div class="row g-2 mb-2">
                    <div class="col-auto">
                        <label class="form-label small mb-0">类型</label>
                        <select class="form-select form-select-dark form-select-sm" id="vcType_${cmdId}" onchange="MN.setDefaultParam('${cmdId}')">
                            ${voiceTypeOptionsHtml(c.type)}
                        </select>
                    </div>
                    <div class="col-auto">
                        <label class="form-label small mb-0">新增关键词</label>
                        <div class="input-group input-group-sm">
                            <input type="text" class="form-control form-control-dark" id="vcKwInput_${cmdId}" placeholder="输入关键词" onkeydown="if(event.key==='Enter')MN.addVoiceKw('${cmdId}')">
                            <button class="btn btn-outline-accent" onclick="MN.addVoiceKw('${cmdId}')"><i class="bi bi-plus"></i></button>
                        </div>
                    </div>
                    <div class="col-auto">
                        <label class="form-label small mb-0">附加参数</label>
                        <input type="text" class="form-control form-control-dark form-control-sm" id="vcParam_${cmdId}" placeholder="如: random">
                    </div>
                </div>
                <div class="d-flex justify-content-between align-items-center">
                    <div class="form-check form-switch mb-0">
                        <input class="form-check-input" type="checkbox" role="switch" id="vcEnabled_${cmdId}">
                        <label class="form-check-label small" for="vcEnabled_${cmdId}">启用</label>
                    </div>
                    <div>
                        <button class="btn btn-accent btn-sm" onclick="MN.saveVoiceCmd(${i})"><i class="bi bi-check-lg"></i> 保存</button>
                        <button class="btn btn-sm btn-outline-secondary ms-1" onclick="MN.cancelEditVoiceCmd(${i})">取消</button>
                    </div>
                </div>
                </div>
            </div>
        </td></tr>`;
}

function _renderVoiceCmds() {
    const tb = document.getElementById('voiceCmdTableBody');
    if (!tb) return;
    const cmds = voiceCmdsCache || [];
    const kwEl = document.getElementById('voiceCmdSearch');
    const onlyEl = document.getElementById('voiceOnlyEnabled');
    const kw = ((kwEl && kwEl.value) || '').trim().toLowerCase();
    const onlyEnabled = !!(onlyEl && onlyEl.checked);
    if (!cmds.length) {
        tb.innerHTML = '<tr><td colspan="6" class="text-muted text-center">暂无指令，点击「新增指令」或「重置默认」</td></tr>';
        return;
    }
    const rows = [];
    cmds.forEach((c, i) => {
        if (onlyEnabled && c.enabled === false) return;
        if (kw) {
            const hay = [c.type || '', (c.keywords || []).join(' '), c.param || ''].join(' ').toLowerCase();
            if (!hay.includes(kw)) return;
        }
        rows.push(_voiceCmdRowHtml(c, i));
    });
    tb.innerHTML = rows.length
        ? rows.join('')
        : '<tr><td colspan="6" class="text-muted text-center">没有匹配的指令</td></tr>';
}

function showAddVoiceCmd() {
    // Hide all existing edit rows
    document.querySelectorAll('.edit-row').forEach(el => el.style.display = 'none');

    const key = '_new';
    let row = document.getElementById('editRow__new');
    if (!row) {
        row = document.createElement('tr');
        row.className = 'edit-row';
        row.id = 'editRow__new';
        row.innerHTML = `<td colspan="6">
            <div class="card-dark mb-0" style="margin:4px;border-color:var(--accent)">
                <div class="card-header" style="padding:8px 12px;font-size:13px">新增语音指令</div>
                <div class="card-body" style="padding:12px">
                <div class="mb-2" id="vcKwTags__new"></div>
                <div class="row g-2 mb-2">
                    <div class="col-auto">
                        <label class="form-label small mb-0">类型</label>
                        <select class="form-select form-select-dark form-select-sm" id="vcType__new" onchange="MN.setDefaultParam('_new')">
                            ${voiceTypeOptionsHtml('play_song')}
                        </select>
                    </div>
                    <div class="col-auto">
                        <label class="form-label small mb-0">新增关键词</label>
                        <div class="input-group input-group-sm">
                            <input type="text" class="form-control form-control-dark" id="vcKwInput__new" placeholder="输入关键词" onkeydown="if(event.key==='Enter')MN.addVoiceKw('_new')">
                            <button class="btn btn-outline-accent" onclick="MN.addVoiceKw('_new')"><i class="bi bi-plus"></i></button>
                        </div>
                    </div>
                    <div class="col-auto">
                        <label class="form-label small mb-0">附加参数</label>
                        <input type="text" class="form-control form-control-dark form-control-sm" id="vcParam__new" placeholder="如: random">
                    </div>
                </div>
                <div class="d-flex justify-content-between align-items-center">
                    <div class="form-check form-switch mb-0">
                        <input class="form-check-input" type="checkbox" role="switch" id="vcEnabled__new" checked>
                        <label class="form-check-label small" for="vcEnabled__new">启用</label>
                    </div>
                    <div>
                        <button class="btn btn-accent btn-sm" onclick="MN.saveNewVoiceCmd()"><i class="bi bi-check-lg"></i> 保存</button>
                        <button class="btn btn-sm btn-outline-secondary ms-1" onclick="MN.cancelNewVoiceCmd()">取消</button>
                    </div>
                </div>
                </div>
            </div>
        </td></tr>`;
        const tb = document.getElementById('voiceCmdTableBody');
        tb.insertBefore(row, tb.firstChild);
    }
    row.style.display = '';
    vcEditKw['_new'] = [];
    renderVcKwTags('_new');
    document.getElementById('vcType__new').value = 'play_song';
    document.getElementById('vcParam__new').value = '';
    document.getElementById('vcEnabled__new').checked = true;
    document.getElementById('vcKwInput__new').value = '';
}

function setDefaultParam(id) {
    const type = document.getElementById('vcType_' + id).value;
    const paramInput = document.getElementById('vcParam_' + id);
    const defaults = {
        'set_play_mode': 'random',
        'set_volume': 'absolute',
        'sleep_timer_end_song': 'end_of_song',
        'sleep_timer_end_album': 'end_of_album',
    };
    if (defaults[type] !== undefined && !paramInput.value) {
        paramInput.value = defaults[type];
    }
}

async function editVoiceCmd(index) {
    const r = await api('/api/voice/commands');
    const cmds = r.data || [];
    if (index < 0 || index >= cmds.length) return;
    const c = cmds[index];
    const cmdId = c.id || c._id || index;

    // Hide all edit rows
    document.querySelectorAll('.edit-row').forEach(el => el.style.display = 'none');

    // Show this edit row
    const editRow = document.getElementById('editRow_' + cmdId);
    if (!editRow) return;
    editRow.style.display = '';

    // Populate form
    const typeSel = document.getElementById('vcType_' + cmdId);
    if (typeSel) typeSel.value = c.type;

    const paramInput = document.getElementById('vcParam_' + cmdId);
    if (paramInput) paramInput.value = c.param || '';

    const enabledCheck = document.getElementById('vcEnabled_' + cmdId);
    if (enabledCheck) enabledCheck.checked = c.enabled !== false;

    // Keywords
    vcEditKw[cmdId] = [...(c.keywords || [])];
    renderVcKwTags(cmdId);

    // Clear input
    const kwInput = document.getElementById('vcKwInput_' + cmdId);
    if (kwInput) kwInput.value = '';
}

function cancelEditVoiceCmd(index) {
    // Hide all edit rows
    document.querySelectorAll('.edit-row').forEach(el => el.style.display = 'none');
}

function cancelNewVoiceCmd() {
    const row = document.getElementById('editRow__new');
    if (row) row.style.display = 'none';
}

async function saveVoiceCmd(index) {
    const r = await api('/api/voice/commands');
    const cmds = r.data || [];
    if (index < 0 || index >= cmds.length) return;
    const c = cmds[index];
    const cmdId = c.id || c._id || index;

    const keywords = vcEditKw[cmdId] || [];
    if (keywords.length === 0) {
        showToast('请输入至少一个关键词', 'danger');
        return;
    }
    const body = {
        type: document.getElementById('vcType_' + cmdId).value,
        keywords: keywords,
        param: document.getElementById('vcParam_' + cmdId).value.trim() || null,
        enabled: document.getElementById('vcEnabled_' + cmdId).checked,
    };

    // N-7: 有稳定 id 时按 id 更新，避免数组下标在并发编辑时漂移
    const url = c.id ? '/api/voice/commands/by-id/' + encodeURIComponent(c.id)
                     : '/api/voice/commands/' + index;
    const res = await api(url, {
        method: 'PUT',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(body)
    });

    if (res.code === 0) {
        loadVoiceCommands();
    } else {
        showToast('保存失败: ' + (res.msg || '未知错误'), 'danger');
    }
}

async function saveNewVoiceCmd() {
    const keywords = vcEditKw['_new'] || [];
    if (keywords.length === 0) {
        showToast('请输入至少一个关键词', 'danger');
        return;
    }
    const body = {
        type: document.getElementById('vcType__new').value,
        keywords: keywords,
        param: document.getElementById('vcParam__new').value.trim() || null,
        enabled: document.getElementById('vcEnabled__new').checked,
    };

    const r = await api('/api/voice/commands', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(body)
    });

    if (r.code === 0) {
        cancelNewVoiceCmd();
        loadVoiceCommands();
    } else {
        showToast('保存失败: ' + (r.msg || '未知错误'), 'danger');
    }
}

async function deleteVoiceCmd(index) {
    if (!confirm('确定要删除第 ' + index + ' 条指令吗？')) return;
    // N-7: 优先按稳定 id 删除
    let url = '/api/voice/commands/' + index;
    try {
        const list = await api('/api/voice/commands');
        const cmd = (list.data || [])[index];
        if (cmd && cmd.id) url = '/api/voice/commands/by-id/' + encodeURIComponent(cmd.id);
    } catch (e) { /* 回退到索引删除 */ }
    const r = await api(url, { method: 'DELETE' });
    if (r.code === 0) {
        loadVoiceCommands();
    } else {
        showToast('删除失败: ' + (r.msg || '未知错误'), 'danger');
    }
}

async function resetVoiceCmds() {
    if (!confirm('确定要重置为默认语音指令吗？这将覆盖所有自定义指令。')) return;
    const r = await api('/api/voice/commands/reset', { method: 'POST' });
    if (r.code === 0) {
        loadVoiceCommands();
    } else {
        showToast('重置失败: ' + (r.msg || '未知错误'), 'danger');
    }
}

// ===== 睡眠定时 =====

function toggleTimerPopup() {
    const popup = document.getElementById('timerPopup');
    popup.classList.toggle('d-none');
    if (!popup.classList.contains('d-none')) {
        refreshTimerStatus();
    }
}

async function refreshTimerStatus() {
    const r = await api('/api/timer/sleep');
    const active = r.data?.active;
    const remaining = r.data?.remaining_seconds || 0;
    const badge = document.getElementById('timerBadge');
    const statusText = document.getElementById('timerStatusText');
    const cancelBtn = document.getElementById('cancelTimerBtn');

    if (active && remaining > 0) {
        const mins = Math.ceil(remaining / 60);
        badge.textContent = mins + 'm';
        badge.classList.remove('d-none');
        statusText.textContent = '剩余约 ' + formatDuration(remaining);
        cancelBtn.classList.remove('d-none');
    } else {
        badge.classList.add('d-none');
        statusText.textContent = '未设置定时';
        cancelBtn.classList.add('d-none');
    }
}

async function setSleepTimer(minutes) {
    const r = await api('/api/timer/sleep', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({minutes: minutes})
    });
    if (r.code === 0) {
        refreshTimerStatus();
    }
}

async function setSmartTimer(mode) {
    const r = await api('/api/timer/sleep', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({mode: mode})
    });
    if (r.code === 0) {
        showToast(mode === 'end_of_song' ? '将在当前歌曲播完后停止' : '将在当前专辑播完后停止');
        refreshTimerStatus();
    } else {
        showToast(r.msg || '设置失败', 'danger');
    }
}

async function setCustomTimer() {
    const mins = parseInt(document.getElementById('customTimerMinutes').value);
    if (!mins || mins < 1) { showToast('请输入有效的分钟数', 'danger'); return; }
    await setSleepTimer(mins);
    document.getElementById('customTimerMinutes').value = '';
}

async function cancelSleepTimer() {
    await api('/api/timer/sleep/cancel', { method: 'POST' });
    refreshTimerStatus();
}

// 定期刷新定时状态
setInterval(async () => {
    if (!document.getElementById('timerPopup').classList.contains('d-none')) {
        await refreshTimerStatus();
    }
    // 更新定时 badge
    const r = await api('/api/timer/sleep');
    const badge = document.getElementById('timerBadge');
    if (r.data?.active && r.data?.remaining_seconds > 0) {
        badge.textContent = Math.ceil(r.data.remaining_seconds / 60) + 'm';
        badge.classList.remove('d-none');
    } else if (!r.data?.active) {
        badge.classList.add('d-none');
    }
}, 10000);


// ===== 闹钟管理 =====

async function loadAlarms() {
    const r = await api('/api/alarm');
    const tb = document.getElementById('alarmTableBody');
    const alarms = r.data || [];
    if (alarms.length === 0) {
        tb.innerHTML = '<tr><td colspan="5" class="text-muted text-center">暂无闹钟</td></tr>';
        return;
    }
    const dayNames = ['一', '二', '三', '四', '五', '六', '日'];
    tb.innerHTML = alarms.map(a => {
        const daysText = (a.days && a.days.length > 0)
            ? a.days.map(d => dayNames[d] || d).join(' ') : '每天';
        // R6-B1: 展示闹钟高级字段（歌单/音量/渐入/一次性日期）
        const extras = [];
        if (a.playlist_id) extras.push('指定歌单');
        if (typeof a.volume === 'number') extras.push('音量 ' + a.volume);
        if (a.fade_in) extras.push('渐入 ' + a.fade_in + 's');
        if (a.date) extras.push(a.date);
        const songText = (a.song_hint || (a.playlist_id ? '指定歌单' : '默认歌单'))
            + (extras.length ? ' · ' + extras.join(' · ') : '');
        return `
        <tr>
            <td><code class="small">${escHtml(a.id)}</code></td>
            <td><strong>${String(a.hour).padStart(2, '0')}:${String(a.minute).padStart(2, '0')}</strong></td>
            <td><span class="badge bg-secondary">${escHtml(daysText)}</span></td>
            <td><small class="text-muted">${escHtml(songText)}</small></td>
            <td>
                <button class="btn btn-sm btn-outline-danger" data-alarm-id="${escAttr(a.id)}" onclick="MN.deleteAlarm(this.dataset.alarmId)" title="删除">
                    <i class="bi bi-trash"></i>
                </button>
            </td>
        </tr>`;
    }).join('');
}

function setAlarmDays(preset) {
    const boxes = document.querySelectorAll('.alarm-day');
    boxes.forEach(b => {
        const d = parseInt(b.value);
        if (preset === 'workday') b.checked = d <= 4;
        else if (preset === 'weekend') b.checked = d >= 5;
        else b.checked = false;
    });
}

function showAddAlarm() {
    document.getElementById('alarmEditor').style.display = '';
    document.getElementById('alarmHour').value = 8;
    document.getElementById('alarmMinute').value = 0;
    document.getElementById('alarmSongHint').value = '';
    // R6-B1: 高级字段复位并拉取歌单列表
    const volEl = document.getElementById('alarmVolume');
    if (volEl) volEl.value = '';
    const fadeEl = document.getElementById('alarmFade');
    if (fadeEl) fadeEl.value = 0;
    const dateEl = document.getElementById('alarmDate');
    if (dateEl) dateEl.value = '';
    setAlarmDays('none');
    _loadAlarmPlaylistOptions();
}

// R6-B1: 闹钟可选歌单下拉（复用 /api/playlist）
async function _loadAlarmPlaylistOptions() {
    const sel = document.getElementById('alarmPlaylist');
    if (!sel) return;
    try {
        const r = await api('/api/playlist');
        const list = (r && r.code === 0 && Array.isArray(r.data)) ? r.data : [];
        sel.innerHTML = '<option value="">默认歌单</option>' + list.map(p =>
            '<option value="' + escAttr(p.id) + '">' + escHtml(p.name || p.id) + '</option>'
        ).join('');
    } catch (e) { /* 拉取失败保持"默认歌单" */ }
}

function hideAlarmEditor() {
    document.getElementById('alarmEditor').style.display = 'none';
}

async function createAlarm() {
    const hour = parseInt(document.getElementById('alarmHour').value);
    const minute = parseInt(document.getElementById('alarmMinute').value);
    const songHint = document.getElementById('alarmSongHint').value.trim();

    if (isNaN(hour) || hour < 0 || hour > 23) { showToast('请输入有效的小时 (0-23)', 'danger'); return; }
    if (isNaN(minute) || minute < 0 || minute > 59) { showToast('请输入有效的分钟 (0-59)', 'danger'); return; }

    const days = Array.from(document.querySelectorAll('.alarm-day:checked')).map(b => parseInt(b.value));
    const body = { hour, minute, days, song_hint: songHint };

    // R6-B1: 高级字段（空值表示用默认，避免把 undefined 传给后端触发类型校验）
    const playlistEl = document.getElementById('alarmPlaylist');
    if (playlistEl && playlistEl.value) body.playlist_id = playlistEl.value;
    const volRaw = document.getElementById('alarmVolume') ? document.getElementById('alarmVolume').value.trim() : '';
    if (volRaw !== '') {
        const vol = parseInt(volRaw, 10);
        if (isNaN(vol) || vol < 0 || vol > 100) { showToast('音量需为 0-100 的整数', 'danger'); return; }
        body.volume = vol;
    }
    const fadeRaw = document.getElementById('alarmFade') ? document.getElementById('alarmFade').value.trim() : '';
    if (fadeRaw !== '') {
        const fade = parseInt(fadeRaw, 10);
        if (isNaN(fade) || fade < 0 || fade > 300) { showToast('渐入需为 0-300 秒', 'danger'); return; }
        body.fade_in = fade;
    }
    const dateEl = document.getElementById('alarmDate');
    if (dateEl && dateEl.value) body.date = dateEl.value;

    const r = await api('/api/alarm', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(body)
    });
    if (r.code === 0) {
        hideAlarmEditor();
        loadAlarms();
    } else {
        showToast('创建失败: ' + (r.msg || '未知错误'), 'danger');
    }
}

async function deleteAlarm(id) {
    if (!confirm('确定要删除闹钟 ' + id + ' 吗？')) return;
    const r = await api('/api/alarm/delete', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({id: id})
    });
    if (r.code === 0) {
        loadAlarms();
    } else {
        showToast('删除失败: ' + (r.msg || '未知错误'), 'danger');
    }
}


// ===== 歌单管理 =====

// B4: 导入 M3U（读取文本后交给后端解析，路径校验在后端完成）
async function importM3U(input) {
    const file = input && input.files && input.files[0];
    if (!file) return;
    if (file.size > 2 * 1024 * 1024) {
        showToast('M3U 文件过大（上限 2MB）', 'danger');
        input.value = '';
        return;
    }
    const text = await file.text();
    const name = file.name.replace(/\.m3u8?$/i, '');
    const r = await api('/api/playlist/import', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({name: name, m3u: text})
    });
    input.value = '';
    if (r.code === 0) {
        const d = r.data || {};
        showToast(`导入完成：新增 ${d.added || 0} 首，跳过 ${d.skipped || 0} 首`);
        await loadPlaylists();
    } else {
        showToast('导入失败: ' + (r.msg || '未知错误'), 'danger');
    }
}

async function loadPlaylists() {
    const r = await api('/api/playlist');
    const container = document.getElementById('playlistCards');
    const playlists = r.data || [];
    if (playlists.length === 0) {
        container.innerHTML = '<div class="card-dark"><div class="card-body text-muted text-center">暂无歌单，请在上方创建</div></div>';
        return;
    }
    // 获取所有歌曲用于显示歌单中的歌曲信息
    let allSongs = [];
    try {
        const songsR = await api('/api/music/songs?limit=' + SONG_FETCH_LIMIT);
        allSongs = songsR.data?.songs || [];
    } catch (e) {}

    container.innerHTML = playlists.map(pl => {
        const songPaths = pl.songs || [];
        const songItems = songPaths.map((fp, si) => {
            const s = allSongs.find(x => x.filepath === fp);
            if (!s) return `<li class="list-group-item text-muted small" style="background:var(--bg-tertiary);border-color:var(--border-color);color:var(--text-primary);">${escHtml(fp.split('/').pop() || fp.slice(-30))} - 文件已移除</li>`;
            return `<li class="list-group-item d-flex justify-content-between align-items-center" style="background:var(--bg-tertiary);border-color:var(--border-color);color:var(--text-primary);">
                <span><i class="bi bi-file-earmark-music me-2 text-accent"></i>${escHtml(s.title)} <small class="text-muted">- ${escHtml(s.artist || '-')}</small></span>
                <button class="btn btn-sm btn-outline-danger" data-playlist-id="${escAttr(pl.id)}" data-filepath="${escAttr(fp)}" onclick="MN.removeSongFromPlaylist(this.dataset.playlistId, this.dataset.filepath)" title="移除">
                    <i class="bi bi-x-lg"></i>
                </button>
            </li>`;
        }).join('');

        return `
        <div class="card-dark mb-3">
            <div class="card-header d-flex justify-content-between align-items-center" style="cursor:pointer" data-playlist-id="${escAttr(pl.id)}" onclick="MN.togglePlaylistBody(this.dataset.playlistId)">
                <span>
                    <i class="bi bi-chevron-right me-1" id="plIcon_${pl.id}"></i>
                    <i class="bi bi-collection-play me-2"></i>
                    <strong>${escHtml(pl.name)}</strong>
                    <span class="badge bg-secondary ms-2">${songPaths.length} 首</span>
                </span>
                <div onclick="event.stopPropagation()">
                    <button class="btn btn-sm btn-accent me-1" data-id="${escAttr(pl.id)}" onclick="MN.playPlaylistSongs(this.dataset.id)" title="播放全部">
                        <i class="bi bi-play-fill"></i> 播放全部
                    </button>
                    <button class="btn btn-sm btn-outline-accent" data-id="${escAttr(pl.id)}" data-name="${escAttr(pl.name)}" onclick="MN.renamePlaylist(this.dataset.id, this.dataset.name)" title="重命名">
                        <i class="bi bi-pencil"></i>
                    </button>
                    <!-- B4: 导出 M3U（浏览器直接下载，兼容 VLC/foobar2000） -->
                    <a class="btn btn-sm btn-outline-secondary" href="/api/playlist/${escAttr(pl.id)}/export.m3u" title="导出 M3U">
                        <i class="bi bi-download"></i>
                    </a>
                    <button class="btn btn-sm btn-outline-danger" data-id="${escAttr(pl.id)}" onclick="MN.deletePlaylist(this.dataset.id)" title="删除">
                        <i class="bi bi-trash"></i>
                    </button>
                </div>
            </div>
            <div class="card-body p-0 d-none" id="plBody_${pl.id}">
                ${songPaths.length > 0
                    ? `<ul class="list-group list-group-flush">${songItems}</ul>`
                    : '<div class="p-3 text-muted text-center">歌单为空，请从音乐库添加歌曲</div>'}
            </div>
        </div>`;
    }).join('');
}

// ===== R6-B5: 智能歌单 =====
let smartPlaylistsCache = [];

function _rulesSummary(rules) {
    rules = rules || {};
    const bits = [];
    if ((rules.artists || []).length) bits.push('歌手: ' + rules.artists.join('/'));
    if ((rules.albums || []).length) bits.push('专辑: ' + rules.albums.join('/'));
    if ((rules.formats || []).length) bits.push('格式: ' + rules.formats.join('/'));
    if (rules.favorite_only) bits.push('仅收藏歌曲');
    if (rules.favorite_albums) bits.push('仅收藏专辑');
    if (rules.favorite_artists) bits.push('仅收藏歌手');
    if (rules.min_duration) bits.push('时长≥' + rules.min_duration + 's');
    if (rules.max_duration) bits.push('时长≤' + rules.max_duration + 's');
    if (rules.added_within_days) bits.push('近' + rules.added_within_days + '天入库');
    if (rules.played_within_days) bits.push('近' + rules.played_within_days + '天听过');
    bits.push('最多' + (rules.limit || 100) + '首');
    return bits.join(' · ');
}

async function loadSmartPlaylists() {
    const box = document.getElementById('smartPlaylistList');
    if (!box) return;
    const r = await api('/api/smart-playlists');
    smartPlaylistsCache = r.data || [];
    if (!smartPlaylistsCache.length) {
        box.innerHTML = '<div class="text-muted">还没有智能歌单，点右上角「新建规则」</div>';
        return;
    }
    box.innerHTML = smartPlaylistsCache.map(pl => `
        <div class="d-flex align-items-center gap-2 py-1 flex-wrap" style="border-bottom:1px dashed var(--border-color);">
            <strong style="font-size:13px;">${escHtml(pl.name)}</strong>
            <span class="text-muted small">${escHtml(_rulesSummary(pl.rules))}</span>
            <span class="ms-auto d-flex gap-1">
                <button class="btn btn-sm btn-accent" data-id="${escAttr(pl.id)}" onclick="MN.playSmartPlaylist(this.dataset.id)" title="播放"><i class="bi bi-play-fill"></i></button>
                <button class="btn btn-sm btn-outline-accent" data-id="${escAttr(pl.id)}" onclick="MN.editSmartPlaylist(this.dataset.id)" title="编辑"><i class="bi bi-pencil"></i></button>
                <button class="btn btn-sm btn-outline-danger" data-id="${escAttr(pl.id)}" onclick="MN.deleteSmartPlaylist(this.dataset.id)" title="删除"><i class="bi bi-trash"></i></button>
            </span>
        </div>`).join('');
}

function showSmartPlaylistEditor(pl) {
    const editor = document.getElementById('smartPlaylistEditor');
    if (!editor) return;
    editor.classList.remove('d-none');
    const r = (pl && pl.rules) || {};
    document.getElementById('smartPlaylistId').value = pl ? pl.id : '';
    document.getElementById('smartPlaylistName').value = pl ? pl.name : '';
    document.getElementById('smartPlaylistOrder').value = r.order || 'added_desc';
    document.getElementById('smartPlaylistLimit').value = r.limit || 100;
    document.getElementById('smartPlaylistArtists').value = (r.artists || []).join(', ');
    document.getElementById('smartPlaylistAlbums').value = (r.albums || []).join(', ');
    document.getElementById('smartPlaylistFormats').value = (r.formats || []).join(',');
    document.getElementById('smartPlaylistMinDur').value = r.min_duration || 0;
    document.getElementById('smartPlaylistAddedDays').value = r.added_within_days || 0;
    document.getElementById('smartPlaylistPlayedDays').value = r.played_within_days || 0;
    document.getElementById('smartPlaylistFavoriteOnly').checked = !!r.favorite_only;
    document.getElementById('smartPlaylistFavAlbums').checked = !!r.favorite_albums;
    document.getElementById('smartPlaylistFavArtists').checked = !!r.favorite_artists;
}

function hideSmartPlaylistEditor() {
    const editor = document.getElementById('smartPlaylistEditor');
    if (editor) editor.classList.add('d-none');
}

function editSmartPlaylist(plId) {
    const pl = smartPlaylistsCache.find(p => p.id === plId);
    if (pl) showSmartPlaylistEditor(pl);
}

function _splitCsv(value) {
    return String(value || '').split(',').map(x => x.trim()).filter(Boolean);
}

async function saveSmartPlaylist() {
    const body = {
        id: document.getElementById('smartPlaylistId').value || undefined,
        name: document.getElementById('smartPlaylistName').value.trim(),
        rules: {
            artists: _splitCsv(document.getElementById('smartPlaylistArtists').value),
            albums: _splitCsv(document.getElementById('smartPlaylistAlbums').value),
            formats: _splitCsv(document.getElementById('smartPlaylistFormats').value),
            favorite_only: document.getElementById('smartPlaylistFavoriteOnly').checked,
            favorite_albums: document.getElementById('smartPlaylistFavAlbums').checked,
            favorite_artists: document.getElementById('smartPlaylistFavArtists').checked,
            min_duration: parseInt(document.getElementById('smartPlaylistMinDur').value) || 0,
            added_within_days: parseInt(document.getElementById('smartPlaylistAddedDays').value) || 0,
            played_within_days: parseInt(document.getElementById('smartPlaylistPlayedDays').value) || 0,
            order: document.getElementById('smartPlaylistOrder').value,
            limit: parseInt(document.getElementById('smartPlaylistLimit').value) || 100,
        }
    };
    const r = await api('/api/smart-playlists', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(body)
    });
    if (r.code !== 0) { showToast('保存失败: ' + (r.msg || '未知错误'), 'danger'); return; }
    hideSmartPlaylistEditor();
    showToast('智能歌单已保存');
    loadSmartPlaylists();
}

async function playSmartPlaylist(plId) {
    const r = await api('/api/smart-playlists/' + encodeURIComponent(plId) + '/songs');
    if (r.code !== 0) { showToast(r.msg || '加载失败', 'danger'); return; }
    const songs = (r.data && r.data.songs) || [];
    if (!songs.length) { showToast('规则没有命中任何歌曲', 'danger'); return; }
    const list = songs.map((s, i) => ({...s, _idx: (typeof s._idx === 'number' ? s._idx : i)}));
    await playSongByList(list, 0);
}

async function deleteSmartPlaylist(plId) {
    if (!confirm('删除这个智能歌单规则？（不会删除歌曲文件）')) return;
    const r = await api('/api/smart-playlists/' + encodeURIComponent(plId) + '/delete', {method: 'POST'});
    if (r.code !== 0) { showToast(r.msg || '删除失败', 'danger'); return; }
    showToast('已删除');
    loadSmartPlaylists();
}

async function createPlaylist() {
    const nameInput = document.getElementById('playlistNameInput');
    const name = nameInput.value.trim();
    if (!name) {
        showToast('请输入歌单名称', 'danger');
        return;
    }
    const r = await api('/api/playlist', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({name})
    });
    if (r.code === 0) {
        nameInput.value = '';
        await loadPlaylists();
    } else {
        showToast('创建失败: ' + (r.msg || '未知错误'), 'danger');
    }
}

async function deletePlaylist(id) {
    if (!confirm('确定要删除这个歌单吗？')) return;
    const r = await api('/api/playlist/' + id + '/delete', { method: 'POST' });
    if (r.code === 0) {
        await loadPlaylists();
    } else {
        showToast('删除失败: ' + (r.msg || '未知错误'), 'danger');
    }
}

async function renamePlaylist(id, oldName) {
    const newName = prompt('请输入新名称:', oldName);
    if (!newName || newName.trim() === '') return;
    const r = await api('/api/playlist/' + id, {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({name: newName.trim()})
    });
    if (r.code === 0) {
        await loadPlaylists();
    } else {
        showToast('重命名失败: ' + (r.msg || '未知错误'), 'danger');
    }
}

function togglePlaylistBody(id) {
    const body = document.getElementById('plBody_' + id);
    const icon = document.getElementById('plIcon_' + id);
    if (!body) return;
    body.classList.toggle('d-none');
    if (icon) {
        icon.className = body.classList.contains('d-none')
            ? 'bi bi-chevron-right me-1'
            : 'bi bi-chevron-down me-1';
    }
}

async function showAddToPlaylist(filepath, event) {
    event.stopPropagation();
    const r = await api('/api/playlist');
    const playlists = r.data || [];
    if (playlists.length === 0) {
        showToast('暂无歌单，请先在歌单管理页创建歌单', 'danger');
        return;
    }
    // 创建下拉菜单
    let menu = document.getElementById('addToPlaylistMenu');
    if (!menu) {
        menu = document.createElement('div');
        menu.id = 'addToPlaylistMenu';
        menu.style.cssText = 'position:fixed;z-index:9999;background:var(--bg-secondary);border:1px solid var(--border-color);border-radius:8px;box-shadow:0 4px 16px rgba(0,0,0,0.5);min-width:200px;max-height:300px;overflow-y:auto;';
        document.body.appendChild(menu);
    }
    menu.innerHTML = `
        <div class="p-2 border-bottom" style="border-color:var(--border-color)!important;font-weight:600;font-size:13px;color:#fff;">
            <i class="bi bi-plus-circle me-1"></i> 加入歌单
        </div>
        ${playlists.map(pl => `
            <div class="p-2 px-3" style="cursor:pointer;font-size:13px;color:var(--text-primary);"
                 onmouseover="this.style.background='var(--bg-tertiary)'"
                 onmouseout="this.style.background=''"
                 data-playlist-id="${escAttr(pl.id)}" data-filepath="${escAttr(filepath)}"
                 onclick="MN.addToPlaylist(this.dataset.playlistId, this.dataset.filepath)">
                <i class="bi bi-collection-play me-2 text-accent"></i>${escHtml(pl.name)}
                <span class="text-muted small ms-1">共 ${(pl.songs||[]).length} 首</span>
            </div>
        `).join('')}
    `;
    // 定位在按钮旁边
    const rect = event.target.closest('button').getBoundingClientRect();
    menu.style.left = rect.left + 'px';
    menu.style.top = (rect.bottom + 4) + 'px';
    menu.style.display = '';

    // 点击空白关闭（重开前先移除旧监听器，避免快速重开时累积）
    if (window._addToPlaylistCloseMenu) {
        document.removeEventListener('click', window._addToPlaylistCloseMenu);
        window._addToPlaylistCloseMenu = null;
    }
    const closeMenu = (e) => {
        if (!menu.contains(e.target)) {
            menu.style.display = 'none';
            document.removeEventListener('click', closeMenu);
            window._addToPlaylistCloseMenu = null;
        }
    };
    window._addToPlaylistCloseMenu = closeMenu;
    setTimeout(() => document.addEventListener('click', closeMenu), 50);
}

async function addToPlaylist(playlistId, filepath) {
    const r = await api('/api/playlist/' + playlistId + '/add', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({filepath: filepath})
    });
    const menu = document.getElementById('addToPlaylistMenu');
    if (menu) menu.style.display = 'none';
    if (r.code === 0) {
        const msg = r.msg === '歌曲已在歌单中' ? '该歌曲已在歌单中' : '已添加到歌单';
        showToast(msg);
    } else {
        showToast('添加失败: ' + (r.msg || '未知错误'), 'danger');
    }
}

async function removeSongFromPlaylist(playlistId, filepath) {
    if (!confirm('确定要从歌单中移除这首歌曲吗？')) return;
    const r = await api('/api/playlist/' + playlistId + '/remove', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({filepath: filepath})
    });
    if (r.code === 0) {
        await loadPlaylists();
        showToast('已从歌单移除');
    } else {
        showToast('移除失败: ' + (r.msg || '未知错误'), 'danger');
    }
}

function showToast(msg, type) {
    let toast = document.getElementById('globalToast');
    if (!toast) {
        toast = document.createElement('div');
        toast.id = 'globalToast';
        toast.style.cssText = 'position:fixed;bottom:80px;right:20px;z-index:9999;background:var(--accent);color:#000;padding:8px 16px;border-radius:6px;font-size:14px;font-weight:500;transition:opacity 0.3s;';
        document.body.appendChild(toast);
    }
    toast.textContent = msg;
    if (type === 'danger') {
        toast.style.background = 'var(--accent-red)';
        toast.style.color = '#fff';
    } else {
        toast.style.background = 'var(--accent)';
        toast.style.color = '#000';
    }
    toast.style.opacity = '1';
    clearTimeout(toast._timeout);
    toast._timeout = setTimeout(() => { toast.style.opacity = '0'; }, 2000);
}

// ===== 批量播放（歌单/专辑/歌手/当前筛选结果）=====
function playSongs(songs) {
    // songs: 要播放的歌曲对象数组
    playSongByList(songs, 0);
}

// R3-16: 播放当前筛选结果（随机时先洗牌）
function playAllFiltered() {
    const songs = filteredCache || [];
    if (!songs.length) {
        showToast('当前列表没有可播放的歌曲', 'danger');
        return;
    }
    playSongByList(songs, 0);
}

function shuffleFiltered() {
    const songs = [...(filteredCache || [])];
    if (!songs.length) {
        showToast('当前列表没有可播放的歌曲', 'danger');
        return;
    }
    for (let i = songs.length - 1; i > 0; i--) {
        const j = Math.floor(Math.random() * (i + 1));
        [songs[i], songs[j]] = [songs[j], songs[i]];
    }
    playSongByList(songs, 0);
}

async function playSongByList(songs, startIndex, replaceList = true) {
    if (replaceList && (!songs || songs.length === 0)) {
        showToast('没有可播放的歌曲', 'danger');
        return;
    }
    try {
        const {device: targetDevice, devices} = await resolvePlayDevice();
        if (!targetDevice) {
            _noDeviceToast(devices);
            return;
        }
        const payload = {song_index: startIndex, device_id: targetDevice.deviceID};
        // Q-5: replaceList=false 时只切歌，保留服务端完整队列（队列面板窗口化数据不能覆盖队列）
        if (replaceList) payload.songs = songs;
        const r = await api('/api/player/play', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify(payload)
        });
        if (r.code === 0) {
            updatePlayerUI(r.data);
            document.getElementById('bottomPlayer').classList.remove('d-none');
            // 转码进度展示
            if (r.data.needs_transcode && r.data.transcode_real_index !== undefined) {
                startTranscodePolling(r.data.transcode_real_index);
            } else {
                stopTranscodePolling();
            }
        } else {
            showToast('播放失败: ' + (r.msg || '未知错误'), 'danger');
        }
    } catch (e) {
        showToast('播放出错: ' + e.message, 'danger');
    }
}

// ===== 转码进度轮询 =====
let _transcodePollTimer = null;
let _transcodePollStart = 0;

function startTranscodePolling(realIndex) {
    stopTranscodePolling();
    _transcodePollStart = Date.now();
    const el = document.getElementById('playerTranscodeStatus');
    const txt = document.getElementById('playerTranscodeText');
    if (el) el.style.display = '';
    if (txt) txt.textContent = '转码中...';

    const poll = async () => {
        // 最大轮询时长5分钟，超时停止并提示
        if (Date.now() - _transcodePollStart > 300000) {
            if (txt) txt.textContent = '转码超时';
            stopTranscodePolling();
            return;
        }
        try {
            const r = await api(`/api/music/transcode/status/${realIndex}`);
            if (!r || r.code !== 0) return;
            const status = r.data && r.data.status;
            if (status === 'done' || status === 'not_required') {
                stopTranscodePolling();
                return;
            }
            if (status === 'failed') {
                if (txt) txt.textContent = '转码失败';
                stopTranscodePolling();
                return;
            }
            // transcoding / not_started：更新已耗时
            const elapsed = r.data && r.data.elapsed ? Math.round(r.data.elapsed) : Math.round((Date.now() - _transcodePollStart) / 1000);
            if (txt) txt.textContent = `转码中... ${elapsed}s`;
        } catch (e) { /* ignore */ }
    };
    poll(); // 立即查一次
    _transcodePollTimer = setInterval(poll, 1000);
}

function stopTranscodePolling() {
    if (_transcodePollTimer) {
        clearInterval(_transcodePollTimer);
        _transcodePollTimer = null;
    }
    const el = document.getElementById('playerTranscodeStatus');
    if (el) el.style.display = 'none';
}

async function playPlaylistSongs(playlistId) {
    const plR = await api('/api/playlist');
    const playlists = plR.data || [];
    const pl = playlists.find(p => p.id === playlistId);
    if (!pl || !pl.songs || pl.songs.length === 0) {
        showToast('歌单为空', 'danger');
        return;
    }
    const songsR = await api('/api/music/songs?limit=' + SONG_FETCH_LIMIT);
    const allSongs = songsR.data?.songs || [];
    const playlistSongs = pl.songs.map(fp => allSongs.find(s => s.filepath === fp)).filter(Boolean);
    if (playlistSongs.length === 0) {
        showToast('歌单中的歌曲已被移除', 'danger');
        return;
    }
    playSongByList(playlistSongs, 0);
}

async function playAlbumSongs(album, artist) {
    const songsR = await api('/api/music/songs?limit=' + SONG_FETCH_LIMIT);
    const allSongs = songsR.data?.songs || [];
    const albumSongs = allSongs.filter(s =>
        (s.album || '未知专辑') === album && (s.artist || '') === artist
    );
    if (albumSongs.length === 0) {
        showToast('专辑中没有歌曲', 'danger');
        return;
    }
    playSongByList(albumSongs, 0);
}

// ===== 在线下载 =====
let onlineDownloadResults = [];     // 原始搜索结果（平铺），保持向后兼容
let onlineSearchResults = [];       // 原始搜索结果（新变量名）
let onlineSearchType = 'song';      // 当前搜索类型
let onlineMergedGroups = [];        // 合并后的分组 [{title, artist, cover, sources: [SearchResult]}]

// ===== R3-19: 在线搜索历史（localStorage 最近 10 条）=====
const SEARCH_HISTORY_KEY = 'musicnest_onlineSearchHistory';

function _getSearchHistory() {
    try {
        const arr = JSON.parse(localStorage.getItem(SEARCH_HISTORY_KEY) || '[]');
        return Array.isArray(arr) ? arr.filter(x => typeof x === 'string') : [];
    } catch (e) {
        return [];
    }
}

function _pushSearchHistory(kw) {
    const val = (kw || '').trim();
    if (!val) return;
    const list = _getSearchHistory().filter(x => x !== val);
    list.unshift(val);
    try { localStorage.setItem(SEARCH_HISTORY_KEY, JSON.stringify(list.slice(0, 10))); } catch (e) { /* 忽略 */ }
}

function showSearchHistory() {
    const panel = document.getElementById('onlineSearchHistory');
    if (!panel) return;
    const list = _getSearchHistory();
    if (!list.length) { panel.classList.add('d-none'); return; }
    panel.innerHTML = list.map(kw =>
        '<div class="sh-item" data-kw="' + escAttr(kw) + '" onclick="MN.useSearchHistory(this.dataset.kw)">' +
        '<i class="bi bi-clock-history"></i><span class="flex-grow-1">' + escHtml(kw) + '</span></div>'
    ).join('') +
        '<div class="sh-item text-muted" onclick="MN.clearSearchHistory()"><i class="bi bi-trash"></i>清空历史</div>';
    panel.classList.remove('d-none');
}

function hideSearchHistoryDelayed() {
    setTimeout(() => {
        const panel = document.getElementById('onlineSearchHistory');
        if (panel) panel.classList.add('d-none');
    }, 180);
}

function useSearchHistory(kw) {
    const input = document.getElementById('onlineSearchKeyword');
    if (input) input.value = kw;
    const panel = document.getElementById('onlineSearchHistory');
    if (panel) panel.classList.add('d-none');
    searchOnline();
}

function clearSearchHistory() {
    try { localStorage.removeItem(SEARCH_HISTORY_KEY); } catch (e) { /* 忽略 */ }
    const panel = document.getElementById('onlineSearchHistory');
    if (panel) panel.classList.add('d-none');
}

// R3-15: 本地曲库 title+artist 归一化索引（小写、去空格标点）
function _localSongKeySet() {
    if (_localSongKeys) return _localSongKeys;
    const set = new Set();
    (songsCache || []).forEach(s => {
        set.add(_normSongKey(s.title) + '|' + _normSongKey(s.artist));
    });
    _localSongKeys = set;
    return set;
}

function _isInLocalLibrary(title, artist) {
    return _localSongKeySet().has(_normSongKey(title) + '|' + _normSongKey(artist));
}

function switchSearchType(type) {
    onlineSearchType = type;
    // 切换 Tab 按钮状态
    document.querySelectorAll('#searchTypeGroup .btn').forEach(btn => {
        if (btn.dataset.type === type) {
            btn.classList.add('active');
        } else {
            btn.classList.remove('active');
        }
    });
    // 更新 placeholder
    const placeholders = { song: '输入歌曲名', artist: '输入歌手名', album: '输入专辑名' };
    document.getElementById('onlineSearchKeyword').placeholder = placeholders[type] || '输入搜索关键词';
    // 隐藏结果和详情
    document.getElementById('onlineSearchResults').classList.add('d-none');
    document.getElementById('onlineArtistDetail').classList.add('d-none');
    document.getElementById('onlineAlbumDetail').classList.add('d-none');
    document.getElementById('onlineBackBtn').classList.add('d-none');
}

// R4-01: 搜索取消（AbortController）
let _onlineSearchAbort = null;

function cancelOnlineSearch() {
    if (_onlineSearchAbort) {
        _onlineSearchAbort.abort();
        _onlineSearchAbort = null;
    }
    const btn = document.getElementById('onlineSearchBtn');
    if (btn) { btn.disabled = false; btn.innerHTML = '<i class="bi bi-search"></i> 搜索'; }
    document.getElementById('onlineSearchCancelBtn').classList.add('d-none');
    showToast('已取消搜索');
}

function _renderSearchErrors(errors) {
    const el = document.getElementById('onlineSearchErrors');
    if (!el) return;
    if (!errors || errors.length === 0) { el.classList.add('d-none'); el.innerHTML = ''; return; }
    el.classList.remove('d-none');
    // R5-02(优化): 音源不可用（红）与真 0 条（灰）分色，用户能判断"是音源坏了还是没这首歌"
    el.innerHTML = errors.map(e => {
        const hard = (e.level || 'error') === 'error';
        const cls = hard ? 'text-danger' : 'text-muted';
        const icon = hard ? 'bi-wifi-off' : 'bi-search';
        // R6-07(优化): 失败原因最多两行，超出省略；完整内容放 title
        const reason = e.reason || (e.source + ' 搜索失败');
        return `<div class="${cls}" style="display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;" title="${escAttr(reason)}"><i class="bi ${icon}"></i> ${escHtml(reason)}` +
            (hard && e.source && e.source !== 'kuwo' ? ' <button class="btn btn-sm btn-link p-0 small" onclick="MN.useOnlySource(\'kuwo\')">改用酷我</button>' : '') +
            '</div>';
    }).join('');
}

function useOnlySource(src) {
    const sel = document.getElementById('onlineSearchSource');
    if (!sel) return;
    sel.value = src;
    searchOnline();
}

async function searchOnline() {
    const kw = document.getElementById('onlineSearchKeyword').value.trim();
    if (!kw) { showToast('请输入搜索关键词', 'danger'); return; }
    const source = document.getElementById('onlineSearchSource').value;

    // R4-01: 新搜索取消上一次未完成的请求
    if (_onlineSearchAbort) _onlineSearchAbort.abort();
    const controller = new AbortController();
    _onlineSearchAbort = controller;

    // 清空上一次的结果
    onlineSearchResults = [];
    onlineMergedGroups = [];
    document.getElementById('onlineSearchTableBody').innerHTML = '';
    _renderSearchErrors([]);

    // 搜索按钮转圈 + 显示取消
    const btn = document.getElementById('onlineSearchBtn');
    btn.disabled = true;
    btn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span> 搜索中...';
    document.getElementById('onlineSearchCancelBtn').classList.remove('d-none');

    // 隐藏详情页
    document.getElementById('onlineArtistDetail').classList.add('d-none');
    document.getElementById('onlineAlbumDetail').classList.add('d-none');
    document.getElementById('onlineBackBtn').classList.add('d-none');

    // R4-01: "全部音源"拆成两个独立请求——酷我 0.5s 先渲染，网易云超时不再拖住整体
    const sources = source === 'all' ? ['kuwo', 'netease'] : [source];
    const errors = [];
    let firstRendered = false;

    // R6-B3: 分页状态（新搜索从 0 开始）
    onlineSearchKw = kw;
    onlineSearchSourceValue = source;
    onlineSearchOffset = 0;
    onlineSearchHasMore = false;
    _updateSearchMoreUI(false, 0);

    const fetchSource = async (src, offset) => {
        const r = await api(
            '/api/search/online?keyword=' + encodeURIComponent(kw) +
            '&search_type=' + onlineSearchType + '&source=' + src +
            '&limit=' + ONLINE_SEARCH_PAGE + '&offset=' + offset,
            { signal: controller.signal }
        );
        if (controller.signal.aborted) return null;
        if (r.code === 0) {
            onlineSearchResults = onlineSearchResults.concat(r.data || []);
            onlineDownloadResults = onlineSearchResults;
            if (r.has_more) onlineSearchHasMore = true;
        }
        if (r.errors && r.errors.length) errors.push(...r.errors);
        _renderSearchErrors(errors);
        // 分源渐进渲染：先到的音源立即可见
        if (onlineSearchType === 'song') renderSongResults();
        else if (onlineSearchType === 'artist') renderArtistResults();
        else renderAlbumResults();
        firstRendered = true;
        return r;
    };

    try {
        await Promise.all(sources.map(src => fetchSource(src, 0)));
    } finally {
        if (_onlineSearchAbort === controller) {
            _onlineSearchAbort = null;
            btn.disabled = false;
            btn.innerHTML = '<i class="bi bi-search"></i> 搜索';
            document.getElementById('onlineSearchCancelBtn').classList.add('d-none');
        }
    }
    if (controller.signal.aborted) return;
    _updateSearchMoreUI(onlineSearchHasMore, onlineSearchResults.length);
    _pushSearchHistory(kw);  // R3-19: 记录搜索历史
    if (!firstRendered) _renderSearchErrors(errors.length ? errors : [{ source: '', reason: '搜索失败，请稍后重试' }]);
}

// ===== R6-B3: 在线搜索分页 / 加载更多 =====
const ONLINE_SEARCH_PAGE = 30;
let onlineSearchOffset = 0;
let onlineSearchHasMore = false;
let onlineSearchKw = '';
let onlineSearchSourceValue = 'all';

function _updateSearchMoreUI(hasMore, loaded) {
    const wrap = document.getElementById('onlineSearchMoreWrap');
    const btn = document.getElementById('onlineSearchMoreBtn');
    const hint = document.getElementById('onlineSearchMoreHint');
    if (!wrap) return;
    wrap.classList.toggle('d-none', !hasMore && !loaded);
    if (btn) btn.classList.toggle('d-none', !hasMore);
    if (hint) hint.textContent = loaded ? '已加载 ' + loaded + ' 条' : '';
}

async function loadMoreOnlineSearch() {
    if (!onlineSearchHasMore || !onlineSearchKw) return;
    const btn = document.getElementById('onlineSearchMoreBtn');
    if (btn) { btn.disabled = true; btn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span> 加载中...'; }
    const nextOffset = onlineSearchOffset + ONLINE_SEARCH_PAGE;
    const sources = onlineSearchSourceValue === 'all' ? ['kuwo', 'netease'] : [onlineSearchSourceValue];
    onlineSearchHasMore = false;
    let appended = false;
    try {
        for (const src of sources) {
            const r = await api(
                '/api/search/online?keyword=' + encodeURIComponent(onlineSearchKw) +
                '&search_type=' + onlineSearchType + '&source=' + src +
                '&limit=' + ONLINE_SEARCH_PAGE + '&offset=' + nextOffset
            );
            if (r.code === 0 && (r.data || []).length) {
                onlineSearchResults = onlineSearchResults.concat(r.data);
                onlineDownloadResults = onlineSearchResults;
                appended = true;
            }
            if (r.has_more) onlineSearchHasMore = true;
        }
    } finally {
        if (btn) { btn.disabled = false; btn.innerHTML = '<i class="bi bi-arrow-down-circle"></i> 加载更多'; }
    }
    if (appended) {
        onlineSearchOffset = nextOffset;
        if (onlineSearchType === 'song') renderSongResults();
        else if (onlineSearchType === 'artist') renderArtistResults();
        else renderAlbumResults();
    } else if (!onlineSearchHasMore) {
        showToast('没有更多结果了');
    }
    _updateSearchMoreUI(onlineSearchHasMore, onlineSearchResults.length);
}

let onlineSongGroups = [];

function _normSongKey(text) {
    return String(text || '').toLowerCase().replace(/[\s\-_·.,，。'’"“”()（）\[\]【】]/g, '');
}

// R4-04: 双源合并 — 标题+歌手+专辑 才视为同一版本；同源多版本折叠
function _itemQualityScore(item) {
    let best = 0;
    for (const f of (item.formats || [])) {
        const type = String(f.type || '').toLowerCase();
        const score = type === 'flac' ? 10000 : (Number(f.bitrate) || 0);
        if (score > best) best = score;
    }
    return best;
}

function _sourceLabel(src) {
    // R6-A9: 优先使用能力表里的 label（插件音源不再被截断成 6 个字符）
    const caps = _providerCaps && _providerCaps[src];
    if (caps && caps.label) return caps.label;
    if (src === 'kuwo') return '酷我';
    if (src === 'netease') return '网易云';
    return String(src || '').slice(0, 6);
}

// ===== R5-A2/O13: 音源能力表驱动前端（音质档位/需 Cookie 提示）=====
let _providerCaps = null;

function _fmtLabel(type, bitrate) {
    const t = String(type || '').toLowerCase();
    if (t === 'flac') return 'FLAC';
    if (t === 'ape') return 'APE';
    if (t === 'wav') return 'WAV';
    return (bitrate || 0) >= 320 ? '320K' : (bitrate || 0) >= 192 ? '192K' : '128K';
}

async function loadProviderCaps() {
    const r = await api('/api/search/providers');
    if (r.code !== 0 || !Array.isArray(r.data)) return;  // 接口失败保持硬编码兜底
    _providerCaps = {};
    r.data.forEach(p => { if (p && p.name) _providerCaps[p.name] = p; });
    const sel = document.getElementById('onlineSearchSource');
    if (sel) {
        Array.from(sel.options).forEach(opt => {
            if (opt.value === 'all' || !opt.value) return;
            const caps = _providerCaps[opt.value];
            const base = opt.dataset.baseLabel || opt.textContent.replace(/（.*?）$/, '');
            opt.dataset.baseLabel = base;
            // R6-08(优化): 设置页停用的音源在下拉里标注并禁用，避免选了也搜不到
            const disabled = !!(caps && caps.enabled === false);
            opt.disabled = disabled;
            opt.textContent = base + (disabled ? '（已停用）' : (caps && caps.needs_cookie ? '（需 Cookie）' : ''));
        });
        if (sel.options[sel.selectedIndex] && sel.options[sel.selectedIndex].disabled) {
            sel.value = 'all';
        }
    }
}

function _formatsForSource(src, fallback) {
    const caps = _providerCaps && _providerCaps[src];
    if (caps && Array.isArray(caps.formats) && caps.formats.length) {
        return caps.formats.map(f => {
            const t = String(f).toLowerCase();
            const br = t === 'flac' ? 2000 : (parseInt(t, 10) || 128);
            return {name: _fmtLabel(t, br), bitrate: br, type: t.startsWith('320') || t.startsWith('192') || t.startsWith('128') ? 'mp3' : t};
        });
    }
    return fallback;
}

function _sourceBadge(src, active, gi) {
    const caps = _providerCaps && _providerCaps[src];
    // R6-A9: 徽标颜色来自能力表 color（插件音源默认 secondary）
    const color = (caps && caps.color) || (src === 'kuwo' ? 'warning' : (src === 'netease' ? 'danger' : 'secondary'));
    const cls = 'bg-' + color + ((color === 'warning' || color === 'info' || color === 'light') ? ' text-dark' : '');
    const style = 'cursor:pointer;opacity:' + (active ? '1' : '.55') + ';';
    const needCookie = caps && caps.needs_cookie;
    return '<span class="badge ' + cls + ' me-1" style="' + style + '" onclick="MN.selectSongSource(' + gi + ',\'' + escAttr(src) + '\')" title="切换到' + escAttr(_sourceLabel(src)) + (needCookie ? '（需配置 Cookie）' : '') + '">' +
        escHtml(_sourceLabel(src)) + (needCookie ? ' <i class="bi bi-key"></i>' : '') + '</span>';
}

function buildSongGroups(results) {
    const map = new Map();
    for (const s of results) {
        const key = [
            _normSongKey(s.title), _normSongKey(s.artist), _normSongKey(s.album)
        ].join('|');
        if (!map.has(key)) {
            map.set(key, {
                key, title: s.title, artist: s.artist, album: s.album,
                cover: s.cover, items: [], best: {}
            });
        }
        const g = map.get(key);
        g.items.push(s);
        if (!g.cover && s.cover) g.cover = s.cover;
        if (!g.album && s.album) g.album = s.album;
        const prev = g.best[s.source];
        if (!prev || _itemQualityScore(s) > _itemQualityScore(prev)) g.best[s.source] = s;
    }
    return Array.from(map.values()).map(g => {
        g.sources = Object.keys(g.best);
        g.selected = g.best[g.sources[0]] || g.items[0];
        return g;
    });
}

function selectSongSource(gi, source) {
    const g = onlineSongGroups[gi];
    if (!g || !g.best[source]) return;
    g.selected = g.best[source];
    renderSongResults();
}

function selectGroupVersion(gi, itemId) {
    const g = onlineSongGroups[gi];
    if (!g) return;
    const it = g.items.find(x => String(x.id) === String(itemId));
    if (!it) return;
    g.selected = it;
    renderSongResults();
}

function downloadGroup(gi) {
    const g = onlineSongGroups[gi];
    if (!g || !g.selected) return;
    const idx = g.items.indexOf(g.selected);
    downloadGroupItem(gi, idx >= 0 ? idx : 0);
}

function renderSongResults() {
    const container = document.getElementById('onlineSearchResults');
    const tb = document.getElementById('onlineSearchTableBody');
    container.classList.remove('d-none');

    onlineSongGroups = buildSongGroups(onlineSearchResults || []);
    const srcCount = new Set((onlineSearchResults || []).map(s => s.source)).size;
    const mergedNote = onlineSongGroups.length < onlineSearchResults.length
        ? `（合并为 ${onlineSongGroups.length} 个版本，${srcCount} 个音源）` : '';
    document.getElementById('onlineResultCount').textContent =
        '共 ' + onlineSearchResults.length + ' 条' + mergedNote;

    if (onlineSearchResults.length === 0) {
        tb.innerHTML = '<tr><td colspan="7" class="text-muted text-center">未找到歌曲</td></tr>';
        return;
    }

    const defaultFormats = [
        {name: 'FLAC', bitrate: 2000, type: 'flac'},
        {name: '320K', bitrate: 320, type: 'mp3'},
        {name: '192K', bitrate: 192, type: 'mp3'},
        {name: '128K', bitrate: 128, type: 'mp3'}
    ];

    tb.innerHTML = onlineSongGroups.map((g, gi) => {
        const coverSrc = escAttr(g.cover || '/static/vinyl.svg');
        const sel = g.selected || g.items[0];
        const selIdx = Math.max(0, g.items.indexOf(sel));
        // R5-A2/O13: 音质档位来自 /api/search/providers 能力表，接口不可用时回退内置 4 档
        const fmtList = (sel.formats && sel.formats.length)
            ? sel.formats : _formatsForSource(sel.source, defaultFormats);
        const fmtOptions = fmtList.map((f, fi) =>
            '<option value="' + f.type + '|' + f.bitrate + '"' + (fi === 0 ? ' selected' : '') + '>' + f.name + '</option>'
        ).join('');
        // R4-04: 每个音源只展示一个最佳版本，其余折叠到"更多版本"
        const sourceBadges = g.sources.map(src => _sourceBadge(src, sel.source === src, gi)).join('');
        const others = g.items.filter(it => it !== sel);
        let moreBtn = '';
        if (others.length > 0) {
            const items = others.map(it =>
                '<li><button class="dropdown-item small" onclick="MN.selectGroupVersion(' + gi + ',\'' + escAttr(it.id) + '\')">' +
                escHtml(it.album || '未知专辑') + ' · ' + escHtml(_sourceLabel(it.source)) +
                '</button></li>'
            ).join('');
            moreBtn = '<div class="dropdown d-inline-block">' +
                '<button class="btn btn-sm btn-outline-secondary dropdown-toggle" data-bs-toggle="dropdown">更多版本(' + others.length + ')</button>' +
                '<ul class="dropdown-menu dropdown-menu-dark">' + items + '</ul></div>';
        }
        const artistItem = g.items.find(it => it.artist_id) || sel;
        const albumItem = g.items.find(it => it.album_id) || sel;
        const artistHtml = artistItem.artist_id
            ? '<small style="color:#5b9aff;cursor:pointer;" data-source="' + escAttr(artistItem.source) + '" data-artist-id="' + escAttr(artistItem.artist_id) + '" onclick="MN.openArtist(this.dataset.source, this.dataset.artistId)">' + escHtml(g.artist || '-') + '</small>'
            : '<small>' + escHtml(g.artist || '-') + '</small>';
        const albumHtml = albumItem.album_id
            ? '<small style="color:#5b9aff;cursor:pointer;" data-source="' + escAttr(albumItem.source) + '" data-album-id="' + escAttr(albumItem.album_id) + '" onclick="MN.openAlbum(this.dataset.source, this.dataset.albumId)">' + escHtml(g.album || '-') + '</small>'
            : '<small>' + escHtml(g.album || '-') + '</small>';

        const inLib = _isInLocalLibrary(g.title, g.artist);
        return '<tr>' +
            '<td style="vertical-align:middle;"><img src="' + coverSrc + '" style="width:40px;height:40px;object-fit:cover;border-radius:4px;" onerror="this.src=\'/static/vinyl.svg\'"></td>' +
            '<td style="vertical-align:middle;max-width:300px;"><div style="font-size:14px;color:#fff;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:300px;">' +
                escHtml(g.title || '') +
                (g.items.length > 1 ? ' <span class="badge bg-secondary" style="font-size:10px;">' + g.items.length + ' 版本</span>' : '') +
                (inLib ? ' <span class="badge bg-success" style="font-size:10px;" title="本地曲库已有；重复下载会校验音质，不达标自动升级">已在库</span>' : '') + '</div></td>' +
            '<td style="vertical-align:middle;">' + artistHtml + '</td>' +
            '<td style="vertical-align:middle;">' + albumHtml + '</td>' +
            '<td style="vertical-align:middle;">' + sourceBadges + '</td>' +
            '<td style="vertical-align:middle;"><select class="form-select form-select-dark form-select-sm mn-fmt-select" id="fmt_g' + gi + '">' + fmtOptions + '</select></td>' +
            '<td style="vertical-align:middle;white-space:nowrap;"><div class="d-flex align-items-center flex-wrap gap-1">' +
                '<button class="btn btn-sm btn-outline-accent" onclick="MN.previewOnlineSong(' + gi + ',' + selIdx + ')" title="浏览器内试听约 30 秒"><i class="bi bi-play-fill"></i> 试听</button>' +
                '<button class="btn btn-sm btn-accent" onclick="MN.downloadGroup(' + gi + ')" title="从' + escAttr(_sourceLabel(sel.source)) + '下载所选版本"><i class="bi bi-download"></i> 下载</button>' +
                moreBtn +
            '</div></td>' +
            '</tr>';
    }).join('');
}

// P1-1: 浏览器内试听（不占用音箱）
let previewAudio = null;
let previewStopTimer = null;

async function previewOnlineSong(gi, ii) {
    const g = onlineSongGroups[gi];
    if (!g || !g.items[ii]) return;
    const item = g.items[ii];
    const musicId = String(item.id || '').replace(item.source + '_', '');

    if (previewAudio && previewAudio.dataset.key === item.id && !previewAudio.paused) {
        previewAudio.pause();
        showToast('已暂停试听');
        return;
    }
    const r = await api('/api/music/preview/resolve?source=' + encodeURIComponent(item.source) + '&music_id=' + encodeURIComponent(musicId) + '&quality=128k');
    if (r.code !== 0 || !r.data || !r.data.url) {
        showToast(r.msg || '试听地址解析失败', 'danger');
        return;
    }
    if (!previewAudio) previewAudio = new Audio();
    // R4-08: 新试听前彻底释放上一次连接，避免后台继续下载
    try { previewAudio.pause(); previewAudio.src = ''; previewAudio.load(); } catch (e) { /* ignore */ }
    previewAudio.dataset.key = item.id;
    previewAudio.src = '/api/music/preview?url=' + encodeURIComponent(r.data.url);
    if (previewStopTimer) clearTimeout(previewStopTimer);
    previewAudio.play()
        .then(() => showToast('试听中：' + (item.title || '') + '（30 秒）'))
        .catch(() => showToast('浏览器无法播放该格式（可下载后收听）', 'danger'));
    previewStopTimer = setTimeout(() => {
        if (previewAudio && previewAudio.dataset.key === item.id) {
            // R4-08: 30 秒到点立即断开代理连接，不再继续消耗流量
            try { previewAudio.pause(); previewAudio.src = ''; previewAudio.load(); } catch (e) { /* ignore */ }
            showToast('试听结束');
        }
    }, 30000);
}

async function downloadGroupItem(gi, ii) {
    const g = onlineSongGroups[gi];
    if (!g || !g.items[ii]) return;
    const song = g.items[ii];
    // R3-15: 已在库仍允许重新下载，只做提示
    if (_isInLocalLibrary(g.title, g.artist)) {
        showToast('「' + (g.title || '') + '」已在库中，仍会重新下载');
    }
    const fmtSel = document.getElementById('fmt_g' + gi);
    let fmt = 'flac';
    if (fmtSel) fmt = fmtSel.value.split('|')[0];
    const r = await api('/api/download/song', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
            source: song.source,
            music_id: String(song.id || '').replace(song.source + '_', ''),
            title: song.title,
            artist: song.artist,
            album: song.album,
            cover_url: song.cover || '',
            format_type: fmt
        })
    });
    if (r.code === 0) {
        showToast('已加入下载队列 (位置: ' + r.data.position_in_queue + ')');
    } else {
        showToast('添加失败: ' + (r.msg || '未知错误'), 'danger');
    }
}

function renderArtistResults() {
    const container = document.getElementById('onlineSearchResults');
    const tb = document.getElementById('onlineSearchTableBody');
    container.classList.remove('d-none');
    document.getElementById('onlineResultCount').textContent = '共 ' + onlineSearchResults.length + ' 个';

    if (onlineSearchResults.length === 0) {
        tb.innerHTML = '<tr><td colspan="7" class="text-muted text-center">未找到歌手</td></tr>';
        return;
    }

    tb.innerHTML = onlineSearchResults.map(s => {
        const coverSrc = escAttr(s.cover || '/static/vinyl.svg');
        // 使用 artist_id 字段（后端已返回纯数字 ID，无需剥离前缀）
        const artistId = s.artist_id || s.id.replace(/^(kuwo_artist_|kuwo_album_|kuwo_|netease_)/, '');
        return '<tr style="cursor:pointer;" data-source="' + escAttr(s.source) + '" data-artist-id="' + escAttr(artistId) + '" onclick="MN.openArtist(this.dataset.source, this.dataset.artistId)">' +
            '<td style="vertical-align:middle;"><img src="' + coverSrc + '" style="width:40px;height:40px;border-radius:50%;object-fit:cover;" onerror="this.src=\'/static/vinyl.svg\'"></td>' +
            '<td colspan="3" style="vertical-align:middle;"><div style="font-size:14px;color:#fff;">' + escHtml(s.title) + '</div></td>' +
            '<td style="vertical-align:middle;"><span class="badge bg-' + (s.source === 'kuwo' ? 'warning text-dark' : 'danger') + '">' + (s.source === 'kuwo' ? '酷我' : '网易云') + '</span></td>' +
            '<td colspan="2" style="vertical-align:middle;"><small class="text-info"><i class="bi bi-box-arrow-up-right"></i> 查看详情</small></td>' +
            '</tr>';
    }).join('');
}

function renderAlbumResults() {
    const container = document.getElementById('onlineSearchResults');
    const tb = document.getElementById('onlineSearchTableBody');
    container.classList.remove('d-none');
    document.getElementById('onlineResultCount').textContent = '共 ' + onlineSearchResults.length + ' 张';

    if (onlineSearchResults.length === 0) {
        tb.innerHTML = '<tr><td colspan="7" class="text-muted text-center">未找到专辑</td></tr>';
        return;
    }

    tb.innerHTML = onlineSearchResults.map(s => {
        const coverSrc = escAttr(s.cover || '/static/vinyl.svg');
        // 使用 album_id 字段（后端已返回纯数字 ID，无需剥离前缀）
        const albumId = s.album_id || s.id.replace(/^(kuwo_artist_|kuwo_album_|kuwo_|netease_)/, '');
        return '<tr style="cursor:pointer;" data-source="' + escAttr(s.source) + '" data-album-id="' + escAttr(albumId) + '" onclick="MN.openAlbum(this.dataset.source, this.dataset.albumId)">' +
            '<td style="vertical-align:middle;"><img src="' + coverSrc + '" style="width:40px;height:40px;border-radius:4px;object-fit:cover;" onerror="this.src=\'/static/vinyl.svg\'"></td>' +
            '<td colspan="3" style="vertical-align:middle;"><div style="font-size:14px;color:#fff;">' + escHtml(s.title) + '</div><small style="color:#aaa;">' + escHtml(s.artist || '-') + '</small></td>' +
            '<td style="vertical-align:middle;"><span class="badge bg-' + (s.source === 'kuwo' ? 'warning text-dark' : 'danger') + '">' + (s.source === 'kuwo' ? '酷我' : '网易云') + '</span></td>' +
            '<td colspan="2" style="vertical-align:middle;"><small class="text-info"><i class="bi bi-box-arrow-up-right"></i> 查看详情</small></td>' +
            '</tr>';
    }).join('');
}

async function openArtist(source, artistId) {
    // 隐藏搜索结果，显示歌手详情
    document.getElementById('onlineSearchResults').classList.add('d-none');
    document.getElementById('onlineAlbumDetail').classList.add('d-none');
    document.getElementById('onlineBackBtn').classList.remove('d-none');

    const detail = document.getElementById('onlineArtistDetail');
    detail.classList.remove('d-none');

    // 设置歌手信息
    document.getElementById('artistImage').src = '';
    document.getElementById('artistName').textContent = '加载中...';
    document.getElementById('artistTopSongs').innerHTML = '<p class="text-muted">加载中...</p>';
    document.getElementById('artistAlbums').innerHTML = '<p class="text-muted">加载中...</p>';

    try {
        const r = await api('/api/artist/' + source + '/' + encodeURIComponent(artistId));
        const data = (r.data || r) || {};

        // 歌手信息
        document.getElementById('artistImage').src = data.image || '';
        document.getElementById('artistName').textContent = data.name || artistId;

        // 热门歌曲
        const songs = data.top_songs || [];
        if (songs.length > 0) {
            let songHtml = '<table class="table table-dark table-sm mb-0" style="table-layout:fixed;"><tbody>';
            songs.forEach((s, i) => {
                const fmtOptions = (s.formats || []).map((f, fi) =>
                    '<option value="' + f.type + '|' + f.bitrate + '"' + (fi === 0 ? ' selected' : '') + '>' + f.name + '</option>'
                ).join('');
                const songCover = escAttr(s.cover || '/static/vinyl.svg');
                songHtml += '<tr>' +
                    '<td style="width:30px;vertical-align:middle;color:var(--text-primary);">' + (i + 1) + '</td>' +
                    '<td style="vertical-align:middle;"><div class="d-flex align-items-center gap-2">' +
                    '<img src="' + songCover + '" style="width:28px;height:28px;object-fit:cover;border-radius:4px;flex-shrink:0;" onerror="this.style.display=\'none\'" loading="lazy">' +
                    '<span style="font-size:14px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">' + escHtml(s.title || s.name || '') + '</span></div></td>' +
                    '<td style="width:90px;vertical-align:middle;"><select class="form-select form-select-dark form-select-sm mn-fmt-select" id="asfmt_' + i + '">' + fmtOptions + '</select></td>' +
                    '<td style="width:60px;vertical-align:middle;"><button class="btn btn-sm btn-accent" onclick="MN.downloadArtistSong(' + i + ')"><i class="bi bi-download"></i></button></td>' +
                    '</tr>';
            });
            songHtml += '</tbody></table>';
            songHtml += '<div class="p-2"><button class="btn btn-outline-accent btn-sm" onclick="MN.downloadAllArtistSongs()"><i class="bi bi-download"></i> 下载全部热门歌曲</button></div>';
            document.getElementById('artistTopSongs').innerHTML = songHtml;
            window._artistTopSongs = songs;
        } else {
            document.getElementById('artistTopSongs').innerHTML = '<p class="text-muted">暂无热门歌曲</p>';
            window._artistTopSongs = [];
        }

        // 专辑
        const albums = data.albums || [];
        if (albums.length > 0) {
            let albumHtml = '';
            albums.forEach(a => {
                const cover = escAttr(a.cover || '/static/vinyl.svg');
                albumHtml += '<div class="col-6 col-md-3 mb-2">' +
                    '<div class="card-dark" style="cursor:pointer;" data-source="' + escAttr(source) + '" data-album-id="' + escAttr(a.id || '') + '" onclick="MN.openAlbum(this.dataset.source, this.dataset.albumId)">' +
                    '<img src="' + cover + '" style="width:100%;height:120px;object-fit:cover;border-radius:4px 4px 0 0;" onerror="this.style.display=\'none\'">' +
                    '<div class="p-2"><small style="color:#fff;">' + escHtml(a.name || a.title || '未知专辑') + '</small></div>' +
                    '</div></div>';
            });
            document.getElementById('artistAlbums').innerHTML = albumHtml;
        } else {
            document.getElementById('artistAlbums').innerHTML = '<p class="text-muted">暂无专辑</p>';
        }
    } catch (e) {
        document.getElementById('artistTopSongs').innerHTML = '<p class="text-danger">加载失败: ' + e.message + '</p>';
        document.getElementById('artistAlbums').innerHTML = '';
    }
    window._artistSource = source;
}
async function downloadArtistSong(idx) {
    const songs = window._artistTopSongs || [];
    const song = songs[idx];
    if (!song) return;
    const fmtSel = document.getElementById('asfmt_' + idx);
    let fmt = 'flac';
    if (fmtSel) {
        fmt = fmtSel.value.split('|')[0];
    }
    const r = await api('/api/download/song', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
            source: song.source,
            music_id: (song.id || '').toString().replace(/^[^_]+_/, ''),
            title: song.title || song.name || '',
            artist: song.artist || '',
            album: song.album || '',
            cover_url: song.cover || song.pic_url || '',
            format_type: fmt
        })
    });
    if (r.code === 0) {
        showToast('已加入下载队列 (位置: ' + r.data.position_in_queue + ')');
    } else {
        showToast('添加失败: ' + (r.msg || '未知错误'), 'danger');
    }
}

async function openAlbum(source, albumId) {
    // 隐藏搜索结果，显示专辑详情
    document.getElementById('onlineSearchResults').classList.add('d-none');
    document.getElementById('onlineArtistDetail').classList.add('d-none');
    document.getElementById('onlineBackBtn').classList.remove('d-none');

    const detail = document.getElementById('onlineAlbumDetail');
    detail.classList.remove('d-none');

    document.getElementById('albumCover').src = '';
    document.getElementById('albumName').textContent = '加载中...';
    document.getElementById('albumArtist').textContent = '';
    document.getElementById('albumTrackBody').innerHTML = '<tr><td colspan="6" class="text-muted text-center">加载中...</td></tr>';

    try {
        const r = await api('/api/album/' + source + '/' + encodeURIComponent(albumId));
        const data = (r.data || r) || {};

        document.getElementById('albumCover').src = data.cover || '';
        document.getElementById('albumName').textContent = data.name || albumId;
        document.getElementById('albumArtist').textContent = data.artist || '';

        const tracks = data.tracks || [];
        if (tracks.length > 0) {
            let trackHtml = '';
            tracks.forEach((t, i) => {
                const fmtOptions = (t.formats || []).map((f, fi) =>
                    '<option value="' + f.type + '|' + f.bitrate + '"' + (fi === 0 ? ' selected' : '') + '>' + f.name + '</option>'
                ).join('');
                const trackCover = escAttr(t.cover || data.cover || '/static/vinyl.svg');
                trackHtml += '<tr>' +
                    '<td style="width:40px;vertical-align:middle;color:var(--text-primary);">' + (i + 1) + '</td>' +
                    '<td style="vertical-align:middle;"><div class="d-flex align-items-center gap-2">' +
                    '<img src="' + trackCover + '" style="width:28px;height:28px;object-fit:cover;border-radius:4px;flex-shrink:0;" onerror="this.style.display=\'none\'" loading="lazy">' +
                    '<span style="font-size:14px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">' + escHtml(t.title || t.name || '') + '</span></div></td>' +
                    '<td style="width:120px;vertical-align:middle;font-size:14px;">' + escHtml(t.artist || '-') + '</td>' +
                    '<td style="width:60px;vertical-align:middle;"><span class="badge bg-' + (source === 'kuwo' ? 'warning text-dark' : 'danger') + '">' + (source === 'kuwo' ? '酷我' : '网易云') + '</span></td>' +
                    '<td style="width:90px;vertical-align:middle;"><select class="form-select form-select-dark form-select-sm mn-fmt-select" id="atfmt_' + i + '">' + fmtOptions + '</select></td>' +
                    '<td style="width:60px;vertical-align:middle;"><button class="btn btn-sm btn-accent" onclick="MN.downloadAlbumTrack(' + i + ')"><i class="bi bi-download"></i></button></td>' +
                    '</tr>';
            });
            let trackHtmlEnd = '<tr><td colspan="6" class="p-2"><button class="btn btn-outline-accent btn-sm" onclick="MN.downloadAllAlbumTracks()"><i class="bi bi-download"></i> 下载全部</button></td></tr>';
            document.getElementById('albumTrackBody').innerHTML = trackHtml + trackHtmlEnd;
            window._albumTracks = tracks;
            window._albumSource = source;
        } else {
            document.getElementById('albumTrackBody').innerHTML = '<tr><td colspan="6" class="text-muted text-center">暂无歌曲</td></tr>';
            window._albumTracks = [];
        }
    } catch (e) {
        document.getElementById('albumTrackBody').innerHTML = '<tr><td colspan="6" class="text-danger text-center">加载失败: ' + e.message + '</td></tr>';
    }
}

async function downloadAlbumTrack(idx) {
    const tracks = window._albumTracks || [];
    const source = window._albumSource || 'kuwo';
    const track = tracks[idx];
    if (!track) return;
    const fmtSel = document.getElementById('atfmt_' + idx);
    let fmt = 'flac';
    if (fmtSel) {
        fmt = fmtSel.value.split('|')[0];
    }
    const r = await api('/api/download/song', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
            source: source,
            music_id: (track.id || '').toString().replace(/^[^_]+_/, ''),
            title: track.title || track.name || '',
            artist: track.artist || (track.ar && track.ar[0] && track.ar[0].name) || '',
            album: track.album || '',
            cover_url: track.cover || track.pic_url || '',
            format_type: fmt
        })
    });
    if (r.code === 0) {
        showToast('已加入下载队列 (位置: ' + r.data.position_in_queue + ')');
    } else {
        showToast('添加失败: ' + (r.msg || '未知错误'), 'danger');
    }
}

function backToSearch() {
    document.getElementById('onlineArtistDetail').classList.add('d-none');
    document.getElementById('onlineAlbumDetail').classList.add('d-none');
    document.getElementById('onlineBackBtn').classList.add('d-none');
    document.getElementById('onlineSearchResults').classList.remove('d-none');
}

async function downloadAllArtistSongs() {
    const songs = window._artistTopSongs || [];
    const source = window._artistSource || 'kuwo';
    if (songs.length === 0) return;
    let ok = 0, fail = 0;
    showToast('正在加入下载队列...');
    for (let i = 0; i < songs.length; i++) {
        const s = songs[i];
        const fmtSel = document.getElementById('asfmt_' + i);
        let fmt = 'flac';
        if (fmtSel) fmt = fmtSel.value.split('|')[0];
        const r = await api('/api/download/song', {
            method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({
                source: source,
                music_id: (s.id || '').toString().replace(/^[^_]+_/, ''),
                title: s.title || s.name || '', artist: s.artist || '',
                album: s.album || '', cover_url: s.cover || '',
                format_type: fmt
            })
        });
        if (r.code === 0) ok++; else fail++;
    }
    showToast('已加入下载队列: ' + ok + ' 首' + (fail ? ', ' + fail + ' 首失败' : ''));
}

async function downloadAllAlbumTracks() {
    const tracks = window._albumTracks || [];
    const source = window._albumSource || 'kuwo';
    if (tracks.length === 0) return;
    let ok = 0, fail = 0;
    showToast('正在加入下载队列...');
    for (let i = 0; i < tracks.length; i++) {
        const t = tracks[i];
        const fmtSel = document.getElementById('atfmt_' + i);
        let fmt = 'flac';
        if (fmtSel) fmt = fmtSel.value.split('|')[0];
        const r = await api('/api/download/song', {
            method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({
                source: source,
                music_id: (t.id || '').toString().replace(/^[^_]+_/, ''),
                title: t.title || t.name || '', artist: t.artist || '',
                album: t.album || '', cover_url: t.cover || '',
                format_type: fmt
            })
        });
        if (r.code === 0) ok++; else fail++;
    }
    showToast('已加入下载队列: ' + ok + ' 首' + (fail ? ', ' + fail + ' 首失败' : ''));
}

async function downloadSingleSong(idx) {
    const song = onlineSearchResults[idx];
    if (!song) return;
    const fmtSel = document.getElementById('fmt_' + idx + '_0');
    let fmt = 'flac';
    if (fmtSel) {
        fmt = fmtSel.value.split('|')[0];
    }
    const r = await api('/api/download/song', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
            source: song.source,
            music_id: (song.id || '').replace(song.source + '_', ''),
            title: song.title,
            artist: song.artist,
            album: song.album,
            cover_url: song.cover || '',
            format_type: fmt
        })
    });
    if (r.code === 0) {
        showToast('已加入下载队列 (位置: ' + r.data.position_in_queue + ')');
    } else {
        showToast('添加失败: ' + (r.msg || '未知错误'), 'danger');
    }
}

async function downloadSong(idx) {
    const song = onlineDownloadResults[idx];
    if (!song) return;
    const fmtSel = document.getElementById('fmt_' + idx);
    let fmt = 'flac';
    if (fmtSel) {
        const val = fmtSel.value;
        fmt = val.split('|')[0];
    }
    const r = await api('/api/download/song', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
            source: song.source,
            music_id: (song.id || '').replace(song.source + '_', ''),
            title: song.title,
            artist: song.artist,
            album: song.album,
            cover_url: song.cover || '',
            format_type: fmt
        })
    });
    if (r.code === 0) {
        showToast('已加入下载队列 (位置: ' + r.data.position_in_queue + ')');
    } else {
        showToast('添加失败: ' + (r.msg || '未知错误'), 'danger');
    }
}

// ===== 下载管理 =====
let downloadFilterStatus = '';
let downloadPollTimer = null;

function startDownloadPolling() {
    if (downloadPollTimer) return;
    downloadPollTimer = setInterval(refreshDownloadTasks, 3000);
}
function stopDownloadPolling() {
    if (downloadPollTimer) { clearInterval(downloadPollTimer); downloadPollTimer = null; }
}

// 下载任务状态追踪（用于检测任务完成并弹出提示）
let _prevDownloadStatus = {}; // task_id -> previous status

let downloadSourceFilter = '';
let downloadTitleFilter = '';   // R3-20: 标题搜索

function setDownloadTitleFilter(v) {
    downloadTitleFilter = (v || '').trim().toLowerCase();
    refreshDownloadTasks();
}

async function refreshDownloadTasks() {
    const r = await api('/api/download/tasks?status=' + downloadFilterStatus + '&limit=100');
    const data = r.data || {};
    let tasks = data.tasks || [];
    if (downloadSourceFilter) {
        tasks = tasks.filter(t => t.source === downloadSourceFilter);
    }
    if (downloadTitleFilter) {
        // R3-20: 标题搜索
        tasks = tasks.filter(t => (t.title || '').toLowerCase().includes(downloadTitleFilter));
    }
    const stats = data.stats || {};
    // R3-20: 试听按钮需要按 task_id 找回任务信息
    window._downloadTaskMap = {};
    tasks.forEach(t => { window._downloadTaskMap[t.task_id] = t; });

    // 检测刚完成的任务（loading → success/skipped/upgraded）并弹出提示
    for (const t of tasks) {
        const prev = _prevDownloadStatus[t.task_id];
        if (prev === 'loading' && t.status === 'success') {
            showToast(`下载完成: ${t.title}`);
        } else if (prev === 'loading' && t.status === 'upgraded') {
            showToast(`已升级音质: ${t.title}`);
        } else if (prev === 'loading' && t.status === 'skipped') {
            showToast(`已存在且音质达标，已跳过: ${t.title}`);
        } else if (prev === 'loading' && t.status === 'error') {
            showToast(`下载失败: ${t.title}`);
        }
        _prevDownloadStatus[t.task_id] = t.status;
    }

    // 清理已不存在的 task 的状态，避免 _prevDownloadStatus 永不清理
    const _currentTaskIds = new Set(tasks.map(t => t.task_id));
    for (const _id of Object.keys(_prevDownloadStatus)) {
        if (!_currentTaskIds.has(_id)) {
            delete _prevDownloadStatus[_id];
        }
    }

    document.getElementById('statDownloadWaiting').textContent = stats.waiting || 0;
    document.getElementById('statDownloadLoading').textContent = stats.loading || 0;
    document.getElementById('statDownloadSuccess').textContent = stats.success || 0;
    document.getElementById('statDownloadError').textContent = stats.error || 0;
    // O9: 终态补全卡片（老版本 HTML 没有这些节点时静默跳过）
    const setStat = (id, v) => {
        const el = document.getElementById(id);
        if (el) el.textContent = v || 0;
    };
    setStat('statDownloadUpgraded', stats.upgraded);
    setStat('statDownloadSkipped', stats.skipped);
    setStat('statDownloadCanceled', stats.canceled);

    const tb = document.getElementById('downloadTaskTableBody');
    if (tasks.length === 0) {
        // R4-14: 空态给出明确下一步（仅在无筛选时显示"去在线下载"）
        const filtered = downloadFilterStatus || downloadSourceFilter || downloadTitleFilter;
        tb.innerHTML = '<tr><td colspan="7" class="text-center">' +
            '<div class="mn-empty"><i class="bi bi-inbox"></i>' +
            (filtered ? '当前筛选下没有任务' : '暂无下载任务') +
            (filtered ? '' : '<div class="mn-empty-actions">' +
                '<button class="btn btn-sm btn-accent" onclick="MN.goOnlineDownload()"><i class="bi bi-search"></i> 去在线下载</button>' +
                '</div>') +
            '</div></td></tr>';
        return;
    }
    tb.innerHTML = tasks.map(t => {
        const statusBadge = {
            'waiting': '<span class="badge bg-warning text-dark">等待中</span>',
            'loading': '<span class="badge bg-info">下载中</span>',
            'success': '<span class="badge bg-success">已完成</span>',
            'upgraded': '<span class="badge bg-info">已升级</span>',
            'skipped': '<span class="badge bg-secondary">已存在/跳过</span>',
            'error': '<span class="badge bg-danger">失败</span>',
            'canceled': '<span class="badge bg-secondary">已取消</span>',
        }[t.status] || '<span class="badge bg-secondary">' + t.status + '</span>';

        const ops = [];
        if (t.status === 'error') {
            ops.push('<button class="btn btn-sm btn-outline-warning me-1" data-task-id="' + escAttr(t.task_id) + '" onclick="MN.retryDownload(this.dataset.taskId)">重试</button>');
        }
        if (t.status === 'waiting') {
            ops.push('<button class="btn btn-sm btn-outline-secondary me-1" data-task-id="' + escAttr(t.task_id) + '" onclick="MN.cancelDownloadTask(this.dataset.taskId)" title="取消等待"><i class="bi bi-x-lg"></i></button>');
        }
        if (t.status === 'success') {
            // R3-20: 成功行提供试听（复用已有 preview 逻辑）
            ops.push('<button class="btn btn-sm btn-outline-accent me-1" data-task-id="' + escAttr(t.task_id) + '" onclick="MN.previewDownloadTask(this.dataset.taskId)" title="试听"><i class="bi bi-play-fill"></i></button>');
        }
        ops.push('<button class="btn btn-sm btn-outline-danger" data-task-id="' + escAttr(t.task_id) + '" onclick="MN.deleteDownloadTask(this.dataset.taskId)"><i class="bi bi-trash"></i></button>');

        // P1-6: 下载进度（百分比 + 已下载/总量）
        let progressHtml = '';
        const dl = Number(t.downloaded_bytes || 0);
        const tt = Number(t.total_bytes || 0);
        if (t.status === 'loading' && tt > 0) {
            const pct = Math.min(100, Math.round(dl * 100 / tt));
            progressHtml = '<div class="progress mt-1" style="height:4px;background:#181a1f">' +
                '<div class="progress-bar" style="width:' + pct + '%;background:var(--accent)"></div></div>' +
                '<small style="color:#9ca3b0;">' + pct + '% · ' + (dl / 1048576).toFixed(1) + '/' + (tt / 1048576).toFixed(1) + 'MB</small>';
        }
        let errHtml = '';
        if (t.error_msg) {
            errHtml = '<details class="mt-1"><summary class="text-danger small">失败原因</summary>' +
                '<div class="small text-danger" style="white-space:pre-wrap;word-break:break-all;">' +
                escHtml(String(t.error_msg)) + '</div></details>';
        }
        const statusCell = '<td>' + statusBadge + progressHtml + errHtml + '</td>';

        // R3-20: 创建/完成时间
        const createdText = t.created_at ? _fmtShortTs(t.created_at) : '-';
        const doneText = (t.status === 'success' || t.status === 'canceled') && t.updated_at
            ? _fmtShortTs(t.updated_at) : '';

        return '<tr style="vertical-align:middle;">' +
            '<td class="small"><code>' + (t.task_id || '').substring(0, 12) + '</code>' +
                '<div class="text-muted" style="font-size:10px;">创建 ' + escHtml(createdText) + '</div>' +
                (doneText ? '<div class="text-success" style="font-size:10px;">完成 ' + escHtml(doneText) + '</div>' : '') +
            '</td>' +
            '<td>' + escHtml(t.title) + '</td>' +
            '<td class="small">' + escHtml(t.artist || '-') + '</td>' +
            '<td>' + (t.source === 'kuwo' ? '<span class="badge bg-warning text-dark">酷我</span>' : '<span class="badge bg-danger">网易云</span>') + '</td>' +
            '<td><span class="badge bg-info">' + escHtml((t.format_type || '').toUpperCase()) + '</span></td>' +
            statusCell +
            '<td><div class="d-flex gap-1">' + ops.join(' ') + '</div></td>' +
            '</tr>';
    }).join('');
}

function _fmtShortTs(ts) {
    const n = Number(ts);
    if (!n) return '-';
    try {
        return new Date(n * 1000).toLocaleString('zh-CN', {
            month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit'
        });
    } catch (e) { return '-'; }
}

// R3-20: 已下载任务试听（复用 preview 播放器）
async function previewDownloadTask(taskId) {
    const t = (window._downloadTaskMap || {})[taskId];
    if (!t) { showToast('任务信息已失效，请刷新', 'danger'); return; }
    if (!songsCache.length) {
        // 未访问过音乐库时补一次曲库列表，便于按 filepath 找到索引
        const r = await api('/api/music/songs?limit=' + SONG_FETCH_LIMIT);
        songsCache = (r.data?.songs || []).map((s, i) => ({...s, _idx: i}));
        _localSongKeys = null;
    }
    const song = (songsCache || []).find(s => s.filepath === t.file_path);
    if (!song || song._idx === undefined) {
        showToast('曲库中未找到该文件，请先扫描音乐库', 'danger');
        return;
    }
    if (!previewAudio) previewAudio = new Audio();
    previewAudio.dataset.key = 'dl_' + taskId;
    previewAudio.src = '/api/music/play/' + song._idx + '?transcode=1';
    if (previewStopTimer) clearTimeout(previewStopTimer);
    previewAudio.play()
        .then(() => showToast('试听中：' + (t.title || '')))
        .catch(() => showToast('浏览器无法播放该格式（可下载后收听）', 'danger'));
    previewStopTimer = setTimeout(() => {
        if (previewAudio && previewAudio.dataset.key === 'dl_' + taskId && !previewAudio.paused) {
            previewAudio.pause();
            showToast('试听结束');
        }
    }, 30000);
}

// N-16: 显式接收 event，兼容 Firefox（不再依赖全局 event）
function filterDownloadTasks(status, evt) {
    downloadFilterStatus = status;
    document.querySelectorAll('#page-download-manager [data-dlfilter]').forEach(b => b.classList.remove('active'));
    let target = evt && evt.target ? evt.target : null;
    if (target && target.closest) target = target.closest('[data-dlfilter]');
    if (!target) {
        target = document.querySelector('#page-download-manager [data-dlfilter="' + (status || '') + '"]');
    }
    if (target) target.classList.add('active');
    refreshDownloadTasks();
}

async function retryDownload(taskId) {
    const r = await api('/api/download/tasks/' + taskId + '/retry', {method: 'POST'});
    if (r.code === 0) {
        showToast('已重新加入队列');
        refreshDownloadTasks();
    } else {
        showToast('重试失败: ' + r.msg, 'danger');
    }
}

async function deleteDownloadTask(taskId) {
    if (!confirm('确定要删除这个下载任务吗？')) return;
    const r = await api('/api/download/tasks/' + taskId, {method: 'DELETE'});
    if (r.code === 0) {
        refreshDownloadTasks();
    }
}

async function cancelDownloadTask(taskId) {
    const r = await api('/api/download/tasks/' + encodeURIComponent(taskId) + '/cancel', {method: 'POST'});
    if (r.code === 0) {
        showToast('已取消');
        refreshDownloadTasks();
    } else {
        showToast(r.msg || '取消失败', 'danger');
    }
}

async function retryAllFailed() {
    if (!confirm('确定要重试所有失败任务吗？')) return;
    const r = await api('/api/download/tasks/retry_failed', {method: 'POST'});
    if (r.code === 0) {
        showToast('已重新入队 ' + (r.data.count || 0) + ' 个任务');
        refreshDownloadTasks();
    } else {
        showToast(r.msg || '操作失败', 'danger');
    }
}

async function clearDownloadTasks(status) {
    // N-8: canceled / all 也是合法清理范围（后端已支持）
    const labelMap = {
        error: '失败', canceled: '已取消', all: '全部已完成/失败/已取消', success: '已完成',
    };
    const label = labelMap[status] || '已完成';
    if (!confirm('确定要清空' + label + '的任务吗？')) return;
    const r = await api('/api/download/tasks/clear?status=' + (status || 'success'), {method: 'POST'});
    if (r.code === 0) {
        refreshDownloadTasks();
    } else {
        showToast(r.msg || '清空失败', 'danger');
    }
}

// ===== 歌单监听 =====
async function refreshPlaylistSync() {
    const r = await api('/api/playlist-sync');
    const playlists = r.data || [];
    const tb = document.getElementById('syncPlaylistTableBody');
    if (playlists.length === 0) {
        tb.innerHTML = '<tr><td colspan="5" class="text-muted text-center">暂无监听歌单</td></tr>';
        return;
    }
    tb.innerHTML = playlists.map((pl, i) => {
        const sourceBadge = pl.source === 'netease' ? '<span class="badge bg-danger">网易云</span>' : '<span class="badge bg-secondary">' + escHtml(pl.source) + '</span>';
        // P2-7: 最近同步时间线
        let lastSync = '<span class="text-muted small">从未同步</span>';
        if (pl.last_sync_at) {
            lastSync = '<span class="small" style="color:#c8ccd4;">' +
                new Date(pl.last_sync_at * 1000).toLocaleString('zh-CN') +
                (pl.last_sync_new !== undefined ? '（新增 ' + pl.last_sync_new + '）' : '') + '</span>';
        }
        return '<tr>' +
            '<td style="vertical-align:middle;">' + sourceBadge + '</td>' +
            '<td style="vertical-align:middle;"><strong>' + escHtml(pl.name) + '</strong></td>' +
            '<td style="vertical-align:middle;">' + (pl.track_count || '?') + '</td>' +
            '<td style="vertical-align:middle;">' + (pl.synced_count || 0) + '</td>' +
            '<td style="vertical-align:middle;">' + lastSync + '</td>' +
            '<td style="vertical-align:middle;">' +
                '<button class="btn btn-sm btn-accent me-1" data-source="' + escAttr(pl.source) + '" data-id="' + escAttr(pl.id) + '" onclick="MN.syncPlaylistNow(this.dataset.source, this.dataset.id)"><i class="bi bi-arrow-repeat"></i> 同步</button>' +
                '<button class="btn btn-sm btn-outline-danger" data-source="' + escAttr(pl.source) + '" data-id="' + escAttr(pl.id) + '" onclick="MN.removePlaylistSync(this.dataset.source, this.dataset.id)"><i class="bi bi-trash"></i></button>' +
            '</td>' +
            '</tr>';
    }).join('');
}

async function addPlaylistSync() {
    const url = document.getElementById('syncPlaylistUrl').value.trim();
    if (!url) { showToast('请输入歌单链接或ID', 'danger'); return; }
    const source = document.getElementById('syncSourceSelect').value;
    const btn = document.getElementById('btnAddPlaylistSync');
    btn.disabled = true;
    btn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span> 验证中...';
    const r = await api('/api/playlist-sync', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({source: source, url: url})
    });
    btn.disabled = false;
    btn.innerHTML = '<i class="bi bi-plus-lg"></i> 添加';
    if (r.code === 0) {
        document.getElementById('syncPlaylistUrl').value = '';
        showToast('已添加歌单: ' + r.data.name);
        refreshPlaylistSync();
    } else {
        showToast('添加失败: ' + (r.msg || '未知错误'), 'danger');
    }
}

async function syncPlaylistNow(source, id) {
    const r = await api('/api/playlist-sync/' + encodeURIComponent(source) + '/' + encodeURIComponent(id) + '/refresh', {method: 'POST'});
    if (r.code === 0) {
        showToast('同步完成: 新增 ' + r.data.new_tracks + ' 首待下载');
        refreshPlaylistSync();
    } else {
        showToast('同步失败: ' + (r.msg || '未知错误'), 'danger');
    }
}

async function removePlaylistSync(source, id) {
    if (!confirm('确定要移除这个歌单监听吗？')) return;
    const r = await api('/api/playlist-sync/' + encodeURIComponent(source) + '/' + encodeURIComponent(id), {method: 'DELETE'});
    if (r.code === 0) {
        refreshPlaylistSync();
    } else {
        showToast(r.msg || '移除失败', 'danger');
    }
}

// ===== Cookie 验证 =====
function toggleCookieHelp() {
    const el = document.getElementById('cookieHelpText');
    el.classList.toggle('d-none');
}

async function verifyNeteaseCookie() {
    const cookie = document.getElementById('cfgNeteaseCookie').value.trim();
    // S-2: 输入框为空但已配置 Cookie 时，直接验证服务端已保存的 Cookie
    if (!cookie && !neteaseCookieConfigured) { showToast('请输入 Cookie', 'danger'); return; }
    const btn = document.getElementById('btnVerifyCookie');
    btn.disabled = true;
    btn.textContent = '验证中...';
    const r = await api('/api/netease/verify-cookie', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({cookie: cookie})
    });
    btn.disabled = false;
    btn.textContent = '验证';
    const status = document.getElementById('cookieStatusText');
    if (r.code === 0) {
        status.textContent = '✓ Cookie 有效';
        status.className = 'text-success small';
    } else {
        status.textContent = '✗ ' + (r.msg || 'Cookie 无效');
        status.className = 'text-danger small';
    }
}

// ===== 初始化 =====
// ===== R6-C1: 消费后端 SSE（下载完成/设备离线即时提示；失败回退现有轮询） =====
let _eventSource = null;
let _eventSourceFails = 0;

function handleRealtimeEvent(item) {
    const ev = item && item.event;
    if (!ev) return;
    if (ev === 'download') {
        if (item.status === 'success' || item.status === 'upgraded') showToast('下载任务已完成');
        else if (item.status === 'error') showToast('有下载任务失败，请到下载管理查看', 'danger');
        refreshDownloadTasks();
        refreshDashboardExtra();
    } else if (ev === 'download_start') {
        refreshDownloadTasks();
    } else if (ev === 'device_offline') {
        showToast('音箱离线：' + (item.reason || '连接中断'), 'danger');
        refreshDevices();
    }
}

function initEventStream() {
    if (typeof EventSource === 'undefined') return;
    if (_eventSource) { try { _eventSource.close(); } catch (e) { /* 忽略 */ } }
    try {
        _eventSource = new EventSource('/api/events/stream');
        _eventSource.onopen = () => { _eventSourceFails = 0; };
        _eventSource.onmessage = (ev) => {
            _eventSourceFails = 0;
            let item = null;
            try { item = JSON.parse(ev.data); } catch (e) { return; }
            handleRealtimeEvent(item);
        };
        // 浏览器会自动重连；连续 3 次失败才放弃并保留原有 3~5s 轮询兜底
        _eventSource.onerror = () => {
            _eventSourceFails += 1;
            if (_eventSourceFails < 3) return;
            try { _eventSource.close(); } catch (e) { /* 忽略 */ }
            _eventSource = null;
        };
    } catch (e) { /* 浏览器不支持时忽略 */ }
}

// ===== R3-26: 内网部署提示 =====
// 注意：常量必须在 init() 首次使用之前初始化（const 存在 TDZ，放到文件末尾会在首屏报 ReferenceError）
const INTRANET_TIP_KEY = 'musicnest_intranetTipAck';

async function init() {
    // R3-26: 首次访问提示内网使用限制
    try {
        if (!localStorage.getItem(INTRANET_TIP_KEY)) showIntranetTip();
    } catch (e) { /* 忽略 */ }
    await refreshDashboard();
    await refreshVersion();  // 页面加载时获取实时版本号
    // 检查播放器状态，恢复底栏显示
    await fetchPlayerState();
    // 恢复本地存储的筛选设置
    const savedView = localStorage.getItem("musicnest_currentView");
    if (savedView) setSongView(savedView);
    // R3-07: 不再自动恢复上次搜索关键词，避免刷新后被隐藏的过滤条件误导
    try { localStorage.removeItem("musicnest_searchKeyword"); } catch (e) { /* 忽略 */ }
    const savedAlbumSort = localStorage.getItem("musicnest_albumSortBy");
    if (savedAlbumSort) { document.getElementById("albumSortSelect").value = savedAlbumSort; renderAlbumGrid(); }
    // 定时刷新仪表盘
    setInterval(() => {
        if (document.getElementById('page-dashboard').classList.contains('active')) {
            refreshDashboard();
        }
    }, 5000);
    // 定时刷新播放器状态
    setInterval(async () => {
        await fetchPlayerState();
    }, 5000);
    // P2-2 / P1-7 / P1-8: 设备选择、收藏状态、本机播放按钮
    // B6: 注册 PWA service worker（仅 https/localhost 生效，失败静默）
    if ('serviceWorker' in navigator) {
        navigator.serviceWorker.register('/sw.js').catch(() => { /* 忽略 */ });
    }
    refreshPlayerDeviceSelect();
    refreshFavoritePaths();
    updateLocalPlayButton();
    if (localPlaybackEnabled) updateLocalPlayButton();
    // R5-A2/O13: 拉取音源能力表（失败静默，保持内置兜底）
    loadProviderCaps();
    // R6-C1: 订阅 SSE，下载完成/设备离线即时提示（失败自动回退轮询）
    initEventStream();
}

init();

async function renderArtistList(kw) {
    kw = (kw || '').toLowerCase().trim();
    // 仅在缓存为空时拉取（删除歌手后会清空缓存触发重新拉取）
    if (allArtistsCache.length === 0) {
        const r = await api('/api/music/artists');
        allArtistsCache = r.data || [];
    }
    let artists = [...allArtistsCache];
    // 应用搜索过滤
    if (kw) {
        artists = artists.filter(a => (a.name || '').toLowerCase().includes(kw));
    }
    // R3-07: 计数改为「筛选 N / 共 M」
    document.getElementById('artistCount').textContent = kw
        ? `筛选 ${artists.length} / 共 ${allArtistsCache.length}`
        : '共 ' + artists.length + ' 个';
    if (!artists.length) {
        document.getElementById('artistGridView').innerHTML = _musicEmptyStateBlock();
        return;
    }
    const sort = document.getElementById('artistSortSelect').value;
    if (sort === 'name-desc') artists.sort((a,b) => b.name.localeCompare(a.name));
    else if (sort === 'songs-desc') artists.sort((a,b) => b.song_count - a.song_count);
    else artists.sort((a,b) => a.name.localeCompare(b.name));
    document.getElementById('artistGridView').innerHTML = artists.map(a => {
        // 始终通过 API 获取封面（后端会 fallback 到 vinyl.svg）
        const coverUrl = '/api/music/artist_cover?artist=' + encodeURIComponent(a.name);
        return '<div class="col"><div class="album-card card-dark h-100 text-center p-3" style="cursor:pointer;" data-name="' + escAttr(a.name) + '" onclick="MN.showArtistSongs(this.dataset.name)">'
            + '<img src="' + coverUrl + '" style="width:160px;height:160px;border-radius:50%;object-fit:cover;margin:0 auto 8px;" onerror="this.src=\'/static/vinyl.svg\'">'
            + '<div style="font-size:14px;color:#fff;font-weight:500;">' + escHtml(a.name) + '</div>'
            + '<small class="text-muted">' + a.song_count + ' 首歌曲</small>'
            + '<div class="mt-2 d-flex gap-1 justify-content-center align-items-center">'
            + '<button class="btn btn-sm btn-accent" data-name="' + escAttr(a.name) + '" onclick="event.stopPropagation();MN.playArtistSongs(this.dataset.name)" title="播放该歌手所有歌曲"><i class="bi bi-play-fill"></i> 播放全部</button>'
            + '<button class="btn btn-sm btn-outline-accent" data-name="' + escAttr(a.name) + '" onclick="event.stopPropagation();MN.toggleFavoriteEntity(\'artist\', this.dataset.name)" title="收藏歌手"><i class="bi ' + (_isFavoriteEntity('artist', a.name) ? 'bi-heart-fill' : 'bi-heart') + '" style="' + (_isFavoriteEntity('artist', a.name) ? 'color:#ef4444;' : '') + '"></i></button>'
            + '<button class="btn btn-sm btn-outline-danger" data-name="' + escAttr(a.name) + '" onclick="event.stopPropagation();MN.deleteArtist(this.dataset.name)"><i class="bi bi-trash"></i></button>'
            + '</div></div></div>';
    }).join('');
}

async function playArtistSongs(name) {
    // 获取该歌手的所有歌曲
    const r = await api('/api/music/songs?limit=' + SONG_FETCH_LIMIT);
    const allSongs = (r.data && r.data.songs) || [];
    const artistSongs = allSongs.filter(s => s.artist === name);
    if (artistSongs.length === 0) {
        showToast('未找到该歌手的歌曲', 'danger');
        return;
    }
    playSongByList(artistSongs, 0);
}

// ===== P2-3: 元数据编辑 =====
let _editingMetadataPath = '';

function showMetadataEditor(filepath) {
    const song = (songsCache || []).find(s => s.filepath === filepath);
    if (!song) { showToast('未找到歌曲信息', 'danger'); return; }
    _editingMetadataPath = filepath;
    document.getElementById('metaTitle').value = song.title || '';
    document.getElementById('metaArtist').value = song.artist || '';
    document.getElementById('metaAlbum').value = song.album || '';
    document.getElementById('metaFetchCover').checked = true;
    const modalEl = document.getElementById('metadataModal');
    bootstrap.Modal.getOrCreateInstance(modalEl).show();
}

async function saveMetadata() {
    if (!_editingMetadataPath) return;
    const btn = document.getElementById('btnSaveMetadata');
    btn.disabled = true;
    btn.textContent = '保存中...';
    const r = await api('/api/music/metadata', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
            filepath: _editingMetadataPath,
            title: document.getElementById('metaTitle').value.trim(),
            artist: document.getElementById('metaArtist').value.trim(),
            album: document.getElementById('metaAlbum').value.trim(),
            fetch_cover: document.getElementById('metaFetchCover').checked,
        })
    });
    btn.disabled = false;
    btn.textContent = '保存';
    if (r.code === 0) {
        bootstrap.Modal.getOrCreateInstance(document.getElementById('metadataModal')).hide();
        showToast('歌曲信息已更新');
        await loadSongList();
    } else {
        showToast('保存失败: ' + (r.msg || '未知错误'), 'danger');
    }
}

// R3-23: 删除前统计影响面（文件数 + 目录）
function _deleteImpact(songs) {
    const list = songs || [];
    const dirs = Array.from(new Set(list.map(s => {
        const fp = s.filepath || '';
        const i = fp.lastIndexOf('/');
        return i > 0 ? fp.slice(0, i) : fp;
    }).filter(Boolean)));
    return {count: list.length, dirs: dirs};
}

function _deleteImpactText(impact) {
    const dirText = impact.dirs.length
        ? (impact.dirs.length === 1 ? impact.dirs[0] : impact.dirs.slice(0, 3).join('、') + (impact.dirs.length > 3 ? ' 等 ' + impact.dirs.length + ' 个目录' : ''))
        : '-';
    return '将删除 ' + impact.count + ' 个文件\n目录：' + dirText + '\n（歌词等同名文件也会删除，操作不可恢复）';
}

async function deleteSong(filepath) {
    const song = (songsCache || []).find(s => s.filepath === filepath);
    const impact = _deleteImpact(song ? [song] : []);
    if (!confirm('确定要删除这首歌曲吗？\n\n' + _deleteImpactText(impact))) return;
    // 后端删除接口已改为按 filepath 定位（DELETE /api/music/song）
    const r = await api('/api/music/song', {
        method: 'DELETE',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({filepath: filepath})
    });
    if (r.code === 0) {
        showToast('已删除');
        currentPage = 1;
        loadSongList();
    } else showToast('删除失败: ' + (r.msg || '未知错误'), 'danger');
}

async function deleteArtist(name) {
    const songs = (songsCache || []).filter(s => (s.artist || '') === name);
    const impact = _deleteImpact(songs);
    if (!confirm('确定要删除歌手 "' + name + '" 及其所有歌曲吗？\n\n' + _deleteImpactText(impact))) return;
    const r = await api('/api/music/artist/' + encodeURIComponent(name) + '/delete', {method: 'POST'});
    if (r.code === 0) {
        showToast(r.msg);
        allArtistsCache = []; // 清空缓存，下次渲染时重新拉取
        renderArtistList(document.getElementById('searchKeyword').value);
        loadSongList();
    } else showToast('删除失败: ' + (r.msg || '未知错误'), 'danger');
}

async function deleteAlbum(albumName, artistName) {
    const album = decodeURIComponent(albumName);
    const artist = decodeURIComponent(artistName);
    const songs = (songsCache || []).filter(s =>
        (s.album || '未知专辑') === album && (s.artist || '') === artist);
    const impact = _deleteImpact(songs);
    if (!confirm('确定要删除专辑 "' + album + '" 的所有歌曲吗？\n\n' + _deleteImpactText(impact))) return;
    const r = await api('/api/music/album/' + albumName + '/' + artistName + '/delete', {method: 'POST'});
    if (r.code === 0) {
        showToast(r.msg);
        setSongView('grid');
        loadSongList();
    } else showToast('删除失败: ' + (r.msg || '未知错误'), 'danger');
}

// ===== R3-26: 内网部署提示（实现在 init 之前，见 INTRANET_TIP_KEY 定义）=====

function showIntranetTip() {
    const el = document.getElementById('intranetTip');
    if (el) el.classList.remove('d-none');
}

function dismissIntranetTip() {
    try { localStorage.setItem(INTRANET_TIP_KEY, '1'); } catch (e) { /* 忽略 */ }
    const el = document.getElementById('intranetTip');
    if (el) el.classList.add('d-none');
}

// ===== P2-9：窄屏列表卡片化 =====
// 桌面端保持表格；窄屏（<=767.98px）由 CSS 把 tr 变卡片、td 变「标签 : 值」。
// 标签从表头自动生成并写入 data-label，避免在各渲染函数里逐处硬编码。
function _labelTableRows(table) {
    const headers = Array.from(table.querySelectorAll('thead th')).map(th => th.textContent.trim());
    table.querySelectorAll('tbody tr').forEach(tr => {
        Array.from(tr.children).forEach((td, i) => {
            if (td.hasAttribute('colspan') || !headers[i]) td.removeAttribute('data-label');
            else td.setAttribute('data-label', headers[i]);
        });
    });
}

function decorateCardTables() {
    document.querySelectorAll('table.mn-cards').forEach(_labelTableRows);
}

function initCardTables() {
    decorateCardTables();
    const observer = new MutationObserver(mutations => {
        const touched = new Set();
        mutations.forEach(m => {
            let node = m.target;
            if (node.nodeType === Node.TEXT_NODE) node = node.parentNode;
            const table = node && node.closest ? node.closest('table.mn-cards') : null;
            if (table) touched.add(table);
        });
        touched.forEach(_labelTableRows);
    });
    document.querySelectorAll('table.mn-cards tbody').forEach(tbody => {
        observer.observe(tbody, { childList: true, subtree: true });
    });
}

initCardTables();

// ===== P2-10：内联事件桥接 =====
// 模板中的 onclick/onchange 等属性在全局作用域求值，这里把模块内函数集中挂到 window.MN，
// 避免过去"顶层函数直接暴露到 window 后互相覆盖"的隐患。
const MN = {
    addPlaylistSync,
    addToPlaylist,
    addVoiceKw,
    backToSearch,
    cancelDownloadTask,
    cancelEditVoiceCmd,
    cancelNewVoiceCmd,
    cancelSleepTimer,
    changeAlbumPageSize,
    changePageSize,
    changePreferredDevice,
    checkUpdate,
    clearDownloadTasks,
    createAlarm,
    createPlaylist,
    deleteAlarm,
    deleteAlbum,
    deleteArtist,
    deleteDownloadTask,
    deletePlaylist,
    deleteSong,
    deleteVoiceCmd,
    doPasswordLogin,
    downloadAlbumTrack,
    downloadAllAlbumTracks,
    downloadAllArtistSongs,
    downloadArtistSong,
    downloadGroupItem,
    editVoiceCmd,
    exportConfig,
    exportBackup,
    importBackup,
    loadDuplicates,
    loadMoreOnlineSearch,
    loadSmartPlaylists,
    showSmartPlaylistEditor,
    hideSmartPlaylistEditor,
    saveSmartPlaylist,
    editSmartPlaylist,
    playSmartPlaylist,
    deleteSmartPlaylist,
    toggleFavoriteEntity,
    filterDownloadTasks,
    filterSongs,
    getQRCode,
    goToAlbumPage,
    goToSongPage,
    hideAlarmEditor,
    hidePasswordLogin,
    importConfig,
    logoutMiot,
    navTo,
    nudgeLyricsOffset,
    onConfigFieldChanged,
    openAlbum,
    openArtist,
    playAlbumSongs,
    playArtistSongs,
    playPlaylistSongs,
    playSong,
    playSongFromList,
    playerCycleMode,
    playerNext,
    playerPrev,
    playerSetVolume,
    playerToggle,
    playlistClear,
    playlistInsertNext,
    playlistPlaySong,
    playlistRemoveAt,
    previewOnlineSong,
    refreshDashboard,
    refreshDevices,
    refreshDownloadTasks,
    refreshPlaylistSync,
    removePlaylistSync,
    removeSongFromPlaylist,
    removeVoiceKw,
    renamePlaylist,
    renderAlbumGrid,
    renderArtistList,
    resetVoiceCmds,
    retryAllFailed,
    retryDownload,
    saveConfig,
    saveMetadata,
    saveNewVoiceCmd,
    saveVoiceCmd,
    scanMusic,
    searchOnline,
    seekProgress,
    useOnlySource,
    setAlarmDays,
    setCustomTimer,
    setDefaultParam,
    setMusicView,
    setSleepTimer,
    setSmartTimer,
    setSongView,
    showAddAlarm,
    showAddToPlaylist,
    showAddVoiceCmd,
    showAlbumSongs,
    showArtistSongs,
    showLogs,
    showMetadataEditor,
    showSongLyrics,
    showPasswordLogin,
    sortSongs,
    startSeekDrag,
    switchSearchType,
    syncPlaylistNow,
    toggleCookieHelp,
    toggleDeviceSelect,
    toggleFavoriteCurrent,
    toggleFavoriteRow,
    toggleLocalPlayback,
    toggleLyrics,
    toggleMobileSidebar,
    togglePlaylist,
    togglePlaylistBody,
    toggleTimerPopup,
    verifyNeteaseCookie,
    // ===== R3 新增（移动播放器 / 设备 / 诊断 / 设置 / 搜索 / 下载 / 提示）=====
    clearSearch,
    clearSearchHistory,
    copyDiagnostics,
    detectServerHost,
    dismissIntranetTip,
    filterVoiceCmds,
    goOnlineDownload,
    hideSearchHistoryDelayed,
    playAllFiltered,
    previewDownloadTask,
    refreshDiagnostics,
    refreshEvents,
    rescanDevices,
    setDownloadTitleFilter,
    showIntranetTip,
    showSearchHistory,
    shuffleFiltered,
    testServerHost,
    toggleAllDevices,
    toggleMobilePlayerMore,
    toggleMusicMore,
    useSearchHistory,
    // ===== 第四轮新增（设备 / 扫描 / 搜索）=====
    cancelScan,
    cancelOnlineSearch,
    downloadGroup,
    renameDevice,
    selectGroupVersion,
    selectSongSource,
    stopTestPlay,
    testPlayDevice,
    runVoiceTest,
    refreshVoiceMisses,
    addVoiceMissKeyword,
    importM3U,
};
MN.setDownloadSourceFilter = function (v) { downloadSourceFilter = v; };
window.MN = MN;
