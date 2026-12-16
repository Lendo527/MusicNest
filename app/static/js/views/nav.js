/**
 * 页面导航（R6-A11）
 *
 * - 切页统一走视图注册表（views/index.js），不再写 if (page === ...) 分支
 * - 离开设置页的未保存确认、设备横幅、曲库索引预热、下载轮询开关保持不变
 */
import { getView } from '../core/views.js';
import { closeMobilePlayerMore, closeMobileSidebar, refreshVersion } from '../core/ui.js';
import { loadSongList, songsCache } from './music.js';
import { stopDownloadPolling } from './download.js';
import { hasUnsaveConfigChanges } from './settings.js';

export function initNavigation() {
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

            // 切换页面时刷新数据（注册表驱动）
            refreshVersion();
            const view = getView(page);
            if (view && view.init) view.init();
            // R3-15 / R3-20: 在线下载与下载管理需要曲库索引（已在库标记、试听）
            if ((page === 'online-download' || page === 'download-manager') && !songsCache.length) {
                loadSongList();
            }
            // 下载管理页由视图 init 启动轮询；其他页停止轮询
            if (page !== 'download-manager') stopDownloadPolling();

            // Mobile: close sidebar after navigation
            closeMobileSidebar();
        });
    });
}
