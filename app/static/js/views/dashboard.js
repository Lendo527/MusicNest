/* MusicNest 前端模块（R6-A11 拆分，行为不变） */
import { api } from '../core/api.js';
import { escHtml, formatTs } from '../core/ui.js';

// ===== 仪表盘 =====
/**
 * R3-11: 顶栏状态点聚合「对话监控 / 小米 token / 设备勾选」三项
 * 绿 = 全正常；黄 = 有可自愈的异常；红 = 服务未运行或 token 失效
 */
export function updateStatusDot(status, monitorStatus, healthR, devR) {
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

export async function refreshDashboard() {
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

export async function refreshDashboardExtra() {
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
