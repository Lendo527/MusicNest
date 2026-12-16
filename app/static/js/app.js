/**
 * MusicNest 前端入口（R6-A11：单文件 app.js 拆分为原生 ESM 模块）
 *
 * 无构建链：浏览器直接加载 ES Module，模块之间用 import/export 连接。
 * - core/      与页面无关的基础设施（API/错误提示、通用 UI、SSE、视图注册表）
 * - views/     按页面/功能拆分的视图模块（仪表盘、设备、音乐库、播放器、歌词、
 *              歌单、在线下载与下载管理、语音/闹钟、设置、导航、视图注册）
 * - bridge.js  window.MN 内联事件桥接（index.html 的 onclick/onchange 继续使用）
 *
 * 兼容约定：页面内联事件只认 window.MN，桥接键集合与拆分前一致；
 * 跨模块共享的可变状态只由所属模块导出 setter 写入，读侧用 ESM live binding。
 */
import './bridge.js';
import './views/index.js';
import { initEventStream } from './core/events.js';
import { INTRANET_TIP_KEY, initCardTables, refreshVersion, showIntranetTip } from './core/ui.js';
import { refreshDashboard } from './views/dashboard.js';
import { loadProviderCaps } from './views/download.js';
import { refreshPlayerDeviceSelect, renderAlbumGrid, setSongView } from './views/music.js';
import { fetchPlayerState, localPlaybackEnabled, refreshFavoritePaths, updateLocalPlayButton } from './views/player.js';
import { initNavigation } from './views/nav.js';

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

initNavigation();
init();
initCardTables();
