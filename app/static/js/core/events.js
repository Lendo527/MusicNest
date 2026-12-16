/* MusicNest 前端模块（R6-A11 拆分，行为不变） */
import { showToast } from './ui.js';
import { refreshDashboardExtra } from '../views/dashboard.js';
import { refreshDevices } from '../views/devices.js';
import { refreshDownloadTasks } from '../views/download.js';

// ===== 初始化 =====
// ===== R6-C1: 消费后端 SSE（下载完成/设备离线即时提示；失败回退现有轮询） =====
export let _eventSource = null;
export let _eventSourceFails = 0;

export function handleRealtimeEvent(item) {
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

export function initEventStream() {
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
