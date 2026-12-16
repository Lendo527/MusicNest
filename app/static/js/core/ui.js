/* MusicNest 前端模块（R6-A11 拆分，行为不变） */
import { api } from './api.js';

// ===== Mobile Sidebar Toggle =====
export function toggleMobileSidebar() {
    const sidebar = document.querySelector('.sidebar');
    const backdrop = document.querySelector('.sidebar-backdrop');
    if (sidebar.classList.contains('open')) {
        closeMobileSidebar();
    } else {
        sidebar.classList.add('open');
        backdrop.classList.add('show');
    }
}

export function closeMobileSidebar() {
    document.querySelector('.sidebar').classList.remove('open');
    document.querySelector('.sidebar-backdrop').classList.remove('show');
}

// ===== R3-02: 移动端播放器「更多」面板（bottom sheet） =====
export function toggleMobilePlayerMore(force) {
    const panel = document.getElementById('playerMorePanel');
    const btn = document.getElementById('mobilePlayerMoreBtn');
    if (!panel) return;
    const open = (typeof force === 'boolean') ? force : !panel.classList.contains('open');
    panel.classList.toggle('open', open);
    if (btn) btn.classList.toggle('active', open);
}

export function closeMobilePlayerMore() {
    toggleMobilePlayerMore(false);
}

export function navTo(page) {
    const link = document.querySelector('.sidebar .nav-link[data-page="' + page + '"]');
    if (link) link.click();
}

export function formatTs(ts) {
    const d = new Date(ts);
    return d.toLocaleTimeString('zh-CN');
}

export function escHtml(s) {
    if (!s) return '';
    const div = document.createElement('div');
    div.textContent = s;
    return div.innerHTML;
}

export async function refreshVersion() {
    try {
        const r = await api('/api/config');
        if (r.data && r.data.version) {
            document.getElementById('appVersion').textContent = 'v' + r.data.version;
        }
    } catch(e) { /* 静默忽略 */ }
}

// ===== 设置 =====
export function showToast(msg, type) {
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

// ===== R3-26: 内网部署提示 =====
// 注意：常量必须在 init() 首次使用之前初始化（const 存在 TDZ，放到文件末尾会在首屏报 ReferenceError）
export const INTRANET_TIP_KEY = 'musicnest_intranetTipAck';

// ===== R3-26: 内网部署提示（实现在 init 之前，见 INTRANET_TIP_KEY 定义）=====

export function showIntranetTip() {
    const el = document.getElementById('intranetTip');
    if (el) el.classList.remove('d-none');
}

export function dismissIntranetTip() {
    try { localStorage.setItem(INTRANET_TIP_KEY, '1'); } catch (e) { /* 忽略 */ }
    const el = document.getElementById('intranetTip');
    if (el) el.classList.add('d-none');
}

// ===== P2-9：窄屏列表卡片化 =====
// 桌面端保持表格；窄屏（<=767.98px）由 CSS 把 tr 变卡片、td 变「标签 : 值」。
// 标签从表头自动生成并写入 data-label，避免在各渲染函数里逐处硬编码。
export function _labelTableRows(table) {
    const headers = Array.from(table.querySelectorAll('thead th')).map(th => th.textContent.trim());
    table.querySelectorAll('tbody tr').forEach(tr => {
        Array.from(tr.children).forEach((td, i) => {
            if (td.hasAttribute('colspan') || !headers[i]) td.removeAttribute('data-label');
            else td.setAttribute('data-label', headers[i]);
        });
    });
}

export function decorateCardTables() {
    document.querySelectorAll('table.mn-cards').forEach(_labelTableRows);
}

export function initCardTables() {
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
