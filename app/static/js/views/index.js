/**
 * 视图注册（R6-A11）
 *
 * 这里只是把各视图模块的「切页刷新」收进注册表：
 * 侧边栏导航只认 id，不再维护 if (page === ...) 分支。
 */
import { registerView } from '../core/views.js';
import { refreshDashboard } from './dashboard.js';
import { checkAuthStatus, refreshDiagnostics, refreshMultiroom } from './devices.js';
import { refreshMusicStats } from './music.js';
import { loadPlaylists, loadSmartPlaylists } from './playlist.js';
import { refreshDownloadTasks, refreshPlaylistSync, startDownloadPolling } from './download.js';
import { loadAlarms, loadVoiceCommands } from './voice.js';
import { loadConfig } from './settings.js';

registerView({
    id: 'dashboard',
    title: '仪表盘',
    icon: 'bi-speedometer2',
    init: refreshDashboard,
});

registerView({
    id: 'devices',
    title: '设备管理',
    icon: 'bi-speaker',
    init: () => {
        checkAuthStatus();
        refreshDiagnostics();
        refreshMultiroom();
    },
});

registerView({
    id: 'music',
    title: '音乐库',
    icon: 'bi-music-note-list',
    init: refreshMusicStats,
});

registerView({
    id: 'playlist',
    title: '歌单',
    icon: 'bi-collection-play',
    init: () => {
        loadPlaylists();
        loadSmartPlaylists();
    },
});

// 在线下载按需搜索，切页无需预取
registerView({
    id: 'online-download',
    title: '在线下载',
    icon: 'bi-cloud-download',
});

registerView({
    id: 'download-manager',
    title: '下载管理',
    icon: 'bi-download',
    init: () => {
        refreshDownloadTasks();
        startDownloadPolling();
    },
});

registerView({
    id: 'playlist-sync',
    title: '歌单监听',
    icon: 'bi-rss',
    init: refreshPlaylistSync,
});

registerView({
    id: 'voice',
    title: '语音指令',
    icon: 'bi-mic',
    init: loadVoiceCommands,
});

registerView({
    id: 'settings',
    title: '设置',
    icon: 'bi-gear',
    init: () => {
        loadConfig();
        loadAlarms();
    },
});
