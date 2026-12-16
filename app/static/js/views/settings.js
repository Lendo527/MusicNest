/* MusicNest 前端模块（R6-A11 拆分，行为不变） */
import { checkAuthStatus, qrPollData, qrPollTimer, refreshEvents, setQrPollData, setQrPollTimer } from './devices.js';
import { _musicRootCache, setMusicRootCache } from './lyrics.js';
import { api } from '../core/api.js';
import { escHtml, showToast } from '../core/ui.js';
import { escAttr, loadSongList, startScanPolling } from './music.js';
import { _splitCsv } from './playlist.js';
import { loadAlarms } from './voice.js';

export let neteaseCookieConfigured = false;

// ===== R6-A9: 音源状态与插件启停（search_sources） =====
export async function loadSearchSources() {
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

// ===== R6-B8: 多音乐根目录（增删 + 展示，首行即 music_path） =====
export function collectMusicRoots() {
    const inputs = Array.from(document.querySelectorAll('#cfgMusicPathList .cfg-music-root'));
    const roots = [];
    inputs.forEach(el => {
        const v = (el.value || '').trim();
        if (v && roots.indexOf(v) < 0) roots.push(v);
    });
    return roots;
}

function _musicRootRows() {
    const list = document.getElementById('cfgMusicPathList');
    return list ? Array.from(list.querySelectorAll('.cfg-music-root-row')) : [];
}

export function addMusicRoot(value) {
    const list = document.getElementById('cfgMusicPathList');
    if (!list) return;
    if (_musicRootRows().length >= 16) {
        showToast('最多支持 16 个根目录', 'danger');
        return;
    }
    const row = document.createElement('div');
    row.className = 'd-flex gap-2 mb-2 cfg-music-root-row';
    const input = document.createElement('input');
    input.type = 'text';
    input.className = 'form-control form-control-dark cfg-music-root';
    input.placeholder = '/music/子目录';
    input.value = typeof value === 'string' ? value : '';
    input.addEventListener('input', onConfigFieldChanged);
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'btn btn-outline-danger btn-sm';
    btn.title = '移除该根目录';
    btn.innerHTML = '<i class="bi bi-x-lg"></i>';
    btn.addEventListener('click', () => removeMusicRoot(btn));
    row.appendChild(input);
    row.appendChild(btn);
    list.appendChild(row);
    onConfigFieldChanged();
}

export function removeMusicRoot(btn) {
    const row = btn && btn.closest ? btn.closest('.cfg-music-root-row') : null;
    if (!row) return;
    if (_musicRootRows().length <= 1) {
        const input = row.querySelector('.cfg-music-root');
        if (input) input.value = '';
        onConfigFieldChanged();
        return;
    }
    row.remove();
    onConfigFieldChanged();
}

export function renderMusicRoots(roots) {
    const list = document.getElementById('cfgMusicPathList');
    const primary = document.getElementById('cfgMusicPath');
    if (!list || !primary) return;
    // 清掉除首行外的所有行，再按配置重建（避免重复渲染）
    _musicRootRows().forEach((row, idx) => { if (idx > 0) row.remove(); });
    primary.value = (roots && roots[0]) || '/music';
    (roots || []).slice(1).forEach(r => addMusicRoot(r));
}

export async function loadConfig() {
    const r = await api('/api/config');
    if (r.data) {
        document.getElementById('cfgServerHost').value = r.data.server_host || '';
        // R6-B8: 多音乐根目录（music_paths 为空时回退 music_path 单根）
        const roots = Array.isArray(r.data.music_paths) && r.data.music_paths.length
            ? r.data.music_paths.slice()
            : [r.data.music_path || '/music'];
        renderMusicRoots(roots);
        setMusicRootCache((roots[0] || '').replace(/\/+$/, ''));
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
        // R6-B9: 多房间同步（默认关闭）
        document.getElementById('cfgMultiroomEnabled').checked = r.data.multiroom_enabled === true;
        document.getElementById('cfgMultiroomSyncInterval').value = r.data.multiroom_sync_interval ?? 5;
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

export async function saveConfig() {
    const cookieInput = document.getElementById('cfgNeteaseCookie').value.trim();
    const musicRoots = collectMusicRoots();
    const data = {
        server_host: document.getElementById('cfgServerHost').value.trim(),
        // R6-B8: music_path 仍传第一根（兼容旧逻辑），music_paths 为完整列表
        music_path: musicRoots[0] || document.getElementById('cfgMusicPath').value.trim(),
        music_paths: musicRoots,
        poll_interval: parseFloat(document.getElementById('cfgPollInterval').value) || 0.5,
        auto_scan_interval: parseInt(document.getElementById('cfgAutoScanInterval').value) || 0,
        conversation_monitor_enabled: document.getElementById('cfgMonitorEnabled').checked,
        voice_engine_enabled: document.getElementById('cfgVoiceEnabled').checked,
        debug_logging: document.getElementById('cfgDebugLogging').checked,
        online_only_voice: document.getElementById('cfgOnlineOnlyVoice').checked,
        media_watcher_enabled: document.getElementById('cfgMediaWatcher').checked,
        media_watcher_interval: parseFloat(document.getElementById('cfgMediaWatcherInterval').value) || 1.5,
        // R6-B9: 多房间同步
        multiroom_enabled: document.getElementById('cfgMultiroomEnabled').checked,
        multiroom_sync_interval: parseInt(document.getElementById('cfgMultiroomSyncInterval').value) || 5,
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
    const rootsChanged = configSnapshot.cfgMusicRoots !== undefined &&
        configSnapshot.cfgMusicRoots !== curFields.cfgMusicRoots;
    if (rootsChanged) {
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
    const musicPathChanged = rootsChanged;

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
export let configSnapshot = {};

export function _configFields() {
    const ids = [
        'cfgServerHost', 'cfgMusicPath', 'cfgPollInterval', 'cfgAutoScanInterval',
        'cfgMonitorEnabled', 'cfgVoiceEnabled', 'cfgDebugLogging', 'cfgOnlineOnlyVoice',
        'cfgNeteaseCookie', 'cfgFlacPriority', 'cfgMaxConcurrent', 'cfgNamingPreset', 'cfgMediaWatcher',
        'cfgMediaWatcherInterval', 'cfgVoiceFeedback', 'cfgAggregateSearch',
        'cfgAutoMusicApi', 'cfgPlaylistSyncInterval', 'cfgLogLines',
        'cfgNativeGuardMode', 'cfgTtsDuck', 'cfgTtsDuckVolume', 'cfgOnlineLyrics',
        'cfgWebhookEnabled', 'cfgWebhookUrl', 'cfgNeteaseEnabled',
        'cfgMultiroomEnabled', 'cfgMultiroomSyncInterval',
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
    // R6-B8: 多音乐根的完整列表纳入未保存修改检测
    out.cfgMusicRoots = collectMusicRoots().join('\u0001');
    return out;
}

export function takeConfigSnapshot() {
    configSnapshot = _configFields();
}

export function onConfigFieldChanged() {
    checkConfigChanged();
}

// R3-09: 是否存在未保存的配置改动（离开设置页时用于 confirm）
export function hasUnsaveConfigChanges() {
    const cur = _configFields();
    for (const k in cur) {
        if (cur[k] !== configSnapshot[k]) return true;
    }
    return false;
}

export function checkConfigChanged() {
    const changed = hasUnsaveConfigChanges();
    const btn = document.getElementById('btnSaveConfig');
    if (btn) btn.disabled = !changed;
    const dirty = document.getElementById('configDirtyHint');
    if (dirty) dirty.style.display = changed ? '' : 'none';
}

// ===== R3-18: Server Host 自动检测 / 连通测试 =====
export async function detectServerHost() {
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

export async function testServerHost() {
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
export async function exportConfig() {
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

export function importConfig(input) {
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
export async function exportBackup() {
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

export function _readFileAsBase64(file) {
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

export async function importBackup(input) {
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

export async function showLogs() {
    const lines = parseInt(document.getElementById('cfgLogLines').value) || 200;
    const el = document.getElementById('logViewer');
    el.classList.remove('d-none');
    el.textContent = '加载中...';
    const r = await api('/api/logs?lines=' + lines);
    const data = r.data || {};
    el.textContent = (data.lines || []).join('\n') || ('暂无日志（' + (data.path || '/data/debug.log') + '）');
    el.scrollTop = el.scrollHeight;
}

export async function checkUpdate() {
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
export function showPasswordLogin() {
    document.getElementById('pwdLoginForm').style.display = '';
    document.getElementById('qrArea').style.display = 'none';
    if (qrPollTimer) { clearInterval(qrPollTimer); setQrPollTimer(null); }
    setQrPollData(null);
}

export function hidePasswordLogin() {
    document.getElementById('pwdLoginForm').style.display = 'none';
    document.getElementById('pwdLoginMsg').style.display = 'none';
}

export async function doPasswordLogin() {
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
