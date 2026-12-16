/* MusicNest 前端模块（R6-A11 拆分，行为不变） */
import { api } from '../core/api.js';
import { closeMobilePlayerMore, escHtml, showToast } from '../core/ui.js';
import { songsCache } from './music.js';
import { currentSongObj, localPosition } from './player.js';

// ===== P0-2: 歌词面板 =====
export let lyricsLines = [];
export let lyricsSongPath = '';
export let lyricsSongSize = 0;
export let lyricsOffset = 0;
export let lyricsActiveIdx = -1;

// B4a: 歌词偏移按歌曲持久化（localStorage），切歌/刷新后不用重新手动校准
// R6-14: 键改为「相对音乐库路径|文件大小」，并做真正的 LRU（先删后写），改名/换挂载点仍可命中
export const LYRICS_OFFSET_KEY = 'musicnest_lyricsOffsetMap';
export let _musicRootCache = '';

export function _musicRootPath() {
    if (_musicRootCache) return _musicRootCache;
    const sample = (songsCache || []).find(s => s && s.filepath) || currentSongObj;
    const p = (sample && sample.filepath) || '';
    const m = p.match(/^(.*\/music)(\/|$)/i);
    return m ? m[1] : '';
}

export function _lyricsOffsetKey(path, size) {
    if (!path) return '';
    const root = _musicRootPath();
    let rel = path;
    if (root && path.indexOf(root + '/') === 0) rel = path.slice(root.length + 1);
    else rel = path.split('/').filter(Boolean).slice(-2).join('/');
    return rel + '|' + (size || 0);
}

export function _offsetEntryValue(entry) {
    if (entry && typeof entry === 'object') {
        const v = Number(entry.v || 0);
        return isFinite(v) ? v : 0;
    }
    const v = Number(entry || 0);
    return isFinite(v) ? v : 0;
}

export function _offsetEntryTime(entry) {
    if (entry && typeof entry === 'object') {
        const t = Number(entry.t || 0);
        return isFinite(t) ? t : 0;
    }
    return 0;
}

export function _loadLyricsOffset(path, size) {
    try {
        const all = JSON.parse(localStorage.getItem(LYRICS_OFFSET_KEY) || '{}') || {};
        const key = _lyricsOffsetKey(path, size);
        if (key && all[key] !== undefined) return _offsetEntryValue(all[key]);
        // 兼容旧版：绝对路径键 / 纯数字值
        if (all[path] !== undefined) return _offsetEntryValue(all[path]);
        // 改名兜底：同文件大小且唯一命中时沿用（避免换名后偏移丢失）
        if (size) {
            const matches = Object.keys(all).filter(k => k.endsWith('|' + size));
            if (matches.length === 1) return _offsetEntryValue(all[matches[0]]);
        }
        return 0;
    } catch (e) { return 0; }
}

export function _saveLyricsOffset(path, value, size) {
    if (!path) return;
    try {
        const all = JSON.parse(localStorage.getItem(LYRICS_OFFSET_KEY) || '{}') || {};
        const key = _lyricsOffsetKey(path, size);
        delete all[path];  // 迁移旧绝对路径键，避免两套键并存
        delete all[key];   // 先删后写 = 真正的"最近使用"顺序
        if (Math.abs(value) >= 0.05) {
            all[key] = {v: Math.round(value * 10) / 10, t: Date.now()};
        }
        // 只保留最近 300 首（按写入时间淘汰），避免 localStorage 无限增长
        const keys = Object.keys(all);
        if (keys.length > 300) {
            keys.sort((a, b) => _offsetEntryTime(all[a]) - _offsetEntryTime(all[b]));
            keys.slice(0, keys.length - 300).forEach(k => delete all[k]);
        }
        localStorage.setItem(LYRICS_OFFSET_KEY, JSON.stringify(all));
    } catch (e) { /* 忽略 */ }
}

export function _updateLyricsOffsetText() {
    const el = document.getElementById('lyricsOffsetText');
    if (el) el.textContent = (lyricsOffset > 0 ? '+' : '') + lyricsOffset + 's';
}

export function toggleLyrics() {
    const panel = document.getElementById('lyricsPanel');
    const show = panel.classList.contains('d-none');
    panel.classList.toggle('d-none', !show);
    closeMobilePlayerMore();
    if (show) {
        renderLyrics();
        syncLyrics(localPosition || 0);
    }
}

export function nudgeLyricsOffset(delta) {
    lyricsOffset = Math.round((lyricsOffset + delta) * 10) / 10;
    _updateLyricsOffsetText();
    _saveLyricsOffset(lyricsSongPath, lyricsOffset, lyricsSongSize);
    renderLyrics();
    syncLyrics(localPosition || 0);
}

export async function maybeLoadLyrics(song) {
    const path = song && song.filepath ? song.filepath : '';
    if (!path) {
        if (lyricsSongPath !== '') {
            lyricsSongPath = '';
            lyricsLines = [];
            lyricsActiveIdx = -1;
            renderLyrics();
        }
        return;
    }
    if (path === lyricsSongPath) return;
    lyricsSongPath = path;
    lyricsSongSize = Number((song && song.size) || 0);
    lyricsLines = [];
    lyricsActiveIdx = -1;
    // B4a/R6-14: 恢复该歌曲上次的偏移（相对路径 + 文件大小）
    lyricsOffset = _loadLyricsOffset(path, lyricsSongSize);
    _updateLyricsOffsetText();
    try {
        const r = await api('/api/lyrics/file?filepath=' + encodeURIComponent(path));
        if (lyricsSongPath !== path) return;  // 加载期间已切歌
        lyricsLines = (r.code === 0 && r.data && r.data.lines) ? r.data.lines : [];
    } catch (e) {
        lyricsLines = [];
    }
    renderLyrics();
    syncLyrics(localPosition || 0);
}

export function renderLyrics() {
    const body = document.getElementById('lyricsBody');
    if (!body) return;
    if (!lyricsLines.length) {
        body.innerHTML = '<div class="text-muted small">' +
            (lyricsSongPath ? '暂无歌词（可将同名 .lrc 放到歌曲目录）' : '播放歌曲后自动加载歌词') + '</div>';
        return;
    }
    body.innerHTML = lyricsLines.map((l, i) =>
        '<div class="lyric-line" data-i="' + i + '" style="padding:4px 0;font-size:14px;color:#c8ccd4;line-height:1.5;transition:color .2s;">' +
        (escHtml(l.text) || '&nbsp;') + '</div>'
    ).join('');
}

// R4-15: 曲库行查看歌词（只读弹窗，不影响当前播放）
export async function showSongLyrics(filepath, title, artist) {
    const r = await api('/api/lyrics/file?filepath=' + encodeURIComponent(filepath || '') +
        '&title=' + encodeURIComponent(title || '') +
        '&artist=' + encodeURIComponent(artist || ''));
    if (r.code !== 0) {
        showToast(r.msg || '歌词加载失败', 'danger');
        return;
    }
    const data = r.data || {};
    const lines = data.lines || [];

    let el = document.getElementById('songLyricsModal');
    if (!el) {
        el = document.createElement('div');
        el.id = 'songLyricsModal';
        el.className = 'modal fade';
        el.innerHTML = '<div class="modal-dialog modal-dialog-scrollable modal-lg">' +
            '<div class="modal-content" style="background:var(--bg-secondary);color:var(--text-primary);">' +
            '<div class="modal-header"><h6 class="modal-title"></h6>' +
            '<button type="button" class="btn-close btn-close-white" data-bs-dismiss="modal"></button></div>' +
            '<div class="modal-body" id="songLyricsModalBody" style="line-height:1.9;font-size:14px;"></div>' +
            '</div></div>';
        document.body.appendChild(el);
    }
    el.querySelector('.modal-title').textContent = (title || '歌词') + (artist ? ' - ' + artist : '');
    const body = el.querySelector('#songLyricsModalBody');
    if (!lines.length) {
        body.innerHTML = '<div class="text-muted">暂无歌词。可在设置中开启「无 .lrc 时在线获取歌词」，或把同名 .lrc 放到歌曲目录。</div>';
    } else {
        body.innerHTML = lines.map(l =>
            '<div style="color:#c8ccd4;">' + (escHtml(l.text) || '&nbsp;') + '</div>'
        ).join('') + (data.source === 'online' ? '<div class="small text-muted mt-2">来源：网易云（已缓存）</div>' : '');
    }
    if (window.bootstrap && bootstrap.Modal) {
        bootstrap.Modal.getOrCreateInstance(el).show();
    } else {
        el.classList.add('show');
        el.style.display = 'block';
    }
}

export function syncLyrics(position) {    const panel = document.getElementById('lyricsPanel');
    if (!panel || panel.classList.contains('d-none') || !lyricsLines.length) return;
    const pos = (position || 0) + lyricsOffset;
    let idx = -1;
    for (let i = 0; i < lyricsLines.length; i++) {
        if ((lyricsLines[i].time || 0) <= pos) idx = i;
        else break;
    }
    if (idx === lyricsActiveIdx) return;
    lyricsActiveIdx = idx;
    const body = document.getElementById('lyricsBody');
    body.querySelectorAll('.lyric-line').forEach(el => {
        const i = parseInt(el.dataset.i);
        const active = i === idx;
        el.style.color = active ? 'var(--accent)' : '#c8ccd4';
        el.style.fontWeight = active ? '600' : '400';
        el.style.fontSize = active ? '15px' : '14px';
        if (active) {
            const top = el.offsetTop - body.clientHeight / 2 + el.clientHeight / 2;
            body.scrollTo({ top: Math.max(0, top), behavior: 'smooth' });
        }
    });
}

export function setMusicRootCache(v) { _musicRootCache = v; }
