/* MusicNest 前端模块（R6-A11 拆分，行为不变） */
import { currentSongObj, favoritePaths, highlightCurrentSong, playSongByList, setFavoritePaths, updatePlayerFavorite } from './player.js';
import { api } from '../core/api.js';
import { escHtml, navTo, showToast } from '../core/ui.js';
import { updateDeviceEnableBanner } from './devices.js';

// H-5: 曲库列表一次拉取的条数上限（后端上限 20000，避免 1000 首截断）
export const SONG_FETCH_LIMIT = 20000;

// ===== 音乐库 =====
export async function refreshMusicStats() {
    const r = await api('/api/music/stats');
    if (r.data && r.data.total_songs > 0) {
        document.getElementById('scanStatus').innerHTML = `
            <div class="d-flex gap-4 align-items-center">
                <span><strong style="font-size:1.1rem;color:var(--accent);">${r.data.total_songs}</strong> 首歌曲</span>
                <span><strong style="font-size:1.1rem;color:var(--accent);">${r.data.total_artists}</strong> 位艺术家</span>
                <span><strong style="font-size:1.1rem;color:var(--accent);">${r.data.total_albums}</strong> 张专辑</span>
                ${r.data.last_scan ? `<span class="text-muted small">上次扫描: ${new Date(r.data.last_scan*1000).toLocaleString('zh-CN')}</span>` : ''}
            </div>
        `;
    }
    // 无论是否有歌曲，都尝试加载列表（兼容后台扫描未完成的情况）
    loadSongList();
    // P1-10: 页面加载时若后台正在扫描，继续显示进度
    try {
        const p = await api('/api/music/scan/progress');
        if (p.data && p.data.running) {
            renderScanProgress(p.data);
            _setScanButtons(true);
            startScanPolling();
        }
    } catch (e) { /* 静默 */ }
}

export let scanPollTimer = null;
export let scanSeenRunning = false;

// 扫描按钮状态（桌面 + 窄屏两个按钮共用）
export function _setScanButtons(running) {
    document.querySelectorAll('#btnScan, .js-scan-btn').forEach(b => {
        b.disabled = running;
        b.innerHTML = running
            ? '<i class="bi bi-hourglass-split"></i> 扫描中...'
            : '<i class="bi bi-arrow-repeat"></i> 开始扫描';
    });
}

export async function scanMusic() {
    // R4-09: 扫描改为 POST（GET 只读，避免预取/爬虫误触发）
    const r = await api('/api/music/scan', { method: 'POST' });
    if (r.code !== 0) {
        showToast('扫描失败: ' + (r.msg || '未知错误'), 'danger');
        return;
    }
    _setScanButtons(true);
    if (r.data && r.data.started === false) {
        showToast(r.data.msg || '已有扫描在进行中');
    }
    if (r.data && r.data.progress) renderScanProgress(r.data.progress);
    startScanPolling();
}

export async function cancelScan() {
    const r = await api('/api/music/scan/cancel', { method: 'POST' });
    if (r.code === 0 && r.data && r.data.cancelled) {
        showToast('已请求取消扫描（将保留原索引）');
    } else {
        showToast(r.msg || '当前没有正在进行的扫描', 'warning');
    }
}

export function _fmtScanEta(seconds) {
    const s = Math.max(0, Math.round(seconds || 0));
    if (s < 60) return s + ' 秒';
    return Math.floor(s / 60) + ' 分 ' + (s % 60) + ' 秒';
}

export function renderScanProgress(p) {
    const el = document.getElementById('scanStatus');
    if (!el) return;
    const total = p.total || 0;
    const done = p.processed || 0;
    const pct = total > 0 ? Math.min(100, Math.round(done * 100 / total)) : 0;
    const name = (p.current || '').split('/').pop();
    const speed = Number(p.files_per_sec || 0);
    const eta = Number(p.eta || 0);
    // R4-09: 显示扫描速度与预计剩余时间，并提供取消入口
    const extra = [
        speed > 0 ? speed.toFixed(1) + ' 首/秒' : '',
        eta > 0 ? '预计剩余 ' + _fmtScanEta(eta) : ''
    ].filter(Boolean).join(' · ');
    el.innerHTML = `
        <div class="progress mb-2" style="height:6px;background:#181a1f">
            <div class="progress-bar" style="width:${pct}%;background:var(--accent);transition:width .3s"></div>
        </div>
        <div class="small d-flex align-items-center flex-wrap gap-2" style="color:#c8ccd4;">
            <span>扫描中 ${done}/${total}（${pct}%）${name ? '：' + escHtml(name) : ''}${extra ? ' · ' + extra : ''}</span>
            <button class="btn btn-sm btn-outline-secondary py-0" onclick="MN.cancelScan()">
                <i class="bi bi-x-circle"></i> 取消扫描
            </button>
        </div>`;
}

export function startScanPolling() {
    stopScanPolling();
    // N-2: 必须“确实看到过 running=true”或“本轮拿到 finished_at”才判定扫描完成，
    // 否则扫描刚启动时首个 800ms 窗口 running 仍为 false 会被误判为已完成并停止轮询。
    scanSeenRunning = false;
    scanPollTimer = setInterval(async () => {
        const r = await api('/api/music/scan/progress');
        const p = (r.data || {});
        if (p.running) {
            scanSeenRunning = true;
            renderScanProgress(p);
            return;
        }
        const finishedAt = Number(p.finished_at || 0);
        if (!scanSeenRunning && finishedAt <= 0) {
            // 首个轮询窗口还没有结果：继续等待，不结束轮询
            return;
        }
        stopScanPolling();
        _setScanButtons(false);
        const el = document.getElementById('scanStatus');
        const secs = (p.finished_at && p.started_at) ? Math.max(0, Math.round(p.finished_at - p.started_at)) : 0;
        if (el) {
            el.innerHTML = `<div class="small" style="color:#c8ccd4;">
                ${p.cancelled ? '扫描已取消（索引保持不变）' :
                  '扫描完成：新增 <span class="text-success">' + (p.added || 0) + '</span>，' +
                  '移除 <span class="text-warning">' + (p.removed || 0) + '</span>，' +
                  '解析失败 <span class="text-danger">' + (p.failed || 0) + '</span>'}
                ${secs ? '，耗时 ' + secs + ' 秒' : ''}
            </div>`;
        }
        await refreshMusicStats();
    }, 800);
}

export function stopScanPolling() {
    if (scanPollTimer) { clearInterval(scanPollTimer); scanPollTimer = null; }
}

export async function loadSongList() {
    const r = await api('/api/music/songs?limit=' + SONG_FETCH_LIMIT);
    songsCache = (r.data?.songs || []).map((s, i) => ({...s, _idx: i}));
    _localSongKeys = null;  // R3-15: 曲库变化后重建「已在库」索引
    // P1-7: 收藏状态；R3-08 后端已在 /favorites 等接口返回 favorite，这里只作兜底
    try {
        const fr = await api('/api/music/favorites/ids');
        setFavoritePaths(new Set((fr.data && fr.data.paths) || []));
    } catch (e) { /* 静默 */ }
    // R6-B5: 专辑/歌手收藏（专辑卡片/歌手卡片的爱心状态）
    loadFavoriteEntities();
    songsCache.forEach(s => {
        if (typeof s.favorite !== 'boolean') s.favorite = favoritePaths.has(s.filepath);
    });
    updatePlayerFavorite(currentSongObj);
    document.getElementById('songCount').textContent = r.data?.truncated
        ? `共 ${r.data?.total || 0} 首（列表仅加载前 ${SONG_FETCH_LIMIT} 首，可用搜索定位）`
        : `共 ${r.data?.total || 0} 首`;
    document.getElementById('viewToggleGroup').style.display = songsCache.length > 0 ? '' : 'none';
    if (songsCache.length === 0) {
        document.getElementById('songTableBody').innerHTML = '<tr><td colspan="7" class="text-muted text-center">暂无歌曲</td></tr>';
        document.getElementById('songPagination').innerHTML = '';
        return;
    }
    // 恢复排序
    const savedSortOrder = localStorage.getItem('musicnest_songSortOrder') || 'asc';
    sortOrder = savedSortOrder;
    document.getElementById('sortTitleBtn').innerHTML = `<i class="bi bi-arrow-${sortOrder === 'asc' ? 'down' : 'up'}"></i>`;
    allArtistsCache = []; // 歌曲库变更，清空歌手缓存
    filterSongs(document.getElementById('searchKeyword').value);
}

export let sortOrder = 'asc';
export let songsCache = [];
export let filteredCache = [];
export let currentMusicView = 'all';  // all / favorites / history / recent

// P1-7: 音乐库快捷视图（收藏 / 最近播放 / 最近添加）
export async function setMusicView(view) {
    currentMusicView = view;
    document.querySelectorAll('#quickViewGroup button').forEach(b => {
        b.classList.toggle('active', b.dataset.view === view);
    });
    // R3-14: 窄屏 pill 同步高亮
    document.querySelectorAll('#musicFilterPills [data-musicview]').forEach(b => {
        b.classList.toggle('active', b.dataset.musicview === view);
    });
    if (view === 'all') {
        await loadSongList();
        return;
    }
    if (view === 'duplicates') {
        // R6-B4: 重复歌曲单独渲染分组视图（只建议不删除）
        setSongView('list');
        document.getElementById('songTableContainer').classList.add('d-none');
        document.getElementById('duplicatesContainer').classList.remove('d-none');
        await loadDuplicates();
        return;
    }
    setSongView('list');
    const urls = {
        favorites: '/api/music/favorites',
        history: '/api/music/history?limit=200',
        recent: '/api/music/recent?limit=200',
        suspects: '/api/music/suspects?limit=200',
    };
    const r = await api(urls[view]);
    const songs = (r.data && r.data.songs) || [];
    songsCache = songs.map((s, i) => ({...s, _idx: (s._idx !== undefined && s._idx !== null) ? s._idx : i}));
    // R3-08: 后端已返回 favorite，缺失时用本地收藏集合兜底
    songsCache.forEach(s => {
        if (typeof s.favorite !== 'boolean') s.favorite = favoritePaths.has(s.filepath);
    });
    _localSongKeys = null;
    document.getElementById('songCount').textContent = `共 ${songs.length} 首`;
    if (!songs.length) {
        const tips = {
            favorites: '还没有收藏歌曲，点击播放器或歌曲行的爱心即可收藏',
            history: '还没有播放记录',
            recent: '还没有扫描到歌曲',
            suspects: '没有发现缺歌手/缺专辑/乱码的歌曲',
        };
        document.getElementById('songTableBody').innerHTML =
            '<tr><td colspan="7" class="text-muted text-center">' + (tips[view] || '暂无数据') + '</td></tr>';
        document.getElementById('songPagination').innerHTML = '';
        return;
    }
    sortOrder = 'asc';
    filterSongs(document.getElementById('searchKeyword').value);
}

// ===== R6-B4: 重复歌曲检测（按 歌名+歌手+时长 分组，只建议保留项） =====
export function _fmtSize(bytes) {
    const n = Number(bytes) || 0;
    if (n >= 1024 * 1024 * 1024) return (n / 1024 / 1024 / 1024).toFixed(2) + ' GB';
    if (n >= 1024 * 1024) return (n / 1024 / 1024).toFixed(1) + ' MB';
    if (n >= 1024) return (n / 1024).toFixed(0) + ' KB';
    return n + ' B';
}

export async function loadDuplicates() {
    const body = document.getElementById('duplicatesBody');
    if (body) body.innerHTML = '<div class="text-muted small">加载中...</div>';
    const r = await api('/api/music/duplicates?limit=200');
    if (r.code !== 0) {
        if (body) body.innerHTML = '<div class="text-danger small">' + escHtml(r.msg || '加载失败') + '</div>';
        return;
    }
    renderDuplicates(r.data || {});
}

export function renderDuplicates(data) {
    const body = document.getElementById('duplicatesBody');
    const countEl = document.getElementById('dupCount');
    if (!body) return;
    const groups = data.groups || [];
    if (countEl) {
        countEl.textContent = groups.length
            ? `共 ${data.group_count || groups.length} 组，可清理 ${data.duplicate_songs || 0} 首`
            : '';
    }
    if (!groups.length) {
        body.innerHTML = '<div class="text-muted text-center py-4">没有发现重复歌曲（按歌名+歌手+时长±2秒分组）</div>';
        return;
    }
    body.innerHTML = '<div class="small text-warning mb-2"><i class="bi bi-info-circle"></i> 仅给出保留建议，不会自动删除；删除按钮只删单个文件，请确认后再操作。</div>' +
        groups.map((g, gi) => `
        <div class="card-dark mb-2" style="border:1px solid var(--border-color);">
            <div class="px-3 py-2 d-flex justify-content-between align-items-center flex-wrap gap-2" style="background:var(--bg-tertiary);border-radius:6px 6px 0 0;">
                <span style="font-size:14px;color:#fff;">${escHtml(g.title || '未知标题')} <span class="text-muted">· ${escHtml(g.artist || '未知歌手')} · ${formatDuration(g.duration)}</span></span>
                <span class="badge bg-warning text-dark">${g.count} 个版本</span>
            </div>
            <div class="px-3 py-2">
                ${(g.items || []).map(it => `
                <div class="d-flex align-items-center gap-2 py-1 flex-wrap" style="border-bottom:1px dashed var(--border-color);">
                    <span class="badge ${it.suggest_keep ? 'bg-success' : 'bg-secondary'}">${it.suggest_keep ? '建议保留' : '建议删除'}</span>
                    <span class="badge bg-secondary">${escHtml(it.format || '?')}</span>
                    <span class="small">${_fmtSize(it.size)}</span>
                    <span class="small text-muted text-truncate" style="max-width:420px;" title="${escAttr(it.filepath || '')}">${escHtml(it.filepath || '')}</span>
                    <span class="ms-auto d-flex gap-1">
                        <button class="btn btn-sm btn-outline-accent" onclick="MN.playSong(${Number(it._idx) || 0})" title="播放"><i class="bi bi-play-fill"></i></button>
                        <button class="btn btn-sm btn-outline-danger" data-filepath="${escAttr(it.filepath || '')}" onclick="MN.deleteSong(this.dataset.filepath)" title="删除该文件"><i class="bi bi-trash"></i></button>
                    </span>
                </div>`).join('')}
            </div>
        </div>`).join('');
}

// ===== R6-B5: 专辑/歌手收藏 =====
export let favoriteEntities = {album: new Set(), artist: new Set()};

export async function loadFavoriteEntities() {
    try {
        const r = await api('/api/music/favorites/entities');
        const items = (r.data && r.data.items) || [];
        favoriteEntities = {album: new Set(), artist: new Set()};
        items.forEach(it => {
            if (it.kind === 'album' || it.kind === 'artist') favoriteEntities[it.kind].add(it.name);
        });
    } catch (e) { /* 忽略 */ }
}

export function _isFavoriteEntity(kind, name) {
    const set = favoriteEntities[kind];
    return !!(set && set.has(name));
}

export async function toggleFavoriteEntity(kind, name) {
    const r = await api('/api/music/favorite/entity', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({kind: kind, name: name})
    });
    if (r.code !== 0) { showToast(r.msg || '操作失败', 'danger'); return; }
    const set = favoriteEntities[kind];
    if (r.data.favorite) set.add(name); else set.delete(name);
    showToast(r.data.favorite ? (kind === 'album' ? '已收藏专辑' : '已收藏歌手') : '已取消收藏');
    if (kind === 'album') renderAlbumGrid(); else renderArtistList(document.getElementById('searchKeyword').value);
}

export let allArtistsCache = []; // 全量歌手缓存（用于前端搜索过滤，避免每次按键都请求 API）
export let _localSongKeys = null;  // R3-15: title+artist 归一化索引，用于在线搜索「已在库」判断
export let currentPage = 1;
export let songPageSize = parseInt(localStorage.getItem('songPageSize')) || 300;
export const SONG_PAGE_SIZES = [100, 200, 300, 400, 500];
export let albumPageSize = parseInt(localStorage.getItem('albumPageSize')) || 300;
export const ALBUM_PAGE_SIZES = [100, 200, 300, 400, 500];

export function formatDuration(seconds) {
    // R4-06: 秒数必须取整（本机播放 currentTime 是浮点，曾显示 "00:2.109664"）
    if (seconds === null || seconds === undefined || isNaN(Number(seconds))) return '--:--';
    const total = Math.floor(Math.max(0, Number(seconds)));
    const m = Math.floor(total / 60);
    const s = total % 60;
    return `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
}

export function renderSongs(songs) {
    const tb = document.getElementById('songTableBody');
    if (!songs || !songs.length) {
        tb.innerHTML = _musicEmptyStateRow(7);
        return;
    }
    tb.innerHTML = songs.map((s, i) => `
        <tr id="songRow_${s._idx}">
            <td style="width:40px;vertical-align:middle;color:var(--text-primary);">${i+1}</td>
            <td style="vertical-align:middle;">
                <div class="d-flex align-items-center gap-2">
                    <img src="/api/music/cover/${s._idx}" style="width:28px;height:28px;object-fit:cover;border-radius:4px;flex-shrink:0;" onerror="this.src='/static/vinyl.svg'" loading="lazy">
                    <span style="font-size:14px">${escHtml(s.title)}</span>
                    ${s.suspect_reason ? '<span class="badge bg-warning text-dark ms-1" style="font-size:10px;">' + escHtml(s.suspect_reason) + '</span>' : ''}
                </div>
            </td>
            <td style="vertical-align:middle;">
                <div class="d-flex align-items-center gap-2">
                    <img src="${s.artist ? '/api/music/artist_cover?artist=' + encodeURIComponent(s.artist) : '/static/vinyl.svg'}" style="width:28px;height:28px;object-fit:cover;border-radius:50%;flex-shrink:0;" onerror="this.src='/static/vinyl.svg'" loading="lazy">
                    <span style="font-size:14px">${escHtml(s.artist || '-')}</span>
                </div>
            </td>
            <td style="vertical-align:middle;">
                <div class="d-flex align-items-center gap-2">
                    <img src="${s.artist && s.album ? '/api/music/album_cover?artist=' + encodeURIComponent(s.artist) + '&album=' + encodeURIComponent(s.album) : '/static/vinyl.svg'}" style="width:28px;height:28px;object-fit:cover;border-radius:4px;flex-shrink:0;" onerror="this.src='/static/vinyl.svg'" loading="lazy">
                    <span style="font-size:14px">${escHtml(s.album || '-')}</span>
                </div>
            </td>
            <td style="width:90px;vertical-align:middle;font-size:14px">${formatDuration(s.duration)}</td>
            <td style="width:80px;vertical-align:middle"><span class="badge bg-secondary">${escHtml(s.format || '?')}</span></td>
            <td style="vertical-align:middle;">
                <div class="d-flex gap-1">
                <button class="btn btn-sm btn-outline-accent play-btn" onclick="MN.playSong(${s._idx})" title="通过小爱音箱播放">
                    <i class="bi bi-play-fill"></i>
                </button>
                <button class="btn btn-sm btn-outline-accent add-to-pl-btn" data-filepath="${escAttr(s.filepath)}" onclick="MN.showAddToPlaylist(this.dataset.filepath, event)" title="加入歌单">
                    <i class="bi bi-plus-circle"></i>
                </button>
                <button class="btn btn-sm btn-outline-accent fav-btn" data-filepath="${escAttr(s.filepath)}" onclick="MN.toggleFavoriteRow(this)" title="收藏">
                    <i class="bi ${s.favorite ? 'bi-heart-fill' : 'bi-heart'}" style="${s.favorite ? 'color:#ef4444;' : ''}"></i>
                </button>
                <button class="btn btn-sm btn-outline-accent" data-filepath="${escAttr(s.filepath)}" data-title="${escAttr(s.title || '')}" data-artist="${escAttr(s.artist || '')}" onclick="MN.showSongLyrics(this.dataset.filepath,this.dataset.title,this.dataset.artist)" title="查看歌词">
                    <i class="bi bi-music-note-list"></i>
                </button>
                <button class="btn btn-sm btn-outline-accent" data-filepath="${escAttr(s.filepath)}" onclick="MN.showMetadataEditor(this.dataset.filepath)" title="编辑元数据">
                    <i class="bi bi-pencil"></i>
                </button>
                <button class="btn btn-sm btn-outline-danger del-song-btn" data-filepath="${escAttr(s.filepath)}" onclick="MN.deleteSong(this.dataset.filepath)" title="删除">
                    <i class="bi bi-trash"></i>
                </button>
                </div>
            </td>
        </tr>
    `).join('');
    highlightCurrentSong();
}

export function renderCurrentSongPage() {
    const tb = document.getElementById('songTableBody');
    if (!filteredCache.length) {
        // R3-07: 搜索无结果统一空态
        tb.innerHTML = _musicEmptyStateRow(7);
        renderSongPagination();
        return;
    }
    const totalPages = Math.ceil(filteredCache.length / songPageSize) || 1;
    if (currentPage > totalPages) currentPage = totalPages;
    const start = (currentPage - 1) * songPageSize;
    const pageSongs = filteredCache.slice(start, start + songPageSize);
    // Renumber for display (1-based within page, but we need global offset for display)
    // Actually, for display numbering we use the global position
    const offsetDisplay = start;
    tb.innerHTML = pageSongs.map((s, i) => `
        <tr id="songRow_${s._idx}">
            <td style="width:40px;vertical-align:middle;color:var(--text-primary);">${offsetDisplay + i + 1}</td>
            <td style="vertical-align:middle;">
                <div class="d-flex align-items-center gap-2">
                    <img src="/api/music/cover/${s._idx}" style="width:28px;height:28px;object-fit:cover;border-radius:4px;flex-shrink:0;" onerror="this.src='/static/vinyl.svg'" loading="lazy">
                    <span style="font-size:14px">${escHtml(s.title)}</span>
                    ${s.suspect_reason ? '<span class="badge bg-warning text-dark ms-1" style="font-size:10px;">' + escHtml(s.suspect_reason) + '</span>' : ''}
                </div>
            </td>
            <td style="vertical-align:middle;">
                <div class="d-flex align-items-center gap-2">
                    <img src="${s.artist ? '/api/music/artist_cover?artist=' + encodeURIComponent(s.artist) : '/static/vinyl.svg'}" style="width:28px;height:28px;object-fit:cover;border-radius:50%;flex-shrink:0;" onerror="this.src='/static/vinyl.svg'" loading="lazy">
                    <span style="font-size:14px">${escHtml(s.artist || '-')}</span>
                </div>
            </td>
            <td style="vertical-align:middle;">
                <div class="d-flex align-items-center gap-2">
                    <img src="${s.artist && s.album ? '/api/music/album_cover?artist=' + encodeURIComponent(s.artist) + '&album=' + encodeURIComponent(s.album) : '/static/vinyl.svg'}" style="width:28px;height:28px;object-fit:cover;border-radius:4px;flex-shrink:0;" onerror="this.src='/static/vinyl.svg'" loading="lazy">
                    <span style="font-size:14px">${escHtml(s.album || '-')}</span>
                </div>
            </td>
            <td style="width:90px;vertical-align:middle;font-size:14px">${formatDuration(s.duration)}</td>
            <td style="width:80px;vertical-align:middle"><span class="badge bg-secondary">${escHtml(s.format || '?')}</span></td>
            <td>
                <div class="d-flex gap-1">
                <button class="btn btn-sm btn-outline-accent play-btn" onclick="MN.playSong(${s._idx})" title="通过小爱音箱播放">
                    <i class="bi bi-play-fill"></i>
                </button>
                <button class="btn btn-sm btn-outline-accent add-to-pl-btn" data-filepath="${escAttr(s.filepath)}" onclick="MN.showAddToPlaylist(this.dataset.filepath, event)" title="加入歌单">
                    <i class="bi bi-plus-circle"></i>
                </button>
                <button class="btn btn-sm btn-outline-accent fav-btn" data-filepath="${escAttr(s.filepath)}" onclick="MN.toggleFavoriteRow(this)" title="收藏">
                    <i class="bi ${s.favorite ? 'bi-heart-fill' : 'bi-heart'}" style="${s.favorite ? 'color:#ef4444;' : ''}"></i>
                </button>
                <button class="btn btn-sm btn-outline-accent" data-filepath="${escAttr(s.filepath)}" data-title="${escAttr(s.title || '')}" data-artist="${escAttr(s.artist || '')}" onclick="MN.showSongLyrics(this.dataset.filepath,this.dataset.title,this.dataset.artist)" title="查看歌词">
                    <i class="bi bi-music-note-list"></i>
                </button>
                <button class="btn btn-sm btn-outline-accent" data-filepath="${escAttr(s.filepath)}" onclick="MN.showMetadataEditor(this.dataset.filepath)" title="编辑元数据">
                    <i class="bi bi-pencil"></i>
                </button>
                <button class="btn btn-sm btn-outline-danger del-song-btn" data-filepath="${escAttr(s.filepath)}" onclick="MN.deleteSong(this.dataset.filepath)" title="删除">
                    <i class="bi bi-trash"></i>
                </button>
                </div>
            </td>
        </tr>
    `).join('');
    renderSongPagination();
    highlightCurrentSong();
}

export function renderSongPagination() {
    const container = document.getElementById('songPagination');
    const totalPages = Math.ceil(filteredCache.length / songPageSize) || 1;
    if (totalPages <= 1 && filteredCache.length <= Math.min(...SONG_PAGE_SIZES)) {
        container.innerHTML = '';
        return;
    }
    let html = '<div class="d-flex align-items-center justify-content-center gap-2 flex-wrap">';
    html += `<button class="btn btn-sm btn-outline-accent" onclick="MN.goToSongPage(1)" ${currentPage === 1 ? 'disabled' : ''} title="首页"><i class="bi bi-chevron-double-left"></i></button>`;
    html += `<button class="btn btn-sm btn-outline-accent" onclick="MN.goToSongPage(${currentPage - 1})" ${currentPage === 1 ? 'disabled' : ''} title="上一页"><i class="bi bi-chevron-left"></i></button>`;
    html += `<span class="px-2 small" style="color:var(--text-primary);">第 ${currentPage} / ${totalPages} 页</span>`;
    html += `<button class="btn btn-sm btn-outline-accent" onclick="MN.goToSongPage(${currentPage + 1})" ${currentPage === totalPages ? 'disabled' : ''} title="下一页"><i class="bi bi-chevron-right"></i></button>`;
    html += `<button class="btn btn-sm btn-outline-accent" onclick="MN.goToSongPage(${totalPages})" ${currentPage === totalPages ? 'disabled' : ''} title="末页"><i class="bi bi-chevron-double-right"></i></button>`;
    // 每页数量选择器
    html += '<div class="d-flex align-items-center gap-1"><small style="color:var(--text-secondary);">每页</small>';
    html += '<select class="form-select form-select-dark form-select-sm" style="width:auto;display:inline-block;" onchange="MN.changePageSize(this.value)">';
    SONG_PAGE_SIZES.forEach(s => {
        html += `<option value="${s}" ${s === songPageSize ? 'selected' : ''}>${s}</option>`;
    });
    html += '</select><small style="color:var(--text-secondary);">条</small></div>';
    html += '</div>';
    container.innerHTML = html;
}

export function goToSongPage(page) {
    const totalPages = Math.ceil(filteredCache.length / songPageSize) || 1;
    if (page < 1 || page > totalPages) return;
    currentPage = page;
    renderCurrentSongPage();
}

export function changePageSize(newSize) {
    songPageSize = parseInt(newSize);
    localStorage.setItem('songPageSize', songPageSize);
    currentPage = 1;
    renderCurrentSongPage();
}

export function sortSongs(field) {
    sortOrder = sortOrder === 'asc' ? 'desc' : 'asc';
    filteredCache.sort((a, b) => {
        const va = (a[field] || '').toLowerCase();
        const vb = (b[field] || '').toLowerCase();
        return sortOrder === 'asc' ? va.localeCompare(vb) : vb.localeCompare(va);
    });
    currentPage = 1;
    renderCurrentSongPage();
    document.getElementById('sortTitleBtn').innerHTML =
        `<i class="bi bi-arrow-${sortOrder === 'asc' ? 'down' : 'up'}"></i>`;
    localStorage.setItem('musicnest_songSortOrder', sortOrder);
}

// ===== 专辑网格视图 =====
export let currentView = 'list';

export function setSongView(view) {
    currentView = view;
    document.getElementById('viewSongBtn').classList.toggle('active', view === 'list');
    document.getElementById('viewAlbumBtn').classList.toggle('active', view === 'grid');
    document.getElementById('viewArtistBtn').classList.toggle('active', view === 'artist');
    // R3-14: 窄屏 pill 同步高亮
    document.querySelectorAll('#musicFilterPills [data-mview-type]').forEach(b => {
        b.classList.toggle('active', b.dataset.mviewType === view);
    });
    document.getElementById('songTableContainer').classList.toggle('d-none', view !== 'list');
    document.getElementById('albumGridContainer').classList.toggle('d-none', view !== 'grid');
    document.getElementById('artistGridContainer').classList.toggle('d-none', view !== 'artist');
    const dupContainer = document.getElementById('duplicatesContainer');
    if (dupContainer) dupContainer.classList.add('d-none');

    // Move search box to the appropriate header slot
    const searchGroup = document.getElementById('searchGroup');
    let targetSlot;
    if (view === 'list') targetSlot = document.getElementById('songListSearchSlot');
    else if (view === 'grid') targetSlot = document.getElementById('albumListSearchSlot');
    else targetSlot = document.getElementById('artistListSearchSlot');
    if (searchGroup.parentElement !== targetSlot) {
        targetSlot.appendChild(searchGroup);
    }
    localStorage.setItem("musicnest_currentView", view);
    const placeholders = { list: '搜索歌曲...', grid: '搜索专辑...', artist: '搜索歌手...' };
    document.getElementById('searchKeyword').placeholder = placeholders[view] || '搜索...';

    if (view === 'artist') {
        renderArtistList(document.getElementById('searchKeyword').value);
    } else {
        filterSongs(document.getElementById('searchKeyword').value);
    }
}

// R3-14: 窄屏「更多」面板
export function toggleMusicMore() {
    const panel = document.getElementById('musicMorePanel');
    if (!panel) return;
    panel.classList.toggle('d-none');
}

export function renderAlbumGrid() {
    const albums = {};
    filteredCache.forEach((s, i) => {
        const albumKey = (s.album || '未知专辑') + '|||' + (s.artist || '');
        if (!albums[albumKey]) {
            albums[albumKey] = {album: s.album || '未知专辑', artist: s.artist || '', songs: [], origIdx: s._idx};
        }
        albums[albumKey].songs.push(s);
    });

    let albumList = Object.values(albums);
    const sortVal = document.getElementById('albumSortSelect').value;
    if (sortVal === 'album-asc') {
        albumList.sort((a, b) => a.album.localeCompare(b.album, 'zh'));
    } else if (sortVal === 'album-desc') {
        albumList.sort((a, b) => b.album.localeCompare(a.album, 'zh'));
    } else if (sortVal === 'songs-desc') {
        albumList.sort((a, b) => b.songs.length - a.songs.length);
    } else if (sortVal === 'artist-asc') {
        albumList.sort((a, b) => a.artist.localeCompare(b.artist, 'zh'));
    }

    const container = document.getElementById('albumGridView');
    const _akw = _searchKeyword();
    document.getElementById('albumCount').textContent = _akw
        ? `筛选 ${albumList.length} 张` : `共 ${albumList.length} 张`;
    if (!albumList.length) {
        // R3-07: 专辑视图空态
        container.innerHTML = _musicEmptyStateBlock();
        const pagContainer = document.getElementById('albumPagination');
        if (pagContainer) pagContainer.innerHTML = '';
        return;
    }

    // Album pagination
    const totalAlbumPages = Math.ceil(albumList.length / albumPageSize) || 1;
    if (currentPage > totalAlbumPages) currentPage = totalAlbumPages;
    const start = (currentPage - 1) * albumPageSize;
    const pageAlbums = albumList.slice(start, start + albumPageSize);

    container.innerHTML = pageAlbums.map((a, i) => `
        <div class="col">
            <div class="album-card" data-album="${escAttr(a.album)}" data-artist="${escAttr(a.artist)}" onclick="MN.showAlbumSongs(this.dataset.album, this.dataset.artist)">
                <div style="position:relative;">
                    <img src="/api/music/cover/${a.origIdx}" alt="${escAttr(a.album)}"
                         onerror="this.src='/static/vinyl.svg'" loading="lazy">
                    <span style="position:absolute;top:4px;left:4px;background:var(--accent);color:#000;border-radius:4px;padding:1px 7px;font-size:11px;font-weight:700;line-height:1.4;z-index:1;">${start + i + 1}</span>
                </div>
                <div class="album-card-body">
                    <div class="album-card-title">${escHtml(a.album)}</div>
                    <div class="album-card-artist">${escHtml(a.artist) || '-'} · ${a.songs.length}首</div>
                    <button class="btn btn-sm btn-accent w-100 mt-1" data-album="${escAttr(a.album)}" data-artist="${escAttr(a.artist)}" onclick="event.stopPropagation();MN.playAlbumSongs(this.dataset.album, this.dataset.artist)">
                        <i class="bi bi-play-fill"></i> 播放全部
                    </button>
                    <button class="btn btn-sm btn-outline-accent w-100 mt-1" data-album="${escAttr(a.album)}" onclick="event.stopPropagation();MN.toggleFavoriteEntity('album', this.dataset.album)" title="收藏专辑">
                        <i class="bi ${_isFavoriteEntity('album', a.album) ? 'bi-heart-fill' : 'bi-heart'}" style="${_isFavoriteEntity('album', a.album) ? 'color:#ef4444;' : ''}"></i> 收藏专辑
                    </button>
                    <button class="btn btn-sm btn-outline-danger w-100 mt-1" data-album="${encodeURIComponent(a.album)}" data-artist="${encodeURIComponent(a.artist)}" onclick="event.stopPropagation();MN.deleteAlbum(this.dataset.album, this.dataset.artist)">
                        <i class="bi bi-trash"></i> 删除
                    </button>
                </div>
            </div>
        </div>
    `).join('');

    // Render album pagination
    const pagContainer = document.getElementById('albumPagination');
    if (totalAlbumPages <= 1 && albumList.length <= Math.min(...ALBUM_PAGE_SIZES)) {
        pagContainer.innerHTML = '';
    } else {
        pagContainer.innerHTML = `<div class="d-flex align-items-center justify-content-center gap-2 flex-wrap">
            <button class="btn btn-sm btn-outline-accent" onclick="MN.goToAlbumPage(1)" ${currentPage === 1 ? 'disabled' : ''} title="首页"><i class="bi bi-chevron-double-left"></i></button>
            <button class="btn btn-sm btn-outline-accent" onclick="MN.goToAlbumPage(${currentPage - 1})" ${currentPage === 1 ? 'disabled' : ''} title="上一页"><i class="bi bi-chevron-left"></i></button>
            <span class="px-2 small" style="color:var(--text-primary);">第 ${currentPage} / ${totalAlbumPages} 页</span>
            <button class="btn btn-sm btn-outline-accent" onclick="MN.goToAlbumPage(${currentPage + 1})" ${currentPage === totalAlbumPages ? 'disabled' : ''} title="下一页"><i class="bi bi-chevron-right"></i></button>
            <button class="btn btn-sm btn-outline-accent" onclick="MN.goToAlbumPage(${totalAlbumPages})" ${currentPage === totalAlbumPages ? 'disabled' : ''} title="末页"><i class="bi bi-chevron-double-right"></i></button>
            <div class="d-flex align-items-center gap-1"><small style="color:var(--text-secondary);">每页</small>
            <select class="form-select form-select-dark form-select-sm" style="width:auto;display:inline-block;" onchange="MN.changeAlbumPageSize(this.value)">
            ${ALBUM_PAGE_SIZES.map(s => `<option value="${s}" ${s === albumPageSize ? 'selected' : ''}>${s}</option>`).join('')}
            </select><small style="color:var(--text-secondary);">张</small></div>
        </div>`;
    }
}

export function goToAlbumPage(page) {
    const albums = {};
    filteredCache.forEach((s) => {
        const albumKey = (s.album || '未知专辑') + '|||' + (s.artist || '');
        if (!albums[albumKey]) albums[albumKey] = true;
    });
    const totalAlbumPages = Math.ceil(Object.keys(albums).length / albumPageSize) || 1;
    if (page < 1 || page > totalAlbumPages) return;
    currentPage = page;
    renderAlbumGrid();
}

export function changeAlbumPageSize(newSize) {
    albumPageSize = parseInt(newSize);
    localStorage.setItem('albumPageSize', albumPageSize);
    currentPage = 1;
    renderAlbumGrid();
}

export function escAttr(s) {
    if (!s) return '';
    return s.replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/'/g, '&#39;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}

export function showArtistSongs(artist) {
    const songs = songsCache.filter(s => (s.artist || '') === artist);
    document.getElementById('albumSongsModalTitle').textContent =
        artist + ' 共 ' + songs.length + ' 首';
    document.getElementById('albumSongsTableBody').innerHTML = songs.map((s, i) => `
        <tr>
            <td style="width:40px;color:var(--text-primary);vertical-align:middle;">${i + 1}</td>
            <td style="vertical-align:middle;"><i class="bi bi-file-earmark-music me-2 text-accent"></i>${escHtml(s.title)}</td>
            <td class="small" style="vertical-align:middle;">${formatDuration(s.duration)}</td>
            <td style="vertical-align:middle;"><span class="badge bg-secondary">${escHtml(s.format || '?')}</span></td>
            <td style="vertical-align:middle;">
                <button class="btn btn-sm btn-outline-accent play-btn" onclick="MN.playSongFromList(${i}, '_artistSongsList')">
                    <i class="bi bi-play-fill"></i>
                </button>
            </td>
        </tr>
    `).join('');
    window._artistSongsList = songs;
    const modal = bootstrap.Modal.getOrCreateInstance(document.getElementById('albumSongsModal'));
    modal.show();
}

export function showAlbumSongs(album, artist) {
    const songs = songsCache.filter(s =>
        (s.album || '未知专辑') === album && (s.artist || '') === artist
    );
    document.getElementById('albumSongsModalTitle').textContent =
        album + ' - ' + (artist || '未知歌手') + ' 共 ' + songs.length + ' 首';
    document.getElementById('albumSongsTableBody').innerHTML = songs.map((s, i) => `
        <tr>
            <td style="width:40px;color:var(--text-primary);vertical-align:middle;">${i + 1}</td>
            <td style="vertical-align:middle;"><i class="bi bi-file-earmark-music me-2 text-accent"></i>${escHtml(s.title)}</td>
            <td class="small" style="vertical-align:middle;">${formatDuration(s.duration)}</td>
            <td style="vertical-align:middle;"><span class="badge bg-secondary">${escHtml(s.format || '?')}</span></td>
            <td style="vertical-align:middle;">
                <button class="btn btn-sm btn-outline-accent play-btn" onclick="MN.playSongFromList(${i}, '_albumSongsList')">
                    <i class="bi bi-play-fill"></i>
                </button>
            </td>
        </tr>
    `).join('');
    window._albumSongsList = songs;
    const modal = bootstrap.Modal.getOrCreateInstance(document.getElementById('albumSongsModal'));
    modal.show();
}

// 从指定列表播放（替换播放列表，非增量）
export async function playSongFromList(index, listVar) {
    const songs = window[listVar] || [];
    if (songs.length === 0) { showToast('没有可播放的歌曲', 'danger'); return; }
    playSongByList(songs, index);
}

// ===== P2-2: 播放设备选择 =====
export async function refreshPlayerDeviceSelect() {
    const sel = document.getElementById('playerDeviceSelect');
    if (!sel) return;
    try {
        const [devR, cfgR] = await Promise.all([api('/api/devices'), api('/api/config')]);
        // R3-03: 顺带更新「0 台启用设备」横幅（接口失败时隐藏）
        if (devR.code === 0 && Array.isArray(devR.data)) {
            window._devices = devR.data;
            updateDeviceEnableBanner(devR.data);
        } else {
            updateDeviceEnableBanner([]);
        }
        const devices = (devR.data || []).filter(d => d.selected || d.presence === 'online');
        const preferred = (cfgR.data && cfgR.data.preferred_device_id) || '';
        if (!devices.length) {
            sel.innerHTML = '<option value="">无可用设备</option>';
            return;
        }
        sel.innerHTML = devices.map(d => {
            // R4-11: 全站优先显示本地别名
            const rawName = d.display_name || d.name || d.deviceID || '';
            const label = rawName.slice(0, 14) + (d.presence === 'online' ? '' : '（离线）');
            return '<option value="' + escAttr(d.deviceID) + '">' + escHtml(label) + '</option>';
        }).join('');
        if (preferred && devices.some(d => d.deviceID === preferred)) {
            sel.value = preferred;
        }
    } catch (e) { /* 静默 */ }
}

export async function changePreferredDevice(deviceId) {
    if (!deviceId) return;
    const r = await api('/api/config', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({preferred_device_id: deviceId})
    });
    if (r.code === 0) showToast('已切换播放设备');
    else showToast(r.msg || '切换失败', 'danger');
}

// ===== R3-16: 统一播放设备解析 =====
// 优先 #playerDeviceSelect（preferred_device_id），否则第一台 online 且 selected 的设备
export async function resolvePlayDevice() {
    const sel = document.getElementById('playerDeviceSelect');
    const preferredId = (sel && sel.value) || '';
    const devR = await api('/api/devices');
    const devices = devR.data || [];
    if (preferredId) {
        const pref = devices.find(d => d.deviceID === preferredId);
        if (pref && pref.presence === 'online' && pref.selected) {
            return {device: pref, devices: devices};
        }
    }
    const fallback = devices.find(d => d.presence === 'online' && d.selected);
    return {device: fallback || null, devices: devices};
}

export function _noDeviceToast(devices) {
    const list = devices || [];
    if (!list.some(d => d.presence === 'online')) {
        showToast('没有在线的小爱音箱设备，请先确保设备已连接', 'danger');
    } else if (!list.some(d => d.selected)) {
        showToast('没有已启用的设备，请前往设备管理页启用', 'danger');
    } else {
        showToast('没有已启用且在线的小爱音箱设备', 'danger');
    }
}

// ===== 本地实时过滤 =====
export function _searchKeyword() {
    const el = document.getElementById('searchKeyword');
    return ((el && el.value) || '').trim();
}

// R3-07: 统一空态（图标 + 没有匹配结果 + 清除搜索 / 去在线下载）
export function _musicEmptyStateRow(colspan) {
    const kw = _searchKeyword();
    if (kw) {
        return '<tr><td colspan="' + colspan + '"><div class="mn-empty">' +
            '<i class="bi bi-search"></i>没有匹配结果' +
            '<div class="small mt-1">关键词「' + escHtml(kw) + '」在本地曲库中没有命中</div>' +
            '<div class="mn-empty-actions">' +
            '<button class="btn btn-sm btn-outline-accent" onclick="MN.clearSearch()">清除搜索</button>' +
            '<button class="btn btn-sm btn-accent" onclick="MN.goOnlineDownload()">去在线下载</button>' +
            '</div></div></td></tr>';
    }
    return '<tr><td colspan="' + colspan + '"><div class="mn-empty"><i class="bi bi-music-note-list"></i>' +
        '暂无歌曲<div class="small mt-1">点击「开始扫描」索引 NAS 音乐库</div></div></td></tr>';
}

export function _musicEmptyStateBlock() {
    const kw = _searchKeyword();
    if (kw) {
        return '<div class="col-12"><div class="mn-empty"><i class="bi bi-search"></i>没有匹配结果' +
            '<div class="small mt-1">关键词「' + escHtml(kw) + '」在本地曲库中没有命中</div>' +
            '<div class="mn-empty-actions">' +
            '<button class="btn btn-sm btn-outline-accent" onclick="MN.clearSearch()">清除搜索</button>' +
            '<button class="btn btn-sm btn-accent" onclick="MN.goOnlineDownload()">去在线下载</button>' +
            '</div></div></div>';
    }
    return '<div class="col-12"><div class="mn-empty"><i class="bi bi-collection"></i>暂无数据</div></div>';
}

// R3-07: 计数改为「筛选 N / 共 M」并同步清除按钮
export function _updateMusicCounts() {
    const kw = _searchKeyword();
    const el = document.getElementById('songCount');
    if (el) {
        el.textContent = kw
            ? `筛选 ${filteredCache.length} / 共 ${songsCache.length}`
            : `共 ${songsCache.length} 首`;
    }
    const clearBtn = document.getElementById('searchClearBtn');
    if (clearBtn) clearBtn.classList.toggle('d-none', !kw);
}

export function clearSearch() {
    const input = document.getElementById('searchKeyword');
    if (input) input.value = '';
    filterSongs('');
}

export function goOnlineDownload() {
    const kw = _searchKeyword();
    navTo('online-download');
    const input = document.getElementById('onlineSearchKeyword');
    if (input) {
        input.value = kw;
        try { input.focus(); } catch (e) { /* 忽略 */ }
    }
}

export function filterSongs(kw) {
    kw = (kw || '').toLowerCase().trim();
    if (!kw) {
        filteredCache = [...songsCache];
    } else {
        filteredCache = songsCache.filter(s => {
            const title = (s.title || '').toLowerCase();
            const artist = (s.artist || '').toLowerCase();
            const album = (s.album || '').toLowerCase();
            return title.includes(kw) || artist.includes(kw) || album.includes(kw);
        });
    }
    // R3-07: 不再把关键词写进 localStorage（刷新后不自动恢复上次搜索）
    localStorage.removeItem('musicnest_searchKeyword');
    // 应用当前排序
    filteredCache.sort((a, b) => {
        const va = (a.title || '').toLowerCase();
        const vb = (b.title || '').toLowerCase();
        return sortOrder === 'asc' ? va.localeCompare(vb) : vb.localeCompare(va);
    });
    currentPage = 1;
    if (currentView === 'grid') {
        renderAlbumGrid();
    } else if (currentView === 'artist') {
        renderArtistList(kw);
    } else {
        renderCurrentSongPage();
    }
    _updateMusicCounts();
}

export async function renderArtistList(kw) {
    kw = (kw || '').toLowerCase().trim();
    // 仅在缓存为空时拉取（删除歌手后会清空缓存触发重新拉取）
    if (allArtistsCache.length === 0) {
        const r = await api('/api/music/artists');
        allArtistsCache = r.data || [];
    }
    let artists = [...allArtistsCache];
    // 应用搜索过滤
    if (kw) {
        artists = artists.filter(a => (a.name || '').toLowerCase().includes(kw));
    }
    // R3-07: 计数改为「筛选 N / 共 M」
    document.getElementById('artistCount').textContent = kw
        ? `筛选 ${artists.length} / 共 ${allArtistsCache.length}`
        : '共 ' + artists.length + ' 个';
    if (!artists.length) {
        document.getElementById('artistGridView').innerHTML = _musicEmptyStateBlock();
        return;
    }
    const sort = document.getElementById('artistSortSelect').value;
    if (sort === 'name-desc') artists.sort((a,b) => b.name.localeCompare(a.name));
    else if (sort === 'songs-desc') artists.sort((a,b) => b.song_count - a.song_count);
    else artists.sort((a,b) => a.name.localeCompare(b.name));
    document.getElementById('artistGridView').innerHTML = artists.map(a => {
        // 始终通过 API 获取封面（后端会 fallback 到 vinyl.svg）
        const coverUrl = '/api/music/artist_cover?artist=' + encodeURIComponent(a.name);
        return '<div class="col"><div class="album-card card-dark h-100 text-center p-3" style="cursor:pointer;" data-name="' + escAttr(a.name) + '" onclick="MN.showArtistSongs(this.dataset.name)">'
            + '<img src="' + coverUrl + '" style="width:160px;height:160px;border-radius:50%;object-fit:cover;margin:0 auto 8px;" onerror="this.src=\'/static/vinyl.svg\'">'
            + '<div style="font-size:14px;color:#fff;font-weight:500;">' + escHtml(a.name) + '</div>'
            + '<small class="text-muted">' + a.song_count + ' 首歌曲</small>'
            + '<div class="mt-2 d-flex gap-1 justify-content-center align-items-center">'
            + '<button class="btn btn-sm btn-accent" data-name="' + escAttr(a.name) + '" onclick="event.stopPropagation();MN.playArtistSongs(this.dataset.name)" title="播放该歌手所有歌曲"><i class="bi bi-play-fill"></i> 播放全部</button>'
            + '<button class="btn btn-sm btn-outline-accent" data-name="' + escAttr(a.name) + '" onclick="event.stopPropagation();MN.toggleFavoriteEntity(\'artist\', this.dataset.name)" title="收藏歌手"><i class="bi ' + (_isFavoriteEntity('artist', a.name) ? 'bi-heart-fill' : 'bi-heart') + '" style="' + (_isFavoriteEntity('artist', a.name) ? 'color:#ef4444;' : '') + '"></i></button>'
            + '<button class="btn btn-sm btn-outline-danger" data-name="' + escAttr(a.name) + '" onclick="event.stopPropagation();MN.deleteArtist(this.dataset.name)"><i class="bi bi-trash"></i></button>'
            + '</div></div></div>';
    }).join('');
}

export async function playArtistSongs(name) {
    // 获取该歌手的所有歌曲
    const r = await api('/api/music/songs?limit=' + SONG_FETCH_LIMIT);
    const allSongs = (r.data && r.data.songs) || [];
    const artistSongs = allSongs.filter(s => s.artist === name);
    if (artistSongs.length === 0) {
        showToast('未找到该歌手的歌曲', 'danger');
        return;
    }
    playSongByList(artistSongs, 0);
}

// ===== P2-3: 元数据编辑 =====
export let _editingMetadataPath = '';

export function showMetadataEditor(filepath) {
    const song = (songsCache || []).find(s => s.filepath === filepath);
    if (!song) { showToast('未找到歌曲信息', 'danger'); return; }
    _editingMetadataPath = filepath;
    document.getElementById('metaTitle').value = song.title || '';
    document.getElementById('metaArtist').value = song.artist || '';
    document.getElementById('metaAlbum').value = song.album || '';
    document.getElementById('metaFetchCover').checked = true;
    const modalEl = document.getElementById('metadataModal');
    bootstrap.Modal.getOrCreateInstance(modalEl).show();
}

export async function saveMetadata() {
    if (!_editingMetadataPath) return;
    const btn = document.getElementById('btnSaveMetadata');
    btn.disabled = true;
    btn.textContent = '保存中...';
    const r = await api('/api/music/metadata', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
            filepath: _editingMetadataPath,
            title: document.getElementById('metaTitle').value.trim(),
            artist: document.getElementById('metaArtist').value.trim(),
            album: document.getElementById('metaAlbum').value.trim(),
            fetch_cover: document.getElementById('metaFetchCover').checked,
        })
    });
    btn.disabled = false;
    btn.textContent = '保存';
    if (r.code === 0) {
        bootstrap.Modal.getOrCreateInstance(document.getElementById('metadataModal')).hide();
        showToast('歌曲信息已更新');
        await loadSongList();
    } else {
        showToast('保存失败: ' + (r.msg || '未知错误'), 'danger');
    }
}

// R3-23: 删除前统计影响面（文件数 + 目录）
export function _deleteImpact(songs) {
    const list = songs || [];
    const dirs = Array.from(new Set(list.map(s => {
        const fp = s.filepath || '';
        const i = fp.lastIndexOf('/');
        return i > 0 ? fp.slice(0, i) : fp;
    }).filter(Boolean)));
    return {count: list.length, dirs: dirs};
}

export function _deleteImpactText(impact) {
    const dirText = impact.dirs.length
        ? (impact.dirs.length === 1 ? impact.dirs[0] : impact.dirs.slice(0, 3).join('、') + (impact.dirs.length > 3 ? ' 等 ' + impact.dirs.length + ' 个目录' : ''))
        : '-';
    return '将删除 ' + impact.count + ' 个文件\n目录：' + dirText + '\n（歌词等同名文件也会删除，操作不可恢复）';
}

export async function deleteSong(filepath) {
    const song = (songsCache || []).find(s => s.filepath === filepath);
    const impact = _deleteImpact(song ? [song] : []);
    if (!confirm('确定要删除这首歌曲吗？\n\n' + _deleteImpactText(impact))) return;
    // 后端删除接口已改为按 filepath 定位（DELETE /api/music/song）
    const r = await api('/api/music/song', {
        method: 'DELETE',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({filepath: filepath})
    });
    if (r.code === 0) {
        showToast('已删除');
        currentPage = 1;
        loadSongList();
    } else showToast('删除失败: ' + (r.msg || '未知错误'), 'danger');
}

export async function deleteArtist(name) {
    const songs = (songsCache || []).filter(s => (s.artist || '') === name);
    const impact = _deleteImpact(songs);
    if (!confirm('确定要删除歌手 "' + name + '" 及其所有歌曲吗？\n\n' + _deleteImpactText(impact))) return;
    const r = await api('/api/music/artist/' + encodeURIComponent(name) + '/delete', {method: 'POST'});
    if (r.code === 0) {
        showToast(r.msg);
        allArtistsCache = []; // 清空缓存，下次渲染时重新拉取
        renderArtistList(document.getElementById('searchKeyword').value);
        loadSongList();
    } else showToast('删除失败: ' + (r.msg || '未知错误'), 'danger');
}

export async function deleteAlbum(albumName, artistName) {
    const album = decodeURIComponent(albumName);
    const artist = decodeURIComponent(artistName);
    const songs = (songsCache || []).filter(s =>
        (s.album || '未知专辑') === album && (s.artist || '') === artist);
    const impact = _deleteImpact(songs);
    if (!confirm('确定要删除专辑 "' + album + '" 的所有歌曲吗？\n\n' + _deleteImpactText(impact))) return;
    const r = await api('/api/music/album/' + albumName + '/' + artistName + '/delete', {method: 'POST'});
    if (r.code === 0) {
        showToast(r.msg);
        setSongView('grid');
        loadSongList();
    } else showToast('删除失败: ' + (r.msg || '未知错误'), 'danger');
}

export function setSongsCache(v) { songsCache = v; }

export function setFilteredCache(v) { filteredCache = v; }

export function setLocalSongKeys(v) { _localSongKeys = v; }
