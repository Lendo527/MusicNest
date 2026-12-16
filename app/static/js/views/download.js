/* MusicNest 前端模块（R6-A11 拆分，行为不变） */
import { SONG_FETCH_LIMIT, _localSongKeys, escAttr, setLocalSongKeys, setSongsCache, songsCache } from './music.js';
import { api } from '../core/api.js';
import { escHtml, showToast } from '../core/ui.js';
import { neteaseCookieConfigured } from './settings.js';

export let onlineDownloadResults = [];     // 原始搜索结果（平铺），保持向后兼容
export let onlineSearchResults = [];       // 原始搜索结果（新变量名）
export let onlineSearchType = 'song';      // 当前搜索类型
export let onlineMergedGroups = [];        // 合并后的分组 [{title, artist, cover, sources: [SearchResult]}]

// ===== R3-19: 在线搜索历史（localStorage 最近 10 条）=====
export const SEARCH_HISTORY_KEY = 'musicnest_onlineSearchHistory';

export function _getSearchHistory() {
    try {
        const arr = JSON.parse(localStorage.getItem(SEARCH_HISTORY_KEY) || '[]');
        return Array.isArray(arr) ? arr.filter(x => typeof x === 'string') : [];
    } catch (e) {
        return [];
    }
}

export function _pushSearchHistory(kw) {
    const val = (kw || '').trim();
    if (!val) return;
    const list = _getSearchHistory().filter(x => x !== val);
    list.unshift(val);
    try { localStorage.setItem(SEARCH_HISTORY_KEY, JSON.stringify(list.slice(0, 10))); } catch (e) { /* 忽略 */ }
}

export function showSearchHistory() {
    const panel = document.getElementById('onlineSearchHistory');
    if (!panel) return;
    const list = _getSearchHistory();
    if (!list.length) { panel.classList.add('d-none'); return; }
    panel.innerHTML = list.map(kw =>
        '<div class="sh-item" data-kw="' + escAttr(kw) + '" onclick="MN.useSearchHistory(this.dataset.kw)">' +
        '<i class="bi bi-clock-history"></i><span class="flex-grow-1">' + escHtml(kw) + '</span></div>'
    ).join('') +
        '<div class="sh-item text-muted" onclick="MN.clearSearchHistory()"><i class="bi bi-trash"></i>清空历史</div>';
    panel.classList.remove('d-none');
}

export function hideSearchHistoryDelayed() {
    setTimeout(() => {
        const panel = document.getElementById('onlineSearchHistory');
        if (panel) panel.classList.add('d-none');
    }, 180);
}

export function useSearchHistory(kw) {
    const input = document.getElementById('onlineSearchKeyword');
    if (input) input.value = kw;
    const panel = document.getElementById('onlineSearchHistory');
    if (panel) panel.classList.add('d-none');
    searchOnline();
}

export function clearSearchHistory() {
    try { localStorage.removeItem(SEARCH_HISTORY_KEY); } catch (e) { /* 忽略 */ }
    const panel = document.getElementById('onlineSearchHistory');
    if (panel) panel.classList.add('d-none');
}

// R3-15: 本地曲库 title+artist 归一化索引（小写、去空格标点）
export function _localSongKeySet() {
    if (_localSongKeys) return _localSongKeys;
    const set = new Set();
    (songsCache || []).forEach(s => {
        set.add(_normSongKey(s.title) + '|' + _normSongKey(s.artist));
    });
    setLocalSongKeys(set);
    return set;
}

export function _isInLocalLibrary(title, artist) {
    return _localSongKeySet().has(_normSongKey(title) + '|' + _normSongKey(artist));
}

export function switchSearchType(type) {
    onlineSearchType = type;
    // 切换 Tab 按钮状态
    document.querySelectorAll('#searchTypeGroup .btn').forEach(btn => {
        if (btn.dataset.type === type) {
            btn.classList.add('active');
        } else {
            btn.classList.remove('active');
        }
    });
    // 更新 placeholder
    const placeholders = { song: '输入歌曲名', artist: '输入歌手名', album: '输入专辑名' };
    document.getElementById('onlineSearchKeyword').placeholder = placeholders[type] || '输入搜索关键词';
    // 隐藏结果和详情
    document.getElementById('onlineSearchResults').classList.add('d-none');
    document.getElementById('onlineArtistDetail').classList.add('d-none');
    document.getElementById('onlineAlbumDetail').classList.add('d-none');
    document.getElementById('onlineBackBtn').classList.add('d-none');
}

// R4-01: 搜索取消（AbortController）
export let _onlineSearchAbort = null;

export function cancelOnlineSearch() {
    if (_onlineSearchAbort) {
        _onlineSearchAbort.abort();
        _onlineSearchAbort = null;
    }
    const btn = document.getElementById('onlineSearchBtn');
    if (btn) { btn.disabled = false; btn.innerHTML = '<i class="bi bi-search"></i> 搜索'; }
    document.getElementById('onlineSearchCancelBtn').classList.add('d-none');
    showToast('已取消搜索');
}

export function _renderSearchErrors(errors) {
    const el = document.getElementById('onlineSearchErrors');
    if (!el) return;
    if (!errors || errors.length === 0) { el.classList.add('d-none'); el.innerHTML = ''; return; }
    el.classList.remove('d-none');
    // R5-02(优化): 音源不可用（红）与真 0 条（灰）分色，用户能判断"是音源坏了还是没这首歌"
    el.innerHTML = errors.map(e => {
        const hard = (e.level || 'error') === 'error';
        const cls = hard ? 'text-danger' : 'text-muted';
        const icon = hard ? 'bi-wifi-off' : 'bi-search';
        // R6-07(优化): 失败原因最多两行，超出省略；完整内容放 title
        const reason = e.reason || (e.source + ' 搜索失败');
        return `<div class="${cls}" style="display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;" title="${escAttr(reason)}"><i class="bi ${icon}"></i> ${escHtml(reason)}` +
            (hard && e.source && e.source !== 'kuwo' ? ' <button class="btn btn-sm btn-link p-0 small" onclick="MN.useOnlySource(\'kuwo\')">改用酷我</button>' : '') +
            '</div>';
    }).join('');
}

export function useOnlySource(src) {
    const sel = document.getElementById('onlineSearchSource');
    if (!sel) return;
    sel.value = src;
    searchOnline();
}

export async function searchOnline() {
    const kw = document.getElementById('onlineSearchKeyword').value.trim();
    if (!kw) { showToast('请输入搜索关键词', 'danger'); return; }
    const source = document.getElementById('onlineSearchSource').value;

    // R4-01: 新搜索取消上一次未完成的请求
    if (_onlineSearchAbort) _onlineSearchAbort.abort();
    const controller = new AbortController();
    _onlineSearchAbort = controller;

    // 清空上一次的结果
    onlineSearchResults = [];
    onlineMergedGroups = [];
    document.getElementById('onlineSearchTableBody').innerHTML = '';
    _renderSearchErrors([]);

    // 搜索按钮转圈 + 显示取消
    const btn = document.getElementById('onlineSearchBtn');
    btn.disabled = true;
    btn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span> 搜索中...';
    document.getElementById('onlineSearchCancelBtn').classList.remove('d-none');

    // 隐藏详情页
    document.getElementById('onlineArtistDetail').classList.add('d-none');
    document.getElementById('onlineAlbumDetail').classList.add('d-none');
    document.getElementById('onlineBackBtn').classList.add('d-none');

    // R4-01: "全部音源"拆成两个独立请求——酷我 0.5s 先渲染，网易云超时不再拖住整体
    const sources = source === 'all' ? ['kuwo', 'netease'] : [source];
    const errors = [];
    let firstRendered = false;

    // R6-B3: 分页状态（新搜索从 0 开始）
    onlineSearchKw = kw;
    onlineSearchSourceValue = source;
    onlineSearchOffset = 0;
    onlineSearchHasMore = false;
    _updateSearchMoreUI(false, 0);

    const fetchSource = async (src, offset) => {
        const r = await api(
            '/api/search/online?keyword=' + encodeURIComponent(kw) +
            '&search_type=' + onlineSearchType + '&source=' + src +
            '&limit=' + ONLINE_SEARCH_PAGE + '&offset=' + offset,
            { signal: controller.signal }
        );
        if (controller.signal.aborted) return null;
        if (r.code === 0) {
            onlineSearchResults = onlineSearchResults.concat(r.data || []);
            onlineDownloadResults = onlineSearchResults;
            if (r.has_more) onlineSearchHasMore = true;
        }
        if (r.errors && r.errors.length) errors.push(...r.errors);
        _renderSearchErrors(errors);
        // 分源渐进渲染：先到的音源立即可见
        if (onlineSearchType === 'song') renderSongResults();
        else if (onlineSearchType === 'artist') renderArtistResults();
        else renderAlbumResults();
        firstRendered = true;
        return r;
    };

    try {
        await Promise.all(sources.map(src => fetchSource(src, 0)));
    } finally {
        if (_onlineSearchAbort === controller) {
            _onlineSearchAbort = null;
            btn.disabled = false;
            btn.innerHTML = '<i class="bi bi-search"></i> 搜索';
            document.getElementById('onlineSearchCancelBtn').classList.add('d-none');
        }
    }
    if (controller.signal.aborted) return;
    _updateSearchMoreUI(onlineSearchHasMore, onlineSearchResults.length);
    _pushSearchHistory(kw);  // R3-19: 记录搜索历史
    if (!firstRendered) _renderSearchErrors(errors.length ? errors : [{ source: '', reason: '搜索失败，请稍后重试' }]);
}

// ===== R6-B3: 在线搜索分页 / 加载更多 =====
export const ONLINE_SEARCH_PAGE = 30;
export let onlineSearchOffset = 0;
export let onlineSearchHasMore = false;
export let onlineSearchKw = '';
export let onlineSearchSourceValue = 'all';

export function _updateSearchMoreUI(hasMore, loaded) {
    const wrap = document.getElementById('onlineSearchMoreWrap');
    const btn = document.getElementById('onlineSearchMoreBtn');
    const hint = document.getElementById('onlineSearchMoreHint');
    if (!wrap) return;
    wrap.classList.toggle('d-none', !hasMore && !loaded);
    if (btn) btn.classList.toggle('d-none', !hasMore);
    if (hint) hint.textContent = loaded ? '已加载 ' + loaded + ' 条' : '';
}

export async function loadMoreOnlineSearch() {
    if (!onlineSearchHasMore || !onlineSearchKw) return;
    const btn = document.getElementById('onlineSearchMoreBtn');
    if (btn) { btn.disabled = true; btn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span> 加载中...'; }
    const nextOffset = onlineSearchOffset + ONLINE_SEARCH_PAGE;
    const sources = onlineSearchSourceValue === 'all' ? ['kuwo', 'netease'] : [onlineSearchSourceValue];
    onlineSearchHasMore = false;
    let appended = false;
    try {
        for (const src of sources) {
            const r = await api(
                '/api/search/online?keyword=' + encodeURIComponent(onlineSearchKw) +
                '&search_type=' + onlineSearchType + '&source=' + src +
                '&limit=' + ONLINE_SEARCH_PAGE + '&offset=' + nextOffset
            );
            if (r.code === 0 && (r.data || []).length) {
                onlineSearchResults = onlineSearchResults.concat(r.data);
                onlineDownloadResults = onlineSearchResults;
                appended = true;
            }
            if (r.has_more) onlineSearchHasMore = true;
        }
    } finally {
        if (btn) { btn.disabled = false; btn.innerHTML = '<i class="bi bi-arrow-down-circle"></i> 加载更多'; }
    }
    if (appended) {
        onlineSearchOffset = nextOffset;
        if (onlineSearchType === 'song') renderSongResults();
        else if (onlineSearchType === 'artist') renderArtistResults();
        else renderAlbumResults();
    } else if (!onlineSearchHasMore) {
        showToast('没有更多结果了');
    }
    _updateSearchMoreUI(onlineSearchHasMore, onlineSearchResults.length);
}

export let onlineSongGroups = [];

export function _normSongKey(text) {
    return String(text || '').toLowerCase().replace(/[\s\-_·.,，。'’"“”()（）\[\]【】]/g, '');
}

// R4-04: 双源合并 — 标题+歌手+专辑 才视为同一版本；同源多版本折叠
export function _itemQualityScore(item) {
    let best = 0;
    for (const f of (item.formats || [])) {
        const type = String(f.type || '').toLowerCase();
        const score = type === 'flac' ? 10000 : (Number(f.bitrate) || 0);
        if (score > best) best = score;
    }
    return best;
}

export function _sourceLabel(src) {
    // R6-A9: 优先使用能力表里的 label（插件音源不再被截断成 6 个字符）
    const caps = _providerCaps && _providerCaps[src];
    if (caps && caps.label) return caps.label;
    if (src === 'kuwo') return '酷我';
    if (src === 'netease') return '网易云';
    return String(src || '').slice(0, 6);
}

// ===== R5-A2/O13: 音源能力表驱动前端（音质档位/需 Cookie 提示）=====
export let _providerCaps = null;

export function _fmtLabel(type, bitrate) {
    const t = String(type || '').toLowerCase();
    if (t === 'flac') return 'FLAC';
    if (t === 'ape') return 'APE';
    if (t === 'wav') return 'WAV';
    return (bitrate || 0) >= 320 ? '320K' : (bitrate || 0) >= 192 ? '192K' : '128K';
}

export async function loadProviderCaps() {
    const r = await api('/api/search/providers');
    if (r.code !== 0 || !Array.isArray(r.data)) return;  // 接口失败保持硬编码兜底
    _providerCaps = {};
    r.data.forEach(p => { if (p && p.name) _providerCaps[p.name] = p; });
    const sel = document.getElementById('onlineSearchSource');
    if (sel) {
        Array.from(sel.options).forEach(opt => {
            if (opt.value === 'all' || !opt.value) return;
            const caps = _providerCaps[opt.value];
            const base = opt.dataset.baseLabel || opt.textContent.replace(/（.*?）$/, '');
            opt.dataset.baseLabel = base;
            // R6-08(优化): 设置页停用的音源在下拉里标注并禁用，避免选了也搜不到
            const disabled = !!(caps && caps.enabled === false);
            opt.disabled = disabled;
            opt.textContent = base + (disabled ? '（已停用）' : (caps && caps.needs_cookie ? '（需 Cookie）' : ''));
        });
        if (sel.options[sel.selectedIndex] && sel.options[sel.selectedIndex].disabled) {
            sel.value = 'all';
        }
    }
}

export function _formatsForSource(src, fallback) {
    const caps = _providerCaps && _providerCaps[src];
    if (caps && Array.isArray(caps.formats) && caps.formats.length) {
        return caps.formats.map(f => {
            const t = String(f).toLowerCase();
            const br = t === 'flac' ? 2000 : (parseInt(t, 10) || 128);
            return {name: _fmtLabel(t, br), bitrate: br, type: t.startsWith('320') || t.startsWith('192') || t.startsWith('128') ? 'mp3' : t};
        });
    }
    return fallback;
}

export function _sourceBadge(src, active, gi) {
    const caps = _providerCaps && _providerCaps[src];
    // R6-A9: 徽标颜色来自能力表 color（插件音源默认 secondary）
    const color = (caps && caps.color) || (src === 'kuwo' ? 'warning' : (src === 'netease' ? 'danger' : 'secondary'));
    const cls = 'bg-' + color + ((color === 'warning' || color === 'info' || color === 'light') ? ' text-dark' : '');
    const style = 'cursor:pointer;opacity:' + (active ? '1' : '.55') + ';';
    const needCookie = caps && caps.needs_cookie;
    return '<span class="badge ' + cls + ' me-1" style="' + style + '" onclick="MN.selectSongSource(' + gi + ',\'' + escAttr(src) + '\')" title="切换到' + escAttr(_sourceLabel(src)) + (needCookie ? '（需配置 Cookie）' : '') + '">' +
        escHtml(_sourceLabel(src)) + (needCookie ? ' <i class="bi bi-key"></i>' : '') + '</span>';
}

export function buildSongGroups(results) {
    const map = new Map();
    for (const s of results) {
        const key = [
            _normSongKey(s.title), _normSongKey(s.artist), _normSongKey(s.album)
        ].join('|');
        if (!map.has(key)) {
            map.set(key, {
                key, title: s.title, artist: s.artist, album: s.album,
                cover: s.cover, items: [], best: {}
            });
        }
        const g = map.get(key);
        g.items.push(s);
        if (!g.cover && s.cover) g.cover = s.cover;
        if (!g.album && s.album) g.album = s.album;
        const prev = g.best[s.source];
        if (!prev || _itemQualityScore(s) > _itemQualityScore(prev)) g.best[s.source] = s;
    }
    return Array.from(map.values()).map(g => {
        g.sources = Object.keys(g.best);
        g.selected = g.best[g.sources[0]] || g.items[0];
        return g;
    });
}

export function selectSongSource(gi, source) {
    const g = onlineSongGroups[gi];
    if (!g || !g.best[source]) return;
    g.selected = g.best[source];
    renderSongResults();
}

export function selectGroupVersion(gi, itemId) {
    const g = onlineSongGroups[gi];
    if (!g) return;
    const it = g.items.find(x => String(x.id) === String(itemId));
    if (!it) return;
    g.selected = it;
    renderSongResults();
}

export function downloadGroup(gi) {
    const g = onlineSongGroups[gi];
    if (!g || !g.selected) return;
    const idx = g.items.indexOf(g.selected);
    downloadGroupItem(gi, idx >= 0 ? idx : 0);
}

export function renderSongResults() {
    const container = document.getElementById('onlineSearchResults');
    const tb = document.getElementById('onlineSearchTableBody');
    container.classList.remove('d-none');

    onlineSongGroups = buildSongGroups(onlineSearchResults || []);
    const srcCount = new Set((onlineSearchResults || []).map(s => s.source)).size;
    const mergedNote = onlineSongGroups.length < onlineSearchResults.length
        ? `（合并为 ${onlineSongGroups.length} 个版本，${srcCount} 个音源）` : '';
    document.getElementById('onlineResultCount').textContent =
        '共 ' + onlineSearchResults.length + ' 条' + mergedNote;

    if (onlineSearchResults.length === 0) {
        tb.innerHTML = '<tr><td colspan="7" class="text-muted text-center">未找到歌曲</td></tr>';
        return;
    }

    const defaultFormats = [
        {name: 'FLAC', bitrate: 2000, type: 'flac'},
        {name: '320K', bitrate: 320, type: 'mp3'},
        {name: '192K', bitrate: 192, type: 'mp3'},
        {name: '128K', bitrate: 128, type: 'mp3'}
    ];

    tb.innerHTML = onlineSongGroups.map((g, gi) => {
        const coverSrc = escAttr(g.cover || '/static/vinyl.svg');
        const sel = g.selected || g.items[0];
        const selIdx = Math.max(0, g.items.indexOf(sel));
        // R5-A2/O13: 音质档位来自 /api/search/providers 能力表，接口不可用时回退内置 4 档
        const fmtList = (sel.formats && sel.formats.length)
            ? sel.formats : _formatsForSource(sel.source, defaultFormats);
        const fmtOptions = fmtList.map((f, fi) =>
            '<option value="' + f.type + '|' + f.bitrate + '"' + (fi === 0 ? ' selected' : '') + '>' + f.name + '</option>'
        ).join('');
        // R4-04: 每个音源只展示一个最佳版本，其余折叠到"更多版本"
        const sourceBadges = g.sources.map(src => _sourceBadge(src, sel.source === src, gi)).join('');
        const others = g.items.filter(it => it !== sel);
        let moreBtn = '';
        if (others.length > 0) {
            const items = others.map(it =>
                '<li><button class="dropdown-item small" onclick="MN.selectGroupVersion(' + gi + ',\'' + escAttr(it.id) + '\')">' +
                escHtml(it.album || '未知专辑') + ' · ' + escHtml(_sourceLabel(it.source)) +
                '</button></li>'
            ).join('');
            moreBtn = '<div class="dropdown d-inline-block">' +
                '<button class="btn btn-sm btn-outline-secondary dropdown-toggle" data-bs-toggle="dropdown">更多版本(' + others.length + ')</button>' +
                '<ul class="dropdown-menu dropdown-menu-dark">' + items + '</ul></div>';
        }
        const artistItem = g.items.find(it => it.artist_id) || sel;
        const albumItem = g.items.find(it => it.album_id) || sel;
        const artistHtml = artistItem.artist_id
            ? '<small style="color:#5b9aff;cursor:pointer;" data-source="' + escAttr(artistItem.source) + '" data-artist-id="' + escAttr(artistItem.artist_id) + '" onclick="MN.openArtist(this.dataset.source, this.dataset.artistId)">' + escHtml(g.artist || '-') + '</small>'
            : '<small>' + escHtml(g.artist || '-') + '</small>';
        const albumHtml = albumItem.album_id
            ? '<small style="color:#5b9aff;cursor:pointer;" data-source="' + escAttr(albumItem.source) + '" data-album-id="' + escAttr(albumItem.album_id) + '" onclick="MN.openAlbum(this.dataset.source, this.dataset.albumId)">' + escHtml(g.album || '-') + '</small>'
            : '<small>' + escHtml(g.album || '-') + '</small>';

        const inLib = _isInLocalLibrary(g.title, g.artist);
        return '<tr>' +
            '<td style="vertical-align:middle;"><img src="' + coverSrc + '" style="width:40px;height:40px;object-fit:cover;border-radius:4px;" onerror="this.src=\'/static/vinyl.svg\'"></td>' +
            '<td style="vertical-align:middle;max-width:300px;"><div style="font-size:14px;color:#fff;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:300px;">' +
                escHtml(g.title || '') +
                (g.items.length > 1 ? ' <span class="badge bg-secondary" style="font-size:10px;">' + g.items.length + ' 版本</span>' : '') +
                (inLib ? ' <span class="badge bg-success" style="font-size:10px;" title="本地曲库已有；重复下载会校验音质，不达标自动升级">已在库</span>' : '') + '</div></td>' +
            '<td style="vertical-align:middle;">' + artistHtml + '</td>' +
            '<td style="vertical-align:middle;">' + albumHtml + '</td>' +
            '<td style="vertical-align:middle;">' + sourceBadges + '</td>' +
            '<td style="vertical-align:middle;"><select class="form-select form-select-dark form-select-sm mn-fmt-select" id="fmt_g' + gi + '">' + fmtOptions + '</select></td>' +
            '<td style="vertical-align:middle;white-space:nowrap;"><div class="d-flex align-items-center flex-wrap gap-1">' +
                '<button class="btn btn-sm btn-outline-accent" onclick="MN.previewOnlineSong(' + gi + ',' + selIdx + ')" title="浏览器内试听约 30 秒"><i class="bi bi-play-fill"></i> 试听</button>' +
                '<button class="btn btn-sm btn-accent" onclick="MN.downloadGroup(' + gi + ')" title="从' + escAttr(_sourceLabel(sel.source)) + '下载所选版本"><i class="bi bi-download"></i> 下载</button>' +
                moreBtn +
            '</div></td>' +
            '</tr>';
    }).join('');
}

// P1-1: 浏览器内试听（不占用音箱）
export let previewAudio = null;
export let previewStopTimer = null;

export async function previewOnlineSong(gi, ii) {
    const g = onlineSongGroups[gi];
    if (!g || !g.items[ii]) return;
    const item = g.items[ii];
    const musicId = String(item.id || '').replace(item.source + '_', '');

    if (previewAudio && previewAudio.dataset.key === item.id && !previewAudio.paused) {
        previewAudio.pause();
        showToast('已暂停试听');
        return;
    }
    const r = await api('/api/music/preview/resolve?source=' + encodeURIComponent(item.source) + '&music_id=' + encodeURIComponent(musicId) + '&quality=128k');
    if (r.code !== 0 || !r.data || !r.data.url) {
        showToast(r.msg || '试听地址解析失败', 'danger');
        return;
    }
    if (!previewAudio) previewAudio = new Audio();
    // R4-08: 新试听前彻底释放上一次连接，避免后台继续下载
    try { previewAudio.pause(); previewAudio.src = ''; previewAudio.load(); } catch (e) { /* ignore */ }
    previewAudio.dataset.key = item.id;
    previewAudio.src = '/api/music/preview?url=' + encodeURIComponent(r.data.url);
    if (previewStopTimer) clearTimeout(previewStopTimer);
    previewAudio.play()
        .then(() => showToast('试听中：' + (item.title || '') + '（30 秒）'))
        .catch(() => showToast('浏览器无法播放该格式（可下载后收听）', 'danger'));
    previewStopTimer = setTimeout(() => {
        if (previewAudio && previewAudio.dataset.key === item.id) {
            // R4-08: 30 秒到点立即断开代理连接，不再继续消耗流量
            try { previewAudio.pause(); previewAudio.src = ''; previewAudio.load(); } catch (e) { /* ignore */ }
            showToast('试听结束');
        }
    }, 30000);
}

export async function downloadGroupItem(gi, ii) {
    const g = onlineSongGroups[gi];
    if (!g || !g.items[ii]) return;
    const song = g.items[ii];
    // R3-15: 已在库仍允许重新下载，只做提示
    if (_isInLocalLibrary(g.title, g.artist)) {
        showToast('「' + (g.title || '') + '」已在库中，仍会重新下载');
    }
    const fmtSel = document.getElementById('fmt_g' + gi);
    let fmt = 'flac';
    if (fmtSel) fmt = fmtSel.value.split('|')[0];
    const r = await api('/api/download/song', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
            source: song.source,
            music_id: String(song.id || '').replace(song.source + '_', ''),
            title: song.title,
            artist: song.artist,
            album: song.album,
            cover_url: song.cover || '',
            format_type: fmt
        })
    });
    if (r.code === 0) {
        showToast('已加入下载队列 (位置: ' + r.data.position_in_queue + ')');
    } else {
        showToast('添加失败: ' + (r.msg || '未知错误'), 'danger');
    }
}

export function renderArtistResults() {
    const container = document.getElementById('onlineSearchResults');
    const tb = document.getElementById('onlineSearchTableBody');
    container.classList.remove('d-none');
    document.getElementById('onlineResultCount').textContent = '共 ' + onlineSearchResults.length + ' 个';

    if (onlineSearchResults.length === 0) {
        tb.innerHTML = '<tr><td colspan="7" class="text-muted text-center">未找到歌手</td></tr>';
        return;
    }

    tb.innerHTML = onlineSearchResults.map(s => {
        const coverSrc = escAttr(s.cover || '/static/vinyl.svg');
        // 使用 artist_id 字段（后端已返回纯数字 ID，无需剥离前缀）
        const artistId = s.artist_id || s.id.replace(/^(kuwo_artist_|kuwo_album_|kuwo_|netease_)/, '');
        return '<tr style="cursor:pointer;" data-source="' + escAttr(s.source) + '" data-artist-id="' + escAttr(artistId) + '" onclick="MN.openArtist(this.dataset.source, this.dataset.artistId)">' +
            '<td style="vertical-align:middle;"><img src="' + coverSrc + '" style="width:40px;height:40px;border-radius:50%;object-fit:cover;" onerror="this.src=\'/static/vinyl.svg\'"></td>' +
            '<td colspan="3" style="vertical-align:middle;"><div style="font-size:14px;color:#fff;">' + escHtml(s.title) + '</div></td>' +
            '<td style="vertical-align:middle;"><span class="badge bg-' + (s.source === 'kuwo' ? 'warning text-dark' : 'danger') + '">' + (s.source === 'kuwo' ? '酷我' : '网易云') + '</span></td>' +
            '<td colspan="2" style="vertical-align:middle;"><small class="text-info"><i class="bi bi-box-arrow-up-right"></i> 查看详情</small></td>' +
            '</tr>';
    }).join('');
}

export function renderAlbumResults() {
    const container = document.getElementById('onlineSearchResults');
    const tb = document.getElementById('onlineSearchTableBody');
    container.classList.remove('d-none');
    document.getElementById('onlineResultCount').textContent = '共 ' + onlineSearchResults.length + ' 张';

    if (onlineSearchResults.length === 0) {
        tb.innerHTML = '<tr><td colspan="7" class="text-muted text-center">未找到专辑</td></tr>';
        return;
    }

    tb.innerHTML = onlineSearchResults.map(s => {
        const coverSrc = escAttr(s.cover || '/static/vinyl.svg');
        // 使用 album_id 字段（后端已返回纯数字 ID，无需剥离前缀）
        const albumId = s.album_id || s.id.replace(/^(kuwo_artist_|kuwo_album_|kuwo_|netease_)/, '');
        return '<tr style="cursor:pointer;" data-source="' + escAttr(s.source) + '" data-album-id="' + escAttr(albumId) + '" onclick="MN.openAlbum(this.dataset.source, this.dataset.albumId)">' +
            '<td style="vertical-align:middle;"><img src="' + coverSrc + '" style="width:40px;height:40px;border-radius:4px;object-fit:cover;" onerror="this.src=\'/static/vinyl.svg\'"></td>' +
            '<td colspan="3" style="vertical-align:middle;"><div style="font-size:14px;color:#fff;">' + escHtml(s.title) + '</div><small style="color:#aaa;">' + escHtml(s.artist || '-') + '</small></td>' +
            '<td style="vertical-align:middle;"><span class="badge bg-' + (s.source === 'kuwo' ? 'warning text-dark' : 'danger') + '">' + (s.source === 'kuwo' ? '酷我' : '网易云') + '</span></td>' +
            '<td colspan="2" style="vertical-align:middle;"><small class="text-info"><i class="bi bi-box-arrow-up-right"></i> 查看详情</small></td>' +
            '</tr>';
    }).join('');
}

export async function openArtist(source, artistId) {
    // 隐藏搜索结果，显示歌手详情
    document.getElementById('onlineSearchResults').classList.add('d-none');
    document.getElementById('onlineAlbumDetail').classList.add('d-none');
    document.getElementById('onlineBackBtn').classList.remove('d-none');

    const detail = document.getElementById('onlineArtistDetail');
    detail.classList.remove('d-none');

    // 设置歌手信息
    document.getElementById('artistImage').src = '';
    document.getElementById('artistName').textContent = '加载中...';
    document.getElementById('artistTopSongs').innerHTML = '<p class="text-muted">加载中...</p>';
    document.getElementById('artistAlbums').innerHTML = '<p class="text-muted">加载中...</p>';

    try {
        const r = await api('/api/artist/' + source + '/' + encodeURIComponent(artistId));
        const data = (r.data || r) || {};

        // 歌手信息
        document.getElementById('artistImage').src = data.image || '';
        document.getElementById('artistName').textContent = data.name || artistId;

        // 热门歌曲
        const songs = data.top_songs || [];
        if (songs.length > 0) {
            let songHtml = '<table class="table table-dark table-sm mb-0" style="table-layout:fixed;"><tbody>';
            songs.forEach((s, i) => {
                const fmtOptions = (s.formats || []).map((f, fi) =>
                    '<option value="' + f.type + '|' + f.bitrate + '"' + (fi === 0 ? ' selected' : '') + '>' + f.name + '</option>'
                ).join('');
                const songCover = escAttr(s.cover || '/static/vinyl.svg');
                songHtml += '<tr>' +
                    '<td style="width:30px;vertical-align:middle;color:var(--text-primary);">' + (i + 1) + '</td>' +
                    '<td style="vertical-align:middle;"><div class="d-flex align-items-center gap-2">' +
                    '<img src="' + songCover + '" style="width:28px;height:28px;object-fit:cover;border-radius:4px;flex-shrink:0;" onerror="this.style.display=\'none\'" loading="lazy">' +
                    '<span style="font-size:14px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">' + escHtml(s.title || s.name || '') + '</span></div></td>' +
                    '<td style="width:90px;vertical-align:middle;"><select class="form-select form-select-dark form-select-sm mn-fmt-select" id="asfmt_' + i + '">' + fmtOptions + '</select></td>' +
                    '<td style="width:60px;vertical-align:middle;"><button class="btn btn-sm btn-accent" onclick="MN.downloadArtistSong(' + i + ')"><i class="bi bi-download"></i></button></td>' +
                    '</tr>';
            });
            songHtml += '</tbody></table>';
            songHtml += '<div class="p-2"><button class="btn btn-outline-accent btn-sm" onclick="MN.downloadAllArtistSongs()"><i class="bi bi-download"></i> 下载全部热门歌曲</button></div>';
            document.getElementById('artistTopSongs').innerHTML = songHtml;
            window._artistTopSongs = songs;
        } else {
            document.getElementById('artistTopSongs').innerHTML = '<p class="text-muted">暂无热门歌曲</p>';
            window._artistTopSongs = [];
        }

        // 专辑
        const albums = data.albums || [];
        if (albums.length > 0) {
            let albumHtml = '';
            albums.forEach(a => {
                const cover = escAttr(a.cover || '/static/vinyl.svg');
                albumHtml += '<div class="col-6 col-md-3 mb-2">' +
                    '<div class="card-dark" style="cursor:pointer;" data-source="' + escAttr(source) + '" data-album-id="' + escAttr(a.id || '') + '" onclick="MN.openAlbum(this.dataset.source, this.dataset.albumId)">' +
                    '<img src="' + cover + '" style="width:100%;height:120px;object-fit:cover;border-radius:4px 4px 0 0;" onerror="this.style.display=\'none\'">' +
                    '<div class="p-2"><small style="color:#fff;">' + escHtml(a.name || a.title || '未知专辑') + '</small></div>' +
                    '</div></div>';
            });
            document.getElementById('artistAlbums').innerHTML = albumHtml;
        } else {
            document.getElementById('artistAlbums').innerHTML = '<p class="text-muted">暂无专辑</p>';
        }
    } catch (e) {
        document.getElementById('artistTopSongs').innerHTML = '<p class="text-danger">加载失败: ' + e.message + '</p>';
        document.getElementById('artistAlbums').innerHTML = '';
    }
    window._artistSource = source;
}
export async function downloadArtistSong(idx) {
    const songs = window._artistTopSongs || [];
    const song = songs[idx];
    if (!song) return;
    const fmtSel = document.getElementById('asfmt_' + idx);
    let fmt = 'flac';
    if (fmtSel) {
        fmt = fmtSel.value.split('|')[0];
    }
    const r = await api('/api/download/song', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
            source: song.source,
            music_id: (song.id || '').toString().replace(/^[^_]+_/, ''),
            title: song.title || song.name || '',
            artist: song.artist || '',
            album: song.album || '',
            cover_url: song.cover || song.pic_url || '',
            format_type: fmt
        })
    });
    if (r.code === 0) {
        showToast('已加入下载队列 (位置: ' + r.data.position_in_queue + ')');
    } else {
        showToast('添加失败: ' + (r.msg || '未知错误'), 'danger');
    }
}

export async function openAlbum(source, albumId) {
    // 隐藏搜索结果，显示专辑详情
    document.getElementById('onlineSearchResults').classList.add('d-none');
    document.getElementById('onlineArtistDetail').classList.add('d-none');
    document.getElementById('onlineBackBtn').classList.remove('d-none');

    const detail = document.getElementById('onlineAlbumDetail');
    detail.classList.remove('d-none');

    document.getElementById('albumCover').src = '';
    document.getElementById('albumName').textContent = '加载中...';
    document.getElementById('albumArtist').textContent = '';
    document.getElementById('albumTrackBody').innerHTML = '<tr><td colspan="6" class="text-muted text-center">加载中...</td></tr>';

    try {
        const r = await api('/api/album/' + source + '/' + encodeURIComponent(albumId));
        const data = (r.data || r) || {};

        document.getElementById('albumCover').src = data.cover || '';
        document.getElementById('albumName').textContent = data.name || albumId;
        document.getElementById('albumArtist').textContent = data.artist || '';

        const tracks = data.tracks || [];
        if (tracks.length > 0) {
            let trackHtml = '';
            tracks.forEach((t, i) => {
                const fmtOptions = (t.formats || []).map((f, fi) =>
                    '<option value="' + f.type + '|' + f.bitrate + '"' + (fi === 0 ? ' selected' : '') + '>' + f.name + '</option>'
                ).join('');
                const trackCover = escAttr(t.cover || data.cover || '/static/vinyl.svg');
                trackHtml += '<tr>' +
                    '<td style="width:40px;vertical-align:middle;color:var(--text-primary);">' + (i + 1) + '</td>' +
                    '<td style="vertical-align:middle;"><div class="d-flex align-items-center gap-2">' +
                    '<img src="' + trackCover + '" style="width:28px;height:28px;object-fit:cover;border-radius:4px;flex-shrink:0;" onerror="this.style.display=\'none\'" loading="lazy">' +
                    '<span style="font-size:14px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">' + escHtml(t.title || t.name || '') + '</span></div></td>' +
                    '<td style="width:120px;vertical-align:middle;font-size:14px;">' + escHtml(t.artist || '-') + '</td>' +
                    '<td style="width:60px;vertical-align:middle;"><span class="badge bg-' + (source === 'kuwo' ? 'warning text-dark' : 'danger') + '">' + (source === 'kuwo' ? '酷我' : '网易云') + '</span></td>' +
                    '<td style="width:90px;vertical-align:middle;"><select class="form-select form-select-dark form-select-sm mn-fmt-select" id="atfmt_' + i + '">' + fmtOptions + '</select></td>' +
                    '<td style="width:60px;vertical-align:middle;"><button class="btn btn-sm btn-accent" onclick="MN.downloadAlbumTrack(' + i + ')"><i class="bi bi-download"></i></button></td>' +
                    '</tr>';
            });
            let trackHtmlEnd = '<tr><td colspan="6" class="p-2"><button class="btn btn-outline-accent btn-sm" onclick="MN.downloadAllAlbumTracks()"><i class="bi bi-download"></i> 下载全部</button></td></tr>';
            document.getElementById('albumTrackBody').innerHTML = trackHtml + trackHtmlEnd;
            window._albumTracks = tracks;
            window._albumSource = source;
        } else {
            document.getElementById('albumTrackBody').innerHTML = '<tr><td colspan="6" class="text-muted text-center">暂无歌曲</td></tr>';
            window._albumTracks = [];
        }
    } catch (e) {
        document.getElementById('albumTrackBody').innerHTML = '<tr><td colspan="6" class="text-danger text-center">加载失败: ' + e.message + '</td></tr>';
    }
}

export async function downloadAlbumTrack(idx) {
    const tracks = window._albumTracks || [];
    const source = window._albumSource || 'kuwo';
    const track = tracks[idx];
    if (!track) return;
    const fmtSel = document.getElementById('atfmt_' + idx);
    let fmt = 'flac';
    if (fmtSel) {
        fmt = fmtSel.value.split('|')[0];
    }
    const r = await api('/api/download/song', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
            source: source,
            music_id: (track.id || '').toString().replace(/^[^_]+_/, ''),
            title: track.title || track.name || '',
            artist: track.artist || (track.ar && track.ar[0] && track.ar[0].name) || '',
            album: track.album || '',
            cover_url: track.cover || track.pic_url || '',
            format_type: fmt
        })
    });
    if (r.code === 0) {
        showToast('已加入下载队列 (位置: ' + r.data.position_in_queue + ')');
    } else {
        showToast('添加失败: ' + (r.msg || '未知错误'), 'danger');
    }
}

export function backToSearch() {
    document.getElementById('onlineArtistDetail').classList.add('d-none');
    document.getElementById('onlineAlbumDetail').classList.add('d-none');
    document.getElementById('onlineBackBtn').classList.add('d-none');
    document.getElementById('onlineSearchResults').classList.remove('d-none');
}

export async function downloadAllArtistSongs() {
    const songs = window._artistTopSongs || [];
    const source = window._artistSource || 'kuwo';
    if (songs.length === 0) return;
    let ok = 0, fail = 0;
    showToast('正在加入下载队列...');
    for (let i = 0; i < songs.length; i++) {
        const s = songs[i];
        const fmtSel = document.getElementById('asfmt_' + i);
        let fmt = 'flac';
        if (fmtSel) fmt = fmtSel.value.split('|')[0];
        const r = await api('/api/download/song', {
            method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({
                source: source,
                music_id: (s.id || '').toString().replace(/^[^_]+_/, ''),
                title: s.title || s.name || '', artist: s.artist || '',
                album: s.album || '', cover_url: s.cover || '',
                format_type: fmt
            })
        });
        if (r.code === 0) ok++; else fail++;
    }
    showToast('已加入下载队列: ' + ok + ' 首' + (fail ? ', ' + fail + ' 首失败' : ''));
}

export async function downloadAllAlbumTracks() {
    const tracks = window._albumTracks || [];
    const source = window._albumSource || 'kuwo';
    if (tracks.length === 0) return;
    let ok = 0, fail = 0;
    showToast('正在加入下载队列...');
    for (let i = 0; i < tracks.length; i++) {
        const t = tracks[i];
        const fmtSel = document.getElementById('atfmt_' + i);
        let fmt = 'flac';
        if (fmtSel) fmt = fmtSel.value.split('|')[0];
        const r = await api('/api/download/song', {
            method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({
                source: source,
                music_id: (t.id || '').toString().replace(/^[^_]+_/, ''),
                title: t.title || t.name || '', artist: t.artist || '',
                album: t.album || '', cover_url: t.cover || '',
                format_type: fmt
            })
        });
        if (r.code === 0) ok++; else fail++;
    }
    showToast('已加入下载队列: ' + ok + ' 首' + (fail ? ', ' + fail + ' 首失败' : ''));
}

export async function downloadSingleSong(idx) {
    const song = onlineSearchResults[idx];
    if (!song) return;
    const fmtSel = document.getElementById('fmt_' + idx + '_0');
    let fmt = 'flac';
    if (fmtSel) {
        fmt = fmtSel.value.split('|')[0];
    }
    const r = await api('/api/download/song', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
            source: song.source,
            music_id: (song.id || '').replace(song.source + '_', ''),
            title: song.title,
            artist: song.artist,
            album: song.album,
            cover_url: song.cover || '',
            format_type: fmt
        })
    });
    if (r.code === 0) {
        showToast('已加入下载队列 (位置: ' + r.data.position_in_queue + ')');
    } else {
        showToast('添加失败: ' + (r.msg || '未知错误'), 'danger');
    }
}

export async function downloadSong(idx) {
    const song = onlineDownloadResults[idx];
    if (!song) return;
    const fmtSel = document.getElementById('fmt_' + idx);
    let fmt = 'flac';
    if (fmtSel) {
        const val = fmtSel.value;
        fmt = val.split('|')[0];
    }
    const r = await api('/api/download/song', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
            source: song.source,
            music_id: (song.id || '').replace(song.source + '_', ''),
            title: song.title,
            artist: song.artist,
            album: song.album,
            cover_url: song.cover || '',
            format_type: fmt
        })
    });
    if (r.code === 0) {
        showToast('已加入下载队列 (位置: ' + r.data.position_in_queue + ')');
    } else {
        showToast('添加失败: ' + (r.msg || '未知错误'), 'danger');
    }
}

// ===== 下载管理 =====
export let downloadFilterStatus = '';
export let downloadPollTimer = null;

export function startDownloadPolling() {
    if (downloadPollTimer) return;
    downloadPollTimer = setInterval(refreshDownloadTasks, 3000);
}
export function stopDownloadPolling() {
    if (downloadPollTimer) { clearInterval(downloadPollTimer); downloadPollTimer = null; }
}

// 下载任务状态追踪（用于检测任务完成并弹出提示）
export let _prevDownloadStatus = {}; // task_id -> previous status

export let downloadSourceFilter = '';
export let downloadTitleFilter = '';   // R3-20: 标题搜索

export function setDownloadTitleFilter(v) {
    downloadTitleFilter = (v || '').trim().toLowerCase();
    refreshDownloadTasks();
}

export async function refreshDownloadTasks() {
    const r = await api('/api/download/tasks?status=' + downloadFilterStatus + '&limit=100');
    const data = r.data || {};
    let tasks = data.tasks || [];
    if (downloadSourceFilter) {
        tasks = tasks.filter(t => t.source === downloadSourceFilter);
    }
    if (downloadTitleFilter) {
        // R3-20: 标题搜索
        tasks = tasks.filter(t => (t.title || '').toLowerCase().includes(downloadTitleFilter));
    }
    const stats = data.stats || {};
    // R3-20: 试听按钮需要按 task_id 找回任务信息
    window._downloadTaskMap = {};
    tasks.forEach(t => { window._downloadTaskMap[t.task_id] = t; });

    // 检测刚完成的任务（loading → success/skipped/upgraded）并弹出提示
    for (const t of tasks) {
        const prev = _prevDownloadStatus[t.task_id];
        if (prev === 'loading' && t.status === 'success') {
            showToast(`下载完成: ${t.title}`);
        } else if (prev === 'loading' && t.status === 'upgraded') {
            showToast(`已升级音质: ${t.title}`);
        } else if (prev === 'loading' && t.status === 'skipped') {
            showToast(`已存在且音质达标，已跳过: ${t.title}`);
        } else if (prev === 'loading' && t.status === 'error') {
            showToast(`下载失败: ${t.title}`);
        }
        _prevDownloadStatus[t.task_id] = t.status;
    }

    // 清理已不存在的 task 的状态，避免 _prevDownloadStatus 永不清理
    const _currentTaskIds = new Set(tasks.map(t => t.task_id));
    for (const _id of Object.keys(_prevDownloadStatus)) {
        if (!_currentTaskIds.has(_id)) {
            delete _prevDownloadStatus[_id];
        }
    }

    document.getElementById('statDownloadWaiting').textContent = stats.waiting || 0;
    document.getElementById('statDownloadLoading').textContent = stats.loading || 0;
    document.getElementById('statDownloadSuccess').textContent = stats.success || 0;
    document.getElementById('statDownloadError').textContent = stats.error || 0;
    // O9: 终态补全卡片（老版本 HTML 没有这些节点时静默跳过）
    const setStat = (id, v) => {
        const el = document.getElementById(id);
        if (el) el.textContent = v || 0;
    };
    setStat('statDownloadUpgraded', stats.upgraded);
    setStat('statDownloadSkipped', stats.skipped);
    setStat('statDownloadCanceled', stats.canceled);

    const tb = document.getElementById('downloadTaskTableBody');
    if (tasks.length === 0) {
        // R4-14: 空态给出明确下一步（仅在无筛选时显示"去在线下载"）
        const filtered = downloadFilterStatus || downloadSourceFilter || downloadTitleFilter;
        tb.innerHTML = '<tr><td colspan="7" class="text-center">' +
            '<div class="mn-empty"><i class="bi bi-inbox"></i>' +
            (filtered ? '当前筛选下没有任务' : '暂无下载任务') +
            (filtered ? '' : '<div class="mn-empty-actions">' +
                '<button class="btn btn-sm btn-accent" onclick="MN.goOnlineDownload()"><i class="bi bi-search"></i> 去在线下载</button>' +
                '</div>') +
            '</div></td></tr>';
        return;
    }
    tb.innerHTML = tasks.map(t => {
        const statusBadge = {
            'waiting': '<span class="badge bg-warning text-dark">等待中</span>',
            'loading': '<span class="badge bg-info">下载中</span>',
            'success': '<span class="badge bg-success">已完成</span>',
            'upgraded': '<span class="badge bg-info">已升级</span>',
            'skipped': '<span class="badge bg-secondary">已存在/跳过</span>',
            'error': '<span class="badge bg-danger">失败</span>',
            'canceled': '<span class="badge bg-secondary">已取消</span>',
        }[t.status] || '<span class="badge bg-secondary">' + t.status + '</span>';

        const ops = [];
        if (t.status === 'error') {
            ops.push('<button class="btn btn-sm btn-outline-warning me-1" data-task-id="' + escAttr(t.task_id) + '" onclick="MN.retryDownload(this.dataset.taskId)">重试</button>');
        }
        if (t.status === 'waiting') {
            ops.push('<button class="btn btn-sm btn-outline-secondary me-1" data-task-id="' + escAttr(t.task_id) + '" onclick="MN.cancelDownloadTask(this.dataset.taskId)" title="取消等待"><i class="bi bi-x-lg"></i></button>');
        }
        if (t.status === 'success') {
            // R3-20: 成功行提供试听（复用已有 preview 逻辑）
            ops.push('<button class="btn btn-sm btn-outline-accent me-1" data-task-id="' + escAttr(t.task_id) + '" onclick="MN.previewDownloadTask(this.dataset.taskId)" title="试听"><i class="bi bi-play-fill"></i></button>');
        }
        ops.push('<button class="btn btn-sm btn-outline-danger" data-task-id="' + escAttr(t.task_id) + '" onclick="MN.deleteDownloadTask(this.dataset.taskId)"><i class="bi bi-trash"></i></button>');

        // P1-6: 下载进度（百分比 + 已下载/总量）
        let progressHtml = '';
        const dl = Number(t.downloaded_bytes || 0);
        const tt = Number(t.total_bytes || 0);
        if (t.status === 'loading' && tt > 0) {
            const pct = Math.min(100, Math.round(dl * 100 / tt));
            progressHtml = '<div class="progress mt-1" style="height:4px;background:#181a1f">' +
                '<div class="progress-bar" style="width:' + pct + '%;background:var(--accent)"></div></div>' +
                '<small style="color:#9ca3b0;">' + pct + '% · ' + (dl / 1048576).toFixed(1) + '/' + (tt / 1048576).toFixed(1) + 'MB</small>';
        }
        let errHtml = '';
        if (t.error_msg) {
            errHtml = '<details class="mt-1"><summary class="text-danger small">失败原因</summary>' +
                '<div class="small text-danger" style="white-space:pre-wrap;word-break:break-all;">' +
                escHtml(String(t.error_msg)) + '</div></details>';
        }
        const statusCell = '<td>' + statusBadge + progressHtml + errHtml + '</td>';

        // R3-20: 创建/完成时间
        const createdText = t.created_at ? _fmtShortTs(t.created_at) : '-';
        const doneText = (t.status === 'success' || t.status === 'canceled') && t.updated_at
            ? _fmtShortTs(t.updated_at) : '';

        return '<tr style="vertical-align:middle;">' +
            '<td class="small"><code>' + (t.task_id || '').substring(0, 12) + '</code>' +
                '<div class="text-muted" style="font-size:10px;">创建 ' + escHtml(createdText) + '</div>' +
                (doneText ? '<div class="text-success" style="font-size:10px;">完成 ' + escHtml(doneText) + '</div>' : '') +
            '</td>' +
            '<td>' + escHtml(t.title) + '</td>' +
            '<td class="small">' + escHtml(t.artist || '-') + '</td>' +
            '<td>' + (t.source === 'kuwo' ? '<span class="badge bg-warning text-dark">酷我</span>' : '<span class="badge bg-danger">网易云</span>') + '</td>' +
            '<td><span class="badge bg-info">' + escHtml((t.format_type || '').toUpperCase()) + '</span></td>' +
            statusCell +
            '<td><div class="d-flex gap-1">' + ops.join(' ') + '</div></td>' +
            '</tr>';
    }).join('');
}

export function _fmtShortTs(ts) {
    const n = Number(ts);
    if (!n) return '-';
    try {
        return new Date(n * 1000).toLocaleString('zh-CN', {
            month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit'
        });
    } catch (e) { return '-'; }
}

// R3-20: 已下载任务试听（复用 preview 播放器）
export async function previewDownloadTask(taskId) {
    const t = (window._downloadTaskMap || {})[taskId];
    if (!t) { showToast('任务信息已失效，请刷新', 'danger'); return; }
    if (!songsCache.length) {
        // 未访问过音乐库时补一次曲库列表，便于按 filepath 找到索引
        const r = await api('/api/music/songs?limit=' + SONG_FETCH_LIMIT);
        setSongsCache((r.data?.songs || []).map((s, i) => ({...s, _idx: i})));
        setLocalSongKeys(null);
    }
    const song = (songsCache || []).find(s => s.filepath === t.file_path);
    if (!song || song._idx === undefined) {
        showToast('曲库中未找到该文件，请先扫描音乐库', 'danger');
        return;
    }
    if (!previewAudio) previewAudio = new Audio();
    previewAudio.dataset.key = 'dl_' + taskId;
    previewAudio.src = '/api/music/play/' + song._idx + '?transcode=1';
    if (previewStopTimer) clearTimeout(previewStopTimer);
    previewAudio.play()
        .then(() => showToast('试听中：' + (t.title || '')))
        .catch(() => showToast('浏览器无法播放该格式（可下载后收听）', 'danger'));
    previewStopTimer = setTimeout(() => {
        if (previewAudio && previewAudio.dataset.key === 'dl_' + taskId && !previewAudio.paused) {
            previewAudio.pause();
            showToast('试听结束');
        }
    }, 30000);
}

// N-16: 显式接收 event，兼容 Firefox（不再依赖全局 event）
export function filterDownloadTasks(status, evt) {
    downloadFilterStatus = status;
    document.querySelectorAll('#page-download-manager [data-dlfilter]').forEach(b => b.classList.remove('active'));
    let target = evt && evt.target ? evt.target : null;
    if (target && target.closest) target = target.closest('[data-dlfilter]');
    if (!target) {
        target = document.querySelector('#page-download-manager [data-dlfilter="' + (status || '') + '"]');
    }
    if (target) target.classList.add('active');
    refreshDownloadTasks();
}

export async function retryDownload(taskId) {
    const r = await api('/api/download/tasks/' + taskId + '/retry', {method: 'POST'});
    if (r.code === 0) {
        showToast('已重新加入队列');
        refreshDownloadTasks();
    } else {
        showToast('重试失败: ' + r.msg, 'danger');
    }
}

export async function deleteDownloadTask(taskId) {
    if (!confirm('确定要删除这个下载任务吗？')) return;
    const r = await api('/api/download/tasks/' + taskId, {method: 'DELETE'});
    if (r.code === 0) {
        refreshDownloadTasks();
    }
}

export async function cancelDownloadTask(taskId) {
    const r = await api('/api/download/tasks/' + encodeURIComponent(taskId) + '/cancel', {method: 'POST'});
    if (r.code === 0) {
        showToast('已取消');
        refreshDownloadTasks();
    } else {
        showToast(r.msg || '取消失败', 'danger');
    }
}

export async function retryAllFailed() {
    if (!confirm('确定要重试所有失败任务吗？')) return;
    const r = await api('/api/download/tasks/retry_failed', {method: 'POST'});
    if (r.code === 0) {
        showToast('已重新入队 ' + (r.data.count || 0) + ' 个任务');
        refreshDownloadTasks();
    } else {
        showToast(r.msg || '操作失败', 'danger');
    }
}

export async function clearDownloadTasks(status) {
    // N-8: canceled / all 也是合法清理范围（后端已支持）
    const labelMap = {
        error: '失败', canceled: '已取消', all: '全部已完成/失败/已取消', success: '已完成',
    };
    const label = labelMap[status] || '已完成';
    if (!confirm('确定要清空' + label + '的任务吗？')) return;
    const r = await api('/api/download/tasks/clear?status=' + (status || 'success'), {method: 'POST'});
    if (r.code === 0) {
        refreshDownloadTasks();
    } else {
        showToast(r.msg || '清空失败', 'danger');
    }
}

// ===== 歌单监听 =====
export async function refreshPlaylistSync() {
    const r = await api('/api/playlist-sync');
    const playlists = r.data || [];
    const tb = document.getElementById('syncPlaylistTableBody');
    if (playlists.length === 0) {
        tb.innerHTML = '<tr><td colspan="5" class="text-muted text-center">暂无监听歌单</td></tr>';
        return;
    }
    tb.innerHTML = playlists.map((pl, i) => {
        const sourceBadge = pl.source === 'netease' ? '<span class="badge bg-danger">网易云</span>' : '<span class="badge bg-secondary">' + escHtml(pl.source) + '</span>';
        // P2-7: 最近同步时间线
        let lastSync = '<span class="text-muted small">从未同步</span>';
        if (pl.last_sync_at) {
            lastSync = '<span class="small" style="color:#c8ccd4;">' +
                new Date(pl.last_sync_at * 1000).toLocaleString('zh-CN') +
                (pl.last_sync_new !== undefined ? '（新增 ' + pl.last_sync_new + '）' : '') + '</span>';
        }
        return '<tr>' +
            '<td style="vertical-align:middle;">' + sourceBadge + '</td>' +
            '<td style="vertical-align:middle;"><strong>' + escHtml(pl.name) + '</strong></td>' +
            '<td style="vertical-align:middle;">' + (pl.track_count || '?') + '</td>' +
            '<td style="vertical-align:middle;">' + (pl.synced_count || 0) + '</td>' +
            '<td style="vertical-align:middle;">' + lastSync + '</td>' +
            '<td style="vertical-align:middle;">' +
                '<button class="btn btn-sm btn-accent me-1" data-source="' + escAttr(pl.source) + '" data-id="' + escAttr(pl.id) + '" onclick="MN.syncPlaylistNow(this.dataset.source, this.dataset.id)"><i class="bi bi-arrow-repeat"></i> 同步</button>' +
                '<button class="btn btn-sm btn-outline-danger" data-source="' + escAttr(pl.source) + '" data-id="' + escAttr(pl.id) + '" onclick="MN.removePlaylistSync(this.dataset.source, this.dataset.id)"><i class="bi bi-trash"></i></button>' +
            '</td>' +
            '</tr>';
    }).join('');
}

export async function addPlaylistSync() {
    const url = document.getElementById('syncPlaylistUrl').value.trim();
    if (!url) { showToast('请输入歌单链接或ID', 'danger'); return; }
    const source = document.getElementById('syncSourceSelect').value;
    const btn = document.getElementById('btnAddPlaylistSync');
    btn.disabled = true;
    btn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span> 验证中...';
    const r = await api('/api/playlist-sync', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({source: source, url: url})
    });
    btn.disabled = false;
    btn.innerHTML = '<i class="bi bi-plus-lg"></i> 添加';
    if (r.code === 0) {
        document.getElementById('syncPlaylistUrl').value = '';
        showToast('已添加歌单: ' + r.data.name);
        refreshPlaylistSync();
    } else {
        showToast('添加失败: ' + (r.msg || '未知错误'), 'danger');
    }
}

export async function syncPlaylistNow(source, id) {
    const r = await api('/api/playlist-sync/' + encodeURIComponent(source) + '/' + encodeURIComponent(id) + '/refresh', {method: 'POST'});
    if (r.code === 0) {
        showToast('同步完成: 新增 ' + r.data.new_tracks + ' 首待下载');
        refreshPlaylistSync();
    } else {
        showToast('同步失败: ' + (r.msg || '未知错误'), 'danger');
    }
}

export async function removePlaylistSync(source, id) {
    if (!confirm('确定要移除这个歌单监听吗？')) return;
    const r = await api('/api/playlist-sync/' + encodeURIComponent(source) + '/' + encodeURIComponent(id), {method: 'DELETE'});
    if (r.code === 0) {
        refreshPlaylistSync();
    } else {
        showToast(r.msg || '移除失败', 'danger');
    }
}

// ===== Cookie 验证 =====
export function toggleCookieHelp() {
    const el = document.getElementById('cookieHelpText');
    el.classList.toggle('d-none');
}

export async function verifyNeteaseCookie() {
    const cookie = document.getElementById('cfgNeteaseCookie').value.trim();
    // S-2: 输入框为空但已配置 Cookie 时，直接验证服务端已保存的 Cookie
    if (!cookie && !neteaseCookieConfigured) { showToast('请输入 Cookie', 'danger'); return; }
    const btn = document.getElementById('btnVerifyCookie');
    btn.disabled = true;
    btn.textContent = '验证中...';
    const r = await api('/api/netease/verify-cookie', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({cookie: cookie})
    });
    btn.disabled = false;
    btn.textContent = '验证';
    const status = document.getElementById('cookieStatusText');
    if (r.code === 0) {
        status.textContent = '✓ Cookie 有效';
        status.className = 'text-success small';
    } else {
        status.textContent = '✗ ' + (r.msg || 'Cookie 无效');
        status.className = 'text-danger small';
    }
}

export function setDownloadSourceFilter(v) { downloadSourceFilter = v; }
