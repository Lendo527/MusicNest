/* MusicNest 前端模块（R6-A11 拆分，行为不变） */
import { api } from '../core/api.js';
import { escHtml, showToast } from '../core/ui.js';
import { escAttr, formatDuration } from './music.js';

export let vcEditKw = {}; // maps cmdId -> [keyword strings]
export let voiceCmdsCache = [];  // R3-17: 最近一次拉取的指令，用于动态类型下拉与筛选

// R3-17: 已知类型的中文标签（含 play_favorite / play_recent）
// A4: 类型标签以 /api/voice/types 为准，这里只保留离线兜底
export let VOICE_TYPE_LABELS = {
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
export function voiceTypeOptionsHtml(selected) {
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

export function renderVcKwTags(key) {
    if (!vcEditKw[key]) vcEditKw[key] = [];
    const container = document.getElementById('vcKwTags_' + key);
    if (!container) return;
    container.innerHTML = vcEditKw[key].map((k, j) =>
        `<span class="badge me-1 mb-1" style="background:var(--accent);font-size:13px;cursor:default">${escHtml(k)}<button type="button" class="btn-close btn-close-white ms-1" style="font-size:0.6rem" data-vc-key="${escAttr(key)}" data-vc-kw-idx="${j}" onclick="MN.removeVoiceKw(this.dataset.vcKey, parseInt(this.dataset.vcKwIdx))"></button></span>`
    ).join('');
}

export function addVoiceKw(key) {
    const input = document.getElementById('vcKwInput_' + key);
    if (!input) return;
    const val = input.value.trim();
    if (!val) return;
    if (!vcEditKw[key]) vcEditKw[key] = [];
    vcEditKw[key].push(val);
    input.value = '';
    renderVcKwTags(key);
}

export function removeVoiceKw(key, kwIdx) {
    if (!vcEditKw[key]) return;
    vcEditKw[key].splice(kwIdx, 1);
    renderVcKwTags(key);
}

export async function loadVoiceTypes() {
    // A4: 从后端注册表同步类型与标签（失败时沿用内置兜底）
    const r = await api('/api/voice/types');
    if (r.code !== 0 || !Array.isArray(r.data)) return;
    const merged = { ...VOICE_TYPE_LABELS };
    r.data.forEach(item => {
        if (item && item.type) merged[item.type] = item.label || item.type;
    });
    VOICE_TYPE_LABELS = merged;
}

export async function loadVoiceCommands() {
    const r = await api('/api/voice/commands');
    voiceCmdsCache = r.data || [];
    _renderVoiceCmds();
    // A4/R4-12: 类型枚举与未命中列表
    try { await Promise.all([loadVoiceTypes(), refreshVoiceMisses()]); } catch (e) { /* 忽略 */ }
}

// R4-12: 试说（dry-run）+ 最近未命中
export async function runVoiceTest() {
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

export async function refreshVoiceMisses() {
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

export async function addVoiceMissKeyword(index) {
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
export function filterVoiceCmds() {
    _renderVoiceCmds();
}

export function _voiceCmdRowHtml(c, i) {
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

export function _renderVoiceCmds() {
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

export function showAddVoiceCmd() {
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

export function setDefaultParam(id) {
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

export async function editVoiceCmd(index) {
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

export function cancelEditVoiceCmd(index) {
    // Hide all edit rows
    document.querySelectorAll('.edit-row').forEach(el => el.style.display = 'none');
}

export function cancelNewVoiceCmd() {
    const row = document.getElementById('editRow__new');
    if (row) row.style.display = 'none';
}

export async function saveVoiceCmd(index) {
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

export async function saveNewVoiceCmd() {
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

export async function deleteVoiceCmd(index) {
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

export async function resetVoiceCmds() {
    if (!confirm('确定要重置为默认语音指令吗？这将覆盖所有自定义指令。')) return;
    const r = await api('/api/voice/commands/reset', { method: 'POST' });
    if (r.code === 0) {
        loadVoiceCommands();
    } else {
        showToast('重置失败: ' + (r.msg || '未知错误'), 'danger');
    }
}

// ===== 睡眠定时 =====

export function toggleTimerPopup() {
    const popup = document.getElementById('timerPopup');
    popup.classList.toggle('d-none');
    if (!popup.classList.contains('d-none')) {
        refreshTimerStatus();
    }
}

export async function refreshTimerStatus() {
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

export async function setSleepTimer(minutes) {
    const r = await api('/api/timer/sleep', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({minutes: minutes})
    });
    if (r.code === 0) {
        refreshTimerStatus();
    }
}

export async function setSmartTimer(mode) {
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

export async function setCustomTimer() {
    const mins = parseInt(document.getElementById('customTimerMinutes').value);
    if (!mins || mins < 1) { showToast('请输入有效的分钟数', 'danger'); return; }
    await setSleepTimer(mins);
    document.getElementById('customTimerMinutes').value = '';
}

export async function cancelSleepTimer() {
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

export async function loadAlarms() {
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

export function setAlarmDays(preset) {
    const boxes = document.querySelectorAll('.alarm-day');
    boxes.forEach(b => {
        const d = parseInt(b.value);
        if (preset === 'workday') b.checked = d <= 4;
        else if (preset === 'weekend') b.checked = d >= 5;
        else b.checked = false;
    });
}

export function showAddAlarm() {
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
export async function _loadAlarmPlaylistOptions() {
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

export function hideAlarmEditor() {
    document.getElementById('alarmEditor').style.display = 'none';
}

export async function createAlarm() {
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

export async function deleteAlarm(id) {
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
