/**
 * 视图注册表（R6-A11）
 *
 * 新增页面只需在 app/static/js/views/index.js 里登记一条 {id,title,icon,init}，
 * 再在 index.html 增加同 id 的 <section id="page-xxx">；导航、切页刷新与
 * 内联事件桥接都不再需要改多处。
 *
 * - id   与 index.html 的 section id（page-<id>）以及侧边栏 data-page 一致
 * - init 切到该页时执行的刷新函数（可省略）
 */
const _views = new Map();

export function registerView(view) {
    if (!view || !view.id) return;
    _views.set(view.id, view);
}

export function getView(id) {
    return _views.get(id) || null;
}

export function listViews() {
    return Array.from(_views.values());
}
