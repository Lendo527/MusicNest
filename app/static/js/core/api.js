/* MusicNest 前端模块（R6-A11 拆分，行为不变） */
import { escHtml, showToast } from './ui.js';
import { refreshDevices } from '../views/devices.js';
import { refreshDownloadTasks } from '../views/download.js';
import { loadSongList } from '../views/music.js';
import { fetchPlayerState } from '../views/player.js';

// ===== API 工具 =====
// R3-22: 失败统一 toast（同类消息 5s 内只提示一次，避免轮询刷屏）
export let _lastApiToast = { msg: '', at: 0 };
export function _apiFailToast(msg) {
    const now = Date.now();
    if (_lastApiToast.msg === msg && now - _lastApiToast.at < 5000) return;
    _lastApiToast = { msg: msg, at: now };
    showToast(msg, 'danger');
}

// R4-13: 请求失败统一分类为中文原因（离线/服务未启动/超时/服务器错误）

export function _classifyApiError(e, resp) {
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
export const _API_BG_POLL_RE = /^\/api\/(player\/state|player\/progress|monitor\/status|download\/tasks|sources\/health|devices|events|music\/scan\/progress|status|config)/;

export let _apiFailState = { msg: '', count: 0, at: 0, group: '', bg: false };
export let _apiFailAutoHide = null;
export let _apiBgFails = 0;

export function _urlGroup(url) {
    return (url || '').split('?')[0].split('/').slice(0, 3).join('/');
}

export function _clearApiFailState(reason) {
    if (_apiFailAutoHide) { clearTimeout(_apiFailAutoHide); _apiFailAutoHide = null; }
    _apiFailState = { msg: '', count: 0, at: 0, group: '', bg: false };
    const bar = document.getElementById('apiRetryBar');
    if (bar) bar.remove();
    if (reason) showToast(reason);
}

// 只有"同前缀请求成功"或后台恢复才清除，避免无关轮询把用户失败提示吞掉
export function _maybeClearApiFailState(url) {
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

export function _showRetryBar(url, options, msg) {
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

export function _refreshAfterRetry(url) {
    try {
        if (url.startsWith('/api/player')) fetchPlayerState();
        else if (url.startsWith('/api/library') || url.startsWith('/api/music')) loadSongList();
        else if (url.startsWith('/api/download')) refreshDownloadTasks();
        else if (url.startsWith('/api/devices') || url.startsWith('/api/config')) refreshDevices();
    } catch (e) { /* 页面未加载对应模块时忽略 */ }
}

export async function api(url, options = {}) {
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
