/* MusicNest 前端模块（R6-A11 拆分，行为不变） */
import { api } from '../core/api.js';
import { escHtml, showToast } from '../core/ui.js';
import { escAttr, refreshPlayerDeviceSelect } from './music.js';

// ===== 设备管理 =====
export async function checkAuthStatus() {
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

export let qrPollTimer = null;
export let qrPollData = null;  // { lp_url, device_id }

export async function getQRCode() {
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

export async function pollQRStatus() {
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

export async function logoutMiot() {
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
export function updateDeviceEnableBanner(devices) {
    const el = document.getElementById('deviceEnableBanner');
    if (!el) return;
    const list = devices || [];
    const enabled = list.filter(d => d.selected).length;
    el.classList.toggle('d-none', enabled > 0);
}

export async function refreshDevices() {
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
    // R6-B9: 设备启停变化会影响多房间分组可用设备
    refreshMultiroom();
}

// R4-11: 设备试播 / 停止 / 重命名
export async function testPlayDevice(deviceId) {
    const r = await api('/api/devices/test_play', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({device_id: deviceId})
    });
    if (r.code === 0) showToast('正在试播 3 秒...');
    else showToast('试播失败: ' + (r.msg || '未知错误'), 'danger');
}

export async function stopTestPlay(deviceId) {
    const r = await api('/api/devices/test_play/stop', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({device_id: deviceId})
    });
    showToast(r.code === 0 ? '已停止' : ('停止失败: ' + (r.msg || '未知错误')), r.code === 0 ? 'success' : 'danger');
}

export async function renameDevice(deviceId, currentAlias) {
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
export async function toggleAllDevices(checked) {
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

export async function toggleDeviceSelect(cb) {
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
    // R6-B9: 勾选变化后刷新多房间可用设备
    refreshMultiroom();
}

// A9: 最近事件时间线（拦截/下载/异常）
export async function refreshEvents() {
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
export async function rescanDevices() {
    showToast('正在重新扫描设备...');
    await checkAuthStatus();
    await refreshDevices();
}

export function _fmtClock(ts) {
    if (!ts) return '-';
    try {
        return new Date(ts * 1000).toLocaleTimeString('zh-CN');
    } catch (e) { return '-'; }
}

export async function refreshDiagnostics() {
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

export function renderDiagnostics(data) {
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

export function _diagnosticsText() {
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

export async function copyDiagnostics() {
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

export function setQrPollTimer(v) { qrPollTimer = v; }

export function setQrPollData(v) { qrPollData = v; }

// ===== R6-B9: 多房间同步（multiroom_enabled=false 时整卡隐藏） =====
export let mrEditing = null;  // {id, name, devices}

function _mrDeviceName(deviceId, alias) {
    const d = (window._devices || []).find(x => x.deviceID === deviceId);
    return (d && (d.display_name || d.name)) || alias || (String(deviceId || '').slice(0, 12) + '...');
}

function _mrGroupDevices(groups, exceptId) {
    const used = new Set();
    (groups || []).forEach(g => {
        if (exceptId && g.id === exceptId) return;
        (g.devices || []).forEach(d => used.add(d));
    });
    return used;
}

function _renderMultiroomDeviceChecks(groups) {
    const box = document.getElementById('multiroomDeviceChecks');
    if (!box) return;
    let list = (window._devices || []).filter(d => d.selected);
    if (!list.length) {
        // 设备页列表尚未加载时，用状态接口返回的已启用设备兜底
        list = ((window._multiroom || {}).devices || []).map(d => ({
            deviceID: d.device_id,
            display_name: d.alias || String(d.device_id || '').slice(0, 12),
            selected: true
        }));
    }
    if (!list.length) {
        box.innerHTML = '<span class="text-warning">暂无已启用设备（请先在上方勾选设备）</span>';
        return;
    }
    const used = _mrGroupDevices(groups, mrEditing && mrEditing.id);
    const checked = new Set((mrEditing && mrEditing.devices) || []);
    box.innerHTML = list.map(d => {
        const did = d.deviceID;
        const taken = used.has(did);
        return '<label class="form-check form-check-inline mb-0">'
            + '<input class="form-check-input mr-device-check" type="checkbox" value="' + escAttr(did) + '"'
            + ((checked.has(did) || (!mrEditing && !taken)) ? ' checked' : '')
            + (taken ? ' disabled' : '') + '>'
            + '<span class="form-check-label">' + escHtml(d.display_name || d.name || did.slice(0, 12)) + '</span>'
            + '</label>';
    }).join('');
}

function _mrStateRow(groupId, st) {
    const playing = !!st.is_playing;
    const badge = playing
        ? '<span class="badge bg-success">播放中</span>'
        : '<span class="badge bg-secondary">' + (st.current_index !== null && st.current_index !== undefined ? '暂停' : '空闲') + '</span>';
    const song = st.title
        ? escHtml(st.title) + (st.artist ? ' · ' + escHtml(st.artist) : '')
        : '<span class="text-muted">未播放</span>';
    const dur = st.duration > 0 ? (st.position + '/' + st.duration + 's') : (st.position + 's');
    const intercept = st.intercept_count
        ? '<span class="text-warning">拦截 ' + st.intercept_count + ' 次'
            + (st.last_intercept_at ? '（' + _fmtClock(st.last_intercept_at) + '）' : '') + '</span>'
        : '';
    return '<div class="d-flex flex-wrap align-items-center gap-2 py-1" style="border-bottom:1px solid var(--border-color);">'
        + '<span class="text-truncate" style="min-width:90px;">' + escHtml(_mrDeviceName(st.device_id, st.alias)) + '</span>'
        + badge
        + '<span class="text-truncate flex-grow-1">' + song + '</span>'
        + '<span class="text-muted">音量 ' + (st.volume ?? '-') + '</span>'
        + '<span class="text-muted">' + dur + '</span>'
        + intercept
        + '<button class="btn btn-outline-secondary btn-sm" onclick="MN.multiroomStopDevice(\''
            + escAttr(groupId) + '\',\'' + escAttr(st.device_id) + '\')" title="只停这台设备">'
            + '<i class="bi bi-stop-fill"></i></button>'
        + (st.last_error ? '<span class="text-danger small">' + escHtml(st.last_error) + '</span>' : '')
        + '</div>';
}

function _renderMultiroomGroups(groups) {
    const el = document.getElementById('multiroomGroups');
    if (!el) return;
    if (!groups.length) {
        el.innerHTML = '<span class="text-muted">暂无分组（左侧勾选设备并保存即可创建）</span>';
        return;
    }
    el.innerHTML = groups.map(g => {
        const states = g.states || [];
        const vol = (states.find(s => s.volume !== undefined && s.volume !== null) || {}).volume ?? 50;
        return '<div class="card-dark p-2 mb-2" style="background:var(--bg-tertiary);">'
            + '<div class="d-flex justify-content-between align-items-center flex-wrap gap-1 mb-1">'
            + '<strong>' + escHtml(g.name) + '</strong>'
            + '<span class="d-flex flex-wrap gap-1">'
            + '<button class="btn btn-accent btn-sm" onclick="MN.multiroomPlay(\'' + escAttr(g.id) + '\')"><i class="bi bi-play-fill"></i> 播放</button>'
            + '<button class="btn btn-outline-accent btn-sm" onclick="MN.multiroomPause(\'' + escAttr(g.id) + '\')"><i class="bi bi-pause-fill"></i> 暂停</button>'
            + '<button class="btn btn-outline-secondary btn-sm" onclick="MN.multiroomStop(\'' + escAttr(g.id) + '\')"><i class="bi bi-stop-fill"></i> 停止</button>'
            + '<button class="btn btn-outline-secondary btn-sm" onclick="MN.editMultiroomGroup(\'' + escAttr(g.id) + '\')"><i class="bi bi-pencil"></i></button>'
            + '<button class="btn btn-outline-danger btn-sm" onclick="MN.deleteMultiroomGroup(\'' + escAttr(g.id) + '\')"><i class="bi bi-trash"></i></button>'
            + '</span></div>'
            + '<div class="d-flex flex-wrap gap-1 align-items-center mb-2">'
            + '<input type="number" class="form-control form-control-dark form-control-sm" style="width:80px;" id="mrVol_' + escAttr(g.id) + '" min="0" max="100" step="1" value="' + vol + '">'
            + '<button class="btn btn-outline-accent btn-sm" onclick="MN.multiroomSetVolume(\'' + escAttr(g.id) + '\')">同步音量</button>'
            + '<input type="number" class="form-control form-control-dark form-control-sm" style="width:90px;" id="mrSeek_' + escAttr(g.id) + '" min="0" step="1" value="0">'
            + '<button class="btn btn-outline-accent btn-sm" onclick="MN.multiroomSetSeek(\'' + escAttr(g.id) + '\')">同步跳转（秒）</button>'
            + '</div>'
            + states.map(st => _mrStateRow(g.id, st)).join('')
            + '</div>';
    }).join('');
}

export async function refreshMultiroom() {
    const card = document.getElementById('multiroomCard');
    if (!card) return;
    let r = null;
    try {
        r = await api('/api/multiroom/status');
    } catch (e) {
        return;
    }
    const data = (r && r.code === 0 && r.data) ? r.data : null;
    if (!data || !data.enabled) {
        card.classList.add('d-none');
        return;
    }
    card.classList.remove('d-none');
    window._multiroom = data;
    _renderMultiroomDeviceChecks(data.groups || []);
    _renderMultiroomGroups(data.groups || []);
}

export function resetMultiroomGroupForm() {
    mrEditing = null;
    const idEl = document.getElementById('multiroomGroupId');
    const nameEl = document.getElementById('multiroomGroupName');
    if (idEl) idEl.value = '';
    if (nameEl) nameEl.value = '';
    const data = window._multiroom || {};
    _renderMultiroomDeviceChecks(data.groups || []);
}

export function editMultiroomGroup(groupId) {
    const data = window._multiroom || {};
    const group = (data.groups || []).find(g => g.id === groupId);
    if (!group) return;
    mrEditing = {id: group.id, name: group.name, devices: (group.devices || []).slice()};
    const idEl = document.getElementById('multiroomGroupId');
    const nameEl = document.getElementById('multiroomGroupName');
    if (idEl) idEl.value = group.id;
    if (nameEl) nameEl.value = group.name;
    _renderMultiroomDeviceChecks(data.groups || []);
}

export async function saveMultiroomGroup() {
    const idEl = document.getElementById('multiroomGroupId');
    const nameEl = document.getElementById('multiroomGroupName');
    const name = ((nameEl && nameEl.value) || '').trim();
    const devices = Array.from(document.querySelectorAll('.mr-device-check:checked'))
        .map(b => b.value)
        .filter(v => v);
    if (!name) { showToast('请填写分组名称', 'danger'); return; }
    if (!devices.length) { showToast('请至少勾选一台已启用设备', 'danger'); return; }
    const payload = {name: name, devices: devices};
    const gid = ((idEl && idEl.value) || '').trim();
    if (gid) payload.id = gid;
    const r = await api('/api/multiroom/groups', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(payload)
    });
    if (r.code !== 0) {
        showToast('保存分组失败: ' + (r.msg || '未知错误'), 'danger');
        return;
    }
    showToast(gid ? '分组已更新' : '分组已创建');
    mrEditing = null;
    if (idEl) idEl.value = '';
    if (nameEl) nameEl.value = '';
    await refreshMultiroom();
}

export async function deleteMultiroomGroup(groupId) {
    if (!confirm('删除该分组？（不会停止设备当前播放）')) return;
    const r = await api('/api/multiroom/groups/delete', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({id: groupId})
    });
    if (r.code !== 0) {
        showToast('删除分组失败: ' + (r.msg || '未知错误'), 'danger');
        return;
    }
    showToast('分组已删除');
    await refreshMultiroom();
}

async function _mrPost(path, payload, okText) {
    const r = await api(path, {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(payload)
    });
    if (r.code !== 0) {
        showToast('操作失败: ' + (r.msg || '未知错误'), 'danger');
        return null;
    }
    if (okText) showToast(okText);
    await refreshMultiroom();
    return r.data;
}

export function multiroomPlay(groupId) {
    return _mrPost('/api/multiroom/play', {group_id: groupId}, '已下发同步播放');
}

export function multiroomPause(groupId) {
    return _mrPost('/api/multiroom/pause', {group_id: groupId}, '已下发同步暂停');
}

export function multiroomStop(groupId) {
    return _mrPost('/api/multiroom/stop', {group_id: groupId}, '已下发同步停止');
}

export function multiroomStopDevice(groupId, deviceId) {
    return _mrPost('/api/multiroom/stop', {group_id: groupId, device_id: deviceId}, '已停止该设备');
}

export function multiroomSetVolume(groupId) {
    const el = document.getElementById('mrVol_' + groupId);
    const vol = el ? parseInt(el.value) : 50;
    if (!Number.isFinite(vol)) { showToast('请输入 0-100 的音量', 'danger'); return; }
    return _mrPost('/api/multiroom/volume', {group_id: groupId, volume: vol}, '已同步音量');
}

export function multiroomSetSeek(groupId) {
    const el = document.getElementById('mrSeek_' + groupId);
    const pos = el ? parseInt(el.value) : 0;
    if (!Number.isFinite(pos) || pos < 0) { showToast('请输入不小于 0 的秒数', 'danger'); return; }
    return _mrPost('/api/multiroom/seek', {group_id: groupId, position: pos}, '已同步跳转');
}
