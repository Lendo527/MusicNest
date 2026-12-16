/* MusicNest 前端模块（R6-A11 拆分，行为不变） */
import { api } from '../core/api.js';
import { escHtml, showToast } from '../core/ui.js';
import { SONG_FETCH_LIMIT, escAttr } from './music.js';
import { playSongByList } from './player.js';

// ===== 歌单管理 =====

// B4: 导入 M3U（读取文本后交给后端解析，路径校验在后端完成）
export async function importM3U(input) {
    const file = input && input.files && input.files[0];
    if (!file) return;
    if (file.size > 2 * 1024 * 1024) {
        showToast('M3U 文件过大（上限 2MB）', 'danger');
        input.value = '';
        return;
    }
    const text = await file.text();
    const name = file.name.replace(/\.m3u8?$/i, '');
    const r = await api('/api/playlist/import', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({name: name, m3u: text})
    });
    input.value = '';
    if (r.code === 0) {
        const d = r.data || {};
        showToast(`导入完成：新增 ${d.added || 0} 首，跳过 ${d.skipped || 0} 首`);
        await loadPlaylists();
    } else {
        showToast('导入失败: ' + (r.msg || '未知错误'), 'danger');
    }
}

export async function loadPlaylists() {
    const r = await api('/api/playlist');
    const container = document.getElementById('playlistCards');
    const playlists = r.data || [];
    if (playlists.length === 0) {
        container.innerHTML = '<div class="card-dark"><div class="card-body text-muted text-center">暂无歌单，请在上方创建</div></div>';
        return;
    }
    // 获取所有歌曲用于显示歌单中的歌曲信息
    let allSongs = [];
    try {
        const songsR = await api('/api/music/songs?limit=' + SONG_FETCH_LIMIT);
        allSongs = songsR.data?.songs || [];
    } catch (e) {}

    container.innerHTML = playlists.map(pl => {
        const songPaths = pl.songs || [];
        const songItems = songPaths.map((fp, si) => {
            const s = allSongs.find(x => x.filepath === fp);
            if (!s) return `<li class="list-group-item text-muted small" style="background:var(--bg-tertiary);border-color:var(--border-color);color:var(--text-primary);">${escHtml(fp.split('/').pop() || fp.slice(-30))} - 文件已移除</li>`;
            return `<li class="list-group-item d-flex justify-content-between align-items-center" style="background:var(--bg-tertiary);border-color:var(--border-color);color:var(--text-primary);">
                <span><i class="bi bi-file-earmark-music me-2 text-accent"></i>${escHtml(s.title)} <small class="text-muted">- ${escHtml(s.artist || '-')}</small></span>
                <button class="btn btn-sm btn-outline-danger" data-playlist-id="${escAttr(pl.id)}" data-filepath="${escAttr(fp)}" onclick="MN.removeSongFromPlaylist(this.dataset.playlistId, this.dataset.filepath)" title="移除">
                    <i class="bi bi-x-lg"></i>
                </button>
            </li>`;
        }).join('');

        return `
        <div class="card-dark mb-3">
            <div class="card-header d-flex justify-content-between align-items-center" style="cursor:pointer" data-playlist-id="${escAttr(pl.id)}" onclick="MN.togglePlaylistBody(this.dataset.playlistId)">
                <span>
                    <i class="bi bi-chevron-right me-1" id="plIcon_${pl.id}"></i>
                    <i class="bi bi-collection-play me-2"></i>
                    <strong>${escHtml(pl.name)}</strong>
                    <span class="badge bg-secondary ms-2">${songPaths.length} 首</span>
                </span>
                <div onclick="event.stopPropagation()">
                    <button class="btn btn-sm btn-accent me-1" data-id="${escAttr(pl.id)}" onclick="MN.playPlaylistSongs(this.dataset.id)" title="播放全部">
                        <i class="bi bi-play-fill"></i> 播放全部
                    </button>
                    <button class="btn btn-sm btn-outline-accent" data-id="${escAttr(pl.id)}" data-name="${escAttr(pl.name)}" onclick="MN.renamePlaylist(this.dataset.id, this.dataset.name)" title="重命名">
                        <i class="bi bi-pencil"></i>
                    </button>
                    <!-- B4: 导出 M3U（浏览器直接下载，兼容 VLC/foobar2000） -->
                    <a class="btn btn-sm btn-outline-secondary" href="/api/playlist/${escAttr(pl.id)}/export.m3u" title="导出 M3U">
                        <i class="bi bi-download"></i>
                    </a>
                    <button class="btn btn-sm btn-outline-danger" data-id="${escAttr(pl.id)}" onclick="MN.deletePlaylist(this.dataset.id)" title="删除">
                        <i class="bi bi-trash"></i>
                    </button>
                </div>
            </div>
            <div class="card-body p-0 d-none" id="plBody_${pl.id}">
                ${songPaths.length > 0
                    ? `<ul class="list-group list-group-flush">${songItems}</ul>`
                    : '<div class="p-3 text-muted text-center">歌单为空，请从音乐库添加歌曲</div>'}
            </div>
        </div>`;
    }).join('');
}

// ===== R6-B5: 智能歌单 =====
export let smartPlaylistsCache = [];

export function _rulesSummary(rules) {
    rules = rules || {};
    const bits = [];
    if ((rules.artists || []).length) bits.push('歌手: ' + rules.artists.join('/'));
    if ((rules.albums || []).length) bits.push('专辑: ' + rules.albums.join('/'));
    if ((rules.formats || []).length) bits.push('格式: ' + rules.formats.join('/'));
    if (rules.favorite_only) bits.push('仅收藏歌曲');
    if (rules.favorite_albums) bits.push('仅收藏专辑');
    if (rules.favorite_artists) bits.push('仅收藏歌手');
    if (rules.min_duration) bits.push('时长≥' + rules.min_duration + 's');
    if (rules.max_duration) bits.push('时长≤' + rules.max_duration + 's');
    if (rules.added_within_days) bits.push('近' + rules.added_within_days + '天入库');
    if (rules.played_within_days) bits.push('近' + rules.played_within_days + '天听过');
    bits.push('最多' + (rules.limit || 100) + '首');
    return bits.join(' · ');
}

export async function loadSmartPlaylists() {
    const box = document.getElementById('smartPlaylistList');
    if (!box) return;
    const r = await api('/api/smart-playlists');
    smartPlaylistsCache = r.data || [];
    if (!smartPlaylistsCache.length) {
        box.innerHTML = '<div class="text-muted">还没有智能歌单，点右上角「新建规则」</div>';
        return;
    }
    box.innerHTML = smartPlaylistsCache.map(pl => `
        <div class="d-flex align-items-center gap-2 py-1 flex-wrap" style="border-bottom:1px dashed var(--border-color);">
            <strong style="font-size:13px;">${escHtml(pl.name)}</strong>
            <span class="text-muted small">${escHtml(_rulesSummary(pl.rules))}</span>
            <span class="ms-auto d-flex gap-1">
                <button class="btn btn-sm btn-accent" data-id="${escAttr(pl.id)}" onclick="MN.playSmartPlaylist(this.dataset.id)" title="播放"><i class="bi bi-play-fill"></i></button>
                <button class="btn btn-sm btn-outline-accent" data-id="${escAttr(pl.id)}" onclick="MN.editSmartPlaylist(this.dataset.id)" title="编辑"><i class="bi bi-pencil"></i></button>
                <button class="btn btn-sm btn-outline-danger" data-id="${escAttr(pl.id)}" onclick="MN.deleteSmartPlaylist(this.dataset.id)" title="删除"><i class="bi bi-trash"></i></button>
            </span>
        </div>`).join('');
}

export function showSmartPlaylistEditor(pl) {
    const editor = document.getElementById('smartPlaylistEditor');
    if (!editor) return;
    editor.classList.remove('d-none');
    const r = (pl && pl.rules) || {};
    document.getElementById('smartPlaylistId').value = pl ? pl.id : '';
    document.getElementById('smartPlaylistName').value = pl ? pl.name : '';
    document.getElementById('smartPlaylistOrder').value = r.order || 'added_desc';
    document.getElementById('smartPlaylistLimit').value = r.limit || 100;
    document.getElementById('smartPlaylistArtists').value = (r.artists || []).join(', ');
    document.getElementById('smartPlaylistAlbums').value = (r.albums || []).join(', ');
    document.getElementById('smartPlaylistFormats').value = (r.formats || []).join(',');
    document.getElementById('smartPlaylistMinDur').value = r.min_duration || 0;
    document.getElementById('smartPlaylistAddedDays').value = r.added_within_days || 0;
    document.getElementById('smartPlaylistPlayedDays').value = r.played_within_days || 0;
    document.getElementById('smartPlaylistFavoriteOnly').checked = !!r.favorite_only;
    document.getElementById('smartPlaylistFavAlbums').checked = !!r.favorite_albums;
    document.getElementById('smartPlaylistFavArtists').checked = !!r.favorite_artists;
}

export function hideSmartPlaylistEditor() {
    const editor = document.getElementById('smartPlaylistEditor');
    if (editor) editor.classList.add('d-none');
}

export function editSmartPlaylist(plId) {
    const pl = smartPlaylistsCache.find(p => p.id === plId);
    if (pl) showSmartPlaylistEditor(pl);
}

export function _splitCsv(value) {
    return String(value || '').split(',').map(x => x.trim()).filter(Boolean);
}

export async function saveSmartPlaylist() {
    const body = {
        id: document.getElementById('smartPlaylistId').value || undefined,
        name: document.getElementById('smartPlaylistName').value.trim(),
        rules: {
            artists: _splitCsv(document.getElementById('smartPlaylistArtists').value),
            albums: _splitCsv(document.getElementById('smartPlaylistAlbums').value),
            formats: _splitCsv(document.getElementById('smartPlaylistFormats').value),
            favorite_only: document.getElementById('smartPlaylistFavoriteOnly').checked,
            favorite_albums: document.getElementById('smartPlaylistFavAlbums').checked,
            favorite_artists: document.getElementById('smartPlaylistFavArtists').checked,
            min_duration: parseInt(document.getElementById('smartPlaylistMinDur').value) || 0,
            added_within_days: parseInt(document.getElementById('smartPlaylistAddedDays').value) || 0,
            played_within_days: parseInt(document.getElementById('smartPlaylistPlayedDays').value) || 0,
            order: document.getElementById('smartPlaylistOrder').value,
            limit: parseInt(document.getElementById('smartPlaylistLimit').value) || 100,
        }
    };
    const r = await api('/api/smart-playlists', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(body)
    });
    if (r.code !== 0) { showToast('保存失败: ' + (r.msg || '未知错误'), 'danger'); return; }
    hideSmartPlaylistEditor();
    showToast('智能歌单已保存');
    loadSmartPlaylists();
}

export async function playSmartPlaylist(plId) {
    const r = await api('/api/smart-playlists/' + encodeURIComponent(plId) + '/songs');
    if (r.code !== 0) { showToast(r.msg || '加载失败', 'danger'); return; }
    const songs = (r.data && r.data.songs) || [];
    if (!songs.length) { showToast('规则没有命中任何歌曲', 'danger'); return; }
    const list = songs.map((s, i) => ({...s, _idx: (typeof s._idx === 'number' ? s._idx : i)}));
    await playSongByList(list, 0);
}

export async function deleteSmartPlaylist(plId) {
    if (!confirm('删除这个智能歌单规则？（不会删除歌曲文件）')) return;
    const r = await api('/api/smart-playlists/' + encodeURIComponent(plId) + '/delete', {method: 'POST'});
    if (r.code !== 0) { showToast(r.msg || '删除失败', 'danger'); return; }
    showToast('已删除');
    loadSmartPlaylists();
}

export async function createPlaylist() {
    const nameInput = document.getElementById('playlistNameInput');
    const name = nameInput.value.trim();
    if (!name) {
        showToast('请输入歌单名称', 'danger');
        return;
    }
    const r = await api('/api/playlist', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({name})
    });
    if (r.code === 0) {
        nameInput.value = '';
        await loadPlaylists();
    } else {
        showToast('创建失败: ' + (r.msg || '未知错误'), 'danger');
    }
}

export async function deletePlaylist(id) {
    if (!confirm('确定要删除这个歌单吗？')) return;
    const r = await api('/api/playlist/' + id + '/delete', { method: 'POST' });
    if (r.code === 0) {
        await loadPlaylists();
    } else {
        showToast('删除失败: ' + (r.msg || '未知错误'), 'danger');
    }
}

export async function renamePlaylist(id, oldName) {
    const newName = prompt('请输入新名称:', oldName);
    if (!newName || newName.trim() === '') return;
    const r = await api('/api/playlist/' + id, {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({name: newName.trim()})
    });
    if (r.code === 0) {
        await loadPlaylists();
    } else {
        showToast('重命名失败: ' + (r.msg || '未知错误'), 'danger');
    }
}

export function togglePlaylistBody(id) {
    const body = document.getElementById('plBody_' + id);
    const icon = document.getElementById('plIcon_' + id);
    if (!body) return;
    body.classList.toggle('d-none');
    if (icon) {
        icon.className = body.classList.contains('d-none')
            ? 'bi bi-chevron-right me-1'
            : 'bi bi-chevron-down me-1';
    }
}

export async function showAddToPlaylist(filepath, event) {
    event.stopPropagation();
    const r = await api('/api/playlist');
    const playlists = r.data || [];
    if (playlists.length === 0) {
        showToast('暂无歌单，请先在歌单管理页创建歌单', 'danger');
        return;
    }
    // 创建下拉菜单
    let menu = document.getElementById('addToPlaylistMenu');
    if (!menu) {
        menu = document.createElement('div');
        menu.id = 'addToPlaylistMenu';
        menu.style.cssText = 'position:fixed;z-index:9999;background:var(--bg-secondary);border:1px solid var(--border-color);border-radius:8px;box-shadow:0 4px 16px rgba(0,0,0,0.5);min-width:200px;max-height:300px;overflow-y:auto;';
        document.body.appendChild(menu);
    }
    menu.innerHTML = `
        <div class="p-2 border-bottom" style="border-color:var(--border-color)!important;font-weight:600;font-size:13px;color:#fff;">
            <i class="bi bi-plus-circle me-1"></i> 加入歌单
        </div>
        ${playlists.map(pl => `
            <div class="p-2 px-3" style="cursor:pointer;font-size:13px;color:var(--text-primary);"
                 onmouseover="this.style.background='var(--bg-tertiary)'"
                 onmouseout="this.style.background=''"
                 data-playlist-id="${escAttr(pl.id)}" data-filepath="${escAttr(filepath)}"
                 onclick="MN.addToPlaylist(this.dataset.playlistId, this.dataset.filepath)">
                <i class="bi bi-collection-play me-2 text-accent"></i>${escHtml(pl.name)}
                <span class="text-muted small ms-1">共 ${(pl.songs||[]).length} 首</span>
            </div>
        `).join('')}
    `;
    // 定位在按钮旁边
    const rect = event.target.closest('button').getBoundingClientRect();
    menu.style.left = rect.left + 'px';
    menu.style.top = (rect.bottom + 4) + 'px';
    menu.style.display = '';

    // 点击空白关闭（重开前先移除旧监听器，避免快速重开时累积）
    if (window._addToPlaylistCloseMenu) {
        document.removeEventListener('click', window._addToPlaylistCloseMenu);
        window._addToPlaylistCloseMenu = null;
    }
    const closeMenu = (e) => {
        if (!menu.contains(e.target)) {
            menu.style.display = 'none';
            document.removeEventListener('click', closeMenu);
            window._addToPlaylistCloseMenu = null;
        }
    };
    window._addToPlaylistCloseMenu = closeMenu;
    setTimeout(() => document.addEventListener('click', closeMenu), 50);
}

export async function addToPlaylist(playlistId, filepath) {
    const r = await api('/api/playlist/' + playlistId + '/add', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({filepath: filepath})
    });
    const menu = document.getElementById('addToPlaylistMenu');
    if (menu) menu.style.display = 'none';
    if (r.code === 0) {
        const msg = r.msg === '歌曲已在歌单中' ? '该歌曲已在歌单中' : '已添加到歌单';
        showToast(msg);
    } else {
        showToast('添加失败: ' + (r.msg || '未知错误'), 'danger');
    }
}

export async function removeSongFromPlaylist(playlistId, filepath) {
    if (!confirm('确定要从歌单中移除这首歌曲吗？')) return;
    const r = await api('/api/playlist/' + playlistId + '/remove', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({filepath: filepath})
    });
    if (r.code === 0) {
        await loadPlaylists();
        showToast('已从歌单移除');
    } else {
        showToast('移除失败: ' + (r.msg || '未知错误'), 'danger');
    }
}
