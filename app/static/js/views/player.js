/* MusicNest 前端模块（R6-A11 拆分，行为不变） */
import { SONG_FETCH_LIMIT, _noDeviceToast, _updateMusicCounts, currentMusicView, currentPage, filteredCache, formatDuration, renderSongs, resolvePlayDevice, setFilteredCache, setSongsCache, songPageSize, songsCache } from './music.js';
import { api } from '../core/api.js';
import { closeMobilePlayerMore, escHtml, showToast } from '../core/ui.js';
import { maybeLoadLyrics, syncLyrics } from './lyrics.js';

// ===== 播放 =====
export async function playSong(index) {
    const btn = document.querySelector(`.play-btn[onclick="MN.playSong(${index})"]`);
    if (btn) {
        btn.disabled = true;
        btn.innerHTML = '<i class="bi bi-hourglass-split"></i>';
    }

    try {
        // 使用当前显示的歌曲列表（filteredCache），而非全库
        const songs = filteredCache || [];
        if (songs.length === 0) {
            showToast('没有可播放的歌曲', 'danger');
            return;
        }
        // index 是库索引（_idx），需转换为在 filteredCache 中的位置
        const playIndex = songs.findIndex(s => s._idx === index);
        if (playIndex === -1) {
            showToast('歌曲不在当前列表中', 'danger');
            return;
        }

        // O4/R5-11(优化): 已开启本机播放时不再依赖音箱/设备选择——浏览器直接出声，
        // 同时把队列同步给后端（失败不影响本机播放），语音/状态页仍可看到当前队列。
        if (localPlaybackEnabled) {
            const song = songs[playIndex];
            window._currentPlaylist = songs;
            window._currentPlaylistOffset = 0;
            currentPlaylistIndex = playIndex;
            currentLibraryIdx = song._idx;
            currentSongObj = song;
            highlightCurrentSong();
            document.getElementById('bottomPlayer').classList.remove('d-none');
            updatePlayerUI({
                song: song,
                current_index: song._idx,
                playlist_length: songs.length,
                is_playing: true,
                duration: song.duration || 0,
                stale: false,
            });
            _playLocalIndex(song._idx, 0);
            api('/api/player/playlist', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({action: 'set', songs: songs}),
            }).then(() => _reportLocalState({is_playing: true}));
            return;
        }

        // R3-16: 统一走 resolvePlayDevice
        const {device: targetDevice, devices} = await resolvePlayDevice();
        if (!targetDevice) {
            _noDeviceToast(devices);
            return;
        }

        // 调用播放器 API（songs 非空时整体替换播放列表）
        const r = await api('/api/player/play', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({
                song_index: playIndex,
                songs: songs,
                device_id: targetDevice.deviceID
            })
        });

        if (r.code === 0) {
            // 显示底部播放器
            updatePlayerUI(r.data);
            document.getElementById('bottomPlayer').classList.remove('d-none');
            // 转码进度展示
            if (r.data.needs_transcode && r.data.transcode_real_index !== undefined) {
                startTranscodePolling(r.data.transcode_real_index);
            } else {
                stopTranscodePolling();
            }
        } else {
            showToast('播放失败: ' + (r.msg || '未知错误'), 'danger');
        }
    } catch (e) {
        showToast('播放出错: ' + e.message, 'danger');
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.innerHTML = '<i class="bi bi-play-fill"></i>';
        }
    }
}

// ===== 播放器控制 =====

// 播放模式图标映射
export const PLAY_MODE_ICONS = {
    'single': 'bi-music-note',
    'single_loop': 'bi-arrow-repeat',
    'list': 'bi-list',
    'list_loop': 'bi-arrow-repeat',
    'shuffle': 'bi-shuffle',
    'random': 'bi-shuffle',
};

// 播放模式标题映射
export const PLAY_MODE_TITLES = {
    'single': '单曲播放',
    'single_loop': '单曲循环',
    'list': '列表播放',
    'list_loop': '列表循环',
    'shuffle': '随机播放',
    'random': '随机播放',
};

export let progressTimer = null;
export let progressPollDelay = 500;  // R5-16: 进度轮询当前间隔（stale 降频/本地模式 8s）
export let isDragging = false;
export let currentDuration = 0;
export let localPosition = 0;
export let localTimer = null;
export let apiStarted = false;  // API position 是否开始走了
export let currentPlaylistIndex = null;  // 追踪当前播放歌曲在播放列表中的索引（用于检测歌曲切换）
export let currentLibraryIdx = null;    // 追踪当前播放歌曲在音乐库中的 _idx（用于高亮行匹配）
export let _lastPlaylistSignature = '';  // 追踪播放列表变化（长度+当前索引），用于自动刷新面板

// 始终更新播放模式图标（即使没有歌曲在播）
export function updateModeIcon(state) {
    if (!state || !state.mode) return;
    // 后端可能返回 random，归一化为 shuffle 显示
    const mode = state.mode === 'random' ? 'shuffle' : state.mode;
    window._playerMode = mode;  // O4: 本机播放切歌时复用当前模式
    const modeIcon = document.getElementById('playerModeIcon');
    if (modeIcon) {
        modeIcon.className = 'bi ' + (PLAY_MODE_ICONS[mode] || 'bi-music-note');
    }
    const modeBtn = document.getElementById('playerModeBtn');
    if (modeBtn) {
        modeBtn.title = '播放模式: ' + (PLAY_MODE_TITLES[mode] || mode);
    }
}

// 从已获取的 state 渲染播放列表面板（避免重复请求 /api/player/state）
// P1-4: 播放列表编辑（插入下一首 / 移除 / 清空）
export async function _playlistOp(action, payload) {
    const r = await api('/api/player/playlist', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(Object.assign({action: action}, payload || {}))
    });
    if (r.code !== 0) {
        showToast(r.msg || '操作失败', 'danger');
        return r;
    }
    if (r.data) {
        updatePlayerUI(r.data);
        // R5-10: 接口返回的是 60 首窗口，面板展开时重新拉完整队列，避免被窗口数据截断
        const panel = document.getElementById('playlistPanel');
        if (panel && !panel.classList.contains('d-none')) {
            await refreshPlaylistPanel();
        } else {
            renderPlaylistPanelFromState(r.data);
        }
    }
    return r;
}

export async function playlistInsertNext(index) {
    const list = window._currentPlaylist || [];
    // Q-5: 面板可能是窗口化数据，index 是全局序号，需要减去窗口偏移
    const localIdx = parseInt(index) - (window._currentPlaylistOffset || 0);
    const item = list[localIdx];
    if (!item) return;
    // R4-07: "下一首播放"改为去重移动——队列已有该曲时先从原位置移除，
    // 再插到当前曲之后，避免同一首歌出现两份。
    const r = await _playlistOp('move_next', {songs: [item], mode: 'move'});
    if (r && r.code === 0) {
        // R6-07: "当前播放曲"后端返回 moved=false/removed=0，优先用后端文案，避免误导
        if (r.msg) showToast(r.msg);
        else showToast((r.data && r.data.moved) ? '已移动到下一首（队列已去重）' : '已加入下一首');
    }
}

export async function playlistRemoveAt(index) {
    await _playlistOp('remove', {index: parseInt(index)});
}

export async function playlistClear() {
    if (!confirm('确定清空播放列表吗？')) return;
    await _playlistOp('clear');
}

export function renderPlaylistPanelFromState(state) {
    if (!state) return;
    const songs = state.playlist || [];
    // Q-5: 轮询返回的是 current_index 附近的窗口，需带上偏移量显示全局序号
    const offset = state.playlist_offset || 0;
    window._currentPlaylist = songs;
    window._currentPlaylistOffset = offset;
    const currentIdx = state.current_index;

    document.getElementById('playlistCount').textContent =
        state.playlist_length ? `共 ${state.playlist_length} 首` : '';

    if (songs.length === 0) {
        document.getElementById('playlistItems').innerHTML =
            '<li class="text-muted px-3 py-2">暂无歌曲</li>';
        return;
    }

    document.getElementById('playlistItems').innerHTML = songs.map((s, i) => {
        const gi = i + offset;
        return `
        <li class="${gi === currentIdx ? 'current' : ''}" data-index="${gi}" onclick="MN.playlistPlaySong(this.dataset.index)">
            <span class="pl-index">${gi + 1}</span>
            <span class="pl-title">${escHtml(s.title)}</span>
            <span class="pl-artist">${escHtml(s.artist || '-')}</span>
            <span class="pl-ops d-flex gap-1 ms-2">
                <button class="btn btn-sm btn-link p-0" data-index="${gi}" onclick="event.stopPropagation();MN.playlistInsertNext(this.dataset.index)" title="${gi === currentIdx ? '当前播放曲无需移动' : '下一首播放'}" style="color:#9ca3b0;" ${gi === currentIdx ? 'disabled' : ''}>
                    <i class="bi bi-arrow-up-circle"></i>
                </button>
                <button class="btn btn-sm btn-link p-0" data-index="${gi}" onclick="event.stopPropagation();MN.playlistRemoveAt(this.dataset.index)" title="从列表移除" style="color:#9ca3b0;">
                    <i class="bi bi-x-circle"></i>
                </button>
            </span>
        </li>
    `;
    }).join('');

    // 仅在当前歌曲索引变化时滚动到当前播放歌曲（避免每次刷新都触发滚动）
    const currentEl = document.querySelector('#playlistItems li.current');
    if (currentEl && currentIdx !== window._lastScrolledIdx) {
        currentEl.scrollIntoView({behavior: 'smooth', block: 'center'});
        window._lastScrolledIdx = currentIdx;
    }
}

export function updatePlayerUI(state) {
    if (!state) return;

    const hasSong = state.current_index !== null && state.current_index !== undefined && state.song;

    // If speaker is playing independently (no MusicNest playlist), still show player
    if (!hasSong && !state.is_playing) {
        return;
    }

    // 检测歌曲切换：仅在歌曲变化时重启进度轮询，避免每 5 秒重复重启
    const song = state.song;
    const songChanged = hasSong && state.current_index !== currentPlaylistIndex;
    if (hasSong) {
        currentPlaylistIndex = state.current_index;
        // 更新高亮用的 _idx：优先用 song._idx，否则用 filepath 匹配
        if (song && song._idx !== undefined && song._idx !== null) {
            currentLibraryIdx = song._idx;
        } else if (song && song.filepath && songsCache.length > 0) {
            const matched = songsCache.find(s => s.filepath === song.filepath);
            if (matched) currentLibraryIdx = matched._idx;
        }
    }

    const songTitle = hasSong ? (song ? (song.display_title || song.title || '未知歌曲') : '未知歌曲') : '音箱正在播放';
    document.getElementById('playerSongName').textContent = songTitle;
    document.getElementById('playerSongArtist').textContent = hasSong ? (song ? (song.display_artist || song.artist || '-') : '-') : '（非 MusicNest 发起的播放）';
    currentSongObj = hasSong ? song : null;
    maybeLoadLyrics(currentSongObj);
    updatePlayerFavorite(currentSongObj);

    // Update mobile now-playing indicator
    const mobileEl = document.getElementById('mobileNowPlaying');
    if (mobileEl) {
        mobileEl.textContent = hasSong ? ((song.artist ? song.artist + ' - ' : '') + (song ? song.title : '')) : '音箱正在播放';
    }

    // 播放/暂停图标
    // R4-06: 本机播放时以浏览器音频的 paused 为准，服务端状态只同步歌名/封面/时长，
    // 不能再用服务端 is_playing（本机播放时音箱是暂停态）把图标改回"播放"并停掉进度轮询
    const icon = document.getElementById('playerPlayIcon');
    if (localPlaybackEnabled && localAudio) {
        icon.className = localAudio.paused ? 'bi bi-play-fill' : 'bi bi-pause-fill';
        if (!localAudio.paused && !progressTimer) startProgressPoll();
    } else if (state.is_playing) {
        icon.className = 'bi bi-pause-fill';
        if (state.source === 'local') {
            // R6-05: 其它标签页看到"本机正在播放"，但没有本地 audio，别用设备进度覆盖
            stopProgressPoll();
        } else if (songChanged || !progressTimer) {
            startProgressPoll();
        }
    } else {
        icon.className = 'bi bi-play-fill';
        stopProgressPoll();
    }
    
    // 封面
    const coverEl = document.getElementById('playerCover');
    if (hasSong && song && song.cover_url) {
        coverEl.src = song.cover_url;
        coverEl.style.display = 'block';
    } else if (hasSong) {
        coverEl.src = `/api/music/cover/${state.current_index}`;
        coverEl.style.display = 'block';
    } else {
        coverEl.src = '/static/vinyl.svg';
        coverEl.style.display = 'block';
    }
    
    // 进度条初始显示（来自 state.duration）
    if (state.duration > 0) {
        document.getElementById('playerTotalTime').textContent = formatDuration(state.duration);
    }

    // 播放模式图标由 updateModeIcon 在 fetchPlayerState 中无条件调用，此处不再重复设置

    // 音量
    // R6-07(优化): 本机播放时音量条的真相源是 audio.volume（后端只做回写）
    let shownVolume = state.volume;
    if (localPlaybackEnabled && localAudio) shownVolume = Math.round(localAudio.volume * 100);
    if (shownVolume !== undefined) {
        document.getElementById('playerVolume').value = shownVolume;
    }
    // 高亮当前播放歌曲
    highlightCurrentSong();
}

export function highlightCurrentSong() {
    document.querySelectorAll('#songTableBody tr').forEach(tr => {
        tr.classList.remove('table-active');
    });
    if (currentLibraryIdx !== null && currentLibraryIdx !== undefined) {
        const row = document.getElementById('songRow_' + currentLibraryIdx);
        if (row) row.classList.add('table-active');
    }
}

export async function fetchPlayerState() {
    const r = await api('/api/player/state');
    if (r.code === 0 && r.data) {
        const data = r.data;

        // 始终更新播放模式图标（语音指令切换模式后，即使没有歌曲在播也要同步图标）
        updateModeIcon(data);

        // R6-05: 本机播放中，设备/旧歌单状态（source!=local）不能覆盖本机歌名/封面/高亮
        if (localPlaybackEnabled && localAudio && !localAudio.paused && data.source !== 'local') {
            return data;
        }

        if (data.current_index !== null && data.current_index !== undefined) {
            updatePlayerUI(data);
            document.getElementById('bottomPlayer').classList.remove('d-none');
        } else if (data.is_playing) {
            // 音箱独立播放（非 MusicNest 发起），但仍在播放
            updatePlayerUI(data);
            document.getElementById('bottomPlayer').classList.remove('d-none');
        } else if (localPlaybackEnabled && localAudio && !localAudio.paused) {
            // R6-06: 本机播放中，后端状态可能还没回写完成，不要清封面/高亮
            const song = currentSongObj || null;
            updatePlayerUI({
                song: song,
                current_index: song ? song._idx : currentLibraryIdx,
                playlist_length: (window._currentPlaylist || []).length,
                is_playing: true,
                duration: song ? (song.duration || 0) : currentDuration,
                volume: Math.round(localAudio.volume * 100),
                stale: false,
            });
            document.getElementById('bottomPlayer').classList.remove('d-none');
        } else {
            // 没有正在播放的歌曲
            stopProgressPoll();
            stopTranscodePolling();
            updateProgress(0, 0);
            document.getElementById('playerCover').style.display = 'none';
            // 重置高亮状态，避免残留高亮行
            currentLibraryIdx = null;
            currentPlaylistIndex = null;
            highlightCurrentSong();
        }

        // 检测播放列表变化：当 playlist 长度或 current_index 变化时，
        // 若播放列表面板已展开则自动刷新（语音指令改了播放列表/模式后自动同步）
        const sig = (data.playlist || []).map(s => s.filepath || s.title).join(',') + ':' + (data.current_index ?? '') + ':' + (data.mode || '');
        if (sig !== _lastPlaylistSignature) {
            _lastPlaylistSignature = sig;
            const panel = document.getElementById('playlistPanel');
            if (panel && !panel.classList.contains('d-none')) {
                // R5-10/R5-09(优化): state 只带 60 首窗口。若面板已经展示完整队列且
                // 队列长度没变，只更新当前行高亮，不用 60 首窗口覆盖完整 200 首。
                const fullLen = window._playlistPanelFullLength;
                if (fullLen !== undefined && fullLen === (data.playlist_length ?? 0)) {
                    _highlightPlaylistPanelRow(data.current_index);
                } else {
                    window._playlistPanelFullLength = undefined;
                    renderPlaylistPanelFromState(data);
                }
            }
        }

        return data;
    }
    return null;
}

// ===== 进度轮询 =====

export function startProgressPoll() {
    stopProgressPoll();
    apiStarted = false;
    progressPollDelay = 500;
    pollProgressApi();  // 立即拉一次 API 获取当前状态
    // 先高频轮询 API，等音箱真正开始播（R5-16: 改为可调度延时，stale 时降频）
    _scheduleProgressPoll(500);
}

export function _scheduleProgressPoll(ms) {
    if (progressTimer) { clearTimeout(progressTimer); progressTimer = null; }
    progressPollDelay = ms;
    progressTimer = setTimeout(async () => {
        progressTimer = null;
        await pollProgressApi();
        _scheduleProgressPoll(progressPollDelay);
    }, ms);
}

export function stopProgressPoll() {
    if (progressTimer) {
        clearTimeout(progressTimer);
        progressTimer = null;
    }
    if (localTimer) {
        clearInterval(localTimer);
        localTimer = null;
    }
    // 暂停时不重置 localPosition/apiStarted，保留以便恢复时对比
    // 切歌/停止播放时停止转码轮询
    stopTranscodePolling();
}

export async function pollProgressApi() {
    const r = await api('/api/player/progress');
    if (r.code !== 0 || !r.data) return;
    currentDuration = r.data.duration;
    const apiPos = r.data.position;
    // R5-16: 设备状态 stale（设备离线/长时间无变化）时把轮询降到 2.5s，别每 0.5s 打后端
    progressPollDelay = r.data.stale ? 2500 : (apiStarted ? 8000 : 500);

    if (!apiStarted) {
        // 等 API position 开始走，音箱确认开始播了
        if (apiPos > 0) {
            apiStarted = true;
            localPosition = apiPos;
            updateProgress(Math.floor(localPosition), currentDuration);
            // 切本地平滑计时（只清本地计时器，不重置 apiStarted/localPosition）
            progressPollDelay = 8000;  // 降频到 8s 纠偏
            if (localTimer) { clearInterval(localTimer); localTimer = null; }
            localTimer = setInterval(() => {
                if (isDragging) return;
                if (currentDuration > 0) {
                    localPosition += 0.2;
                    if (localPosition > currentDuration) {
                        localPosition = currentDuration;
                        // 到达末尾时立即拉一次 API，快速检测单曲循环（position 回到 0）
                        pollProgressApi();
                        return;
                    }
                    updateProgress(Math.floor(localPosition), currentDuration);
                }
                // duration=0时不累加localPosition，只显示--:--
            }, 200);
        }
        return;
    }

    // 已进入本地模式：检测循环/切歌（apiPos 明显回退 → 重置到 apiPos）
    if (apiPos < localPosition - 3) {
        // 单曲循环、上一首、手动切歌等情况：设备 position 回到小值，本地需同步回退
        localPosition = apiPos;
        apiStarted = true;
    } else if (apiPos > localPosition + 2) {
        // 正向纠偏（设备比本地快，如拖动后恢复）
        localPosition = apiPos;
    }
    // 更新 duration
    updateProgress(Math.floor(localPosition), currentDuration);
}

// ===== P1-7: 收藏 =====
export let favoritePaths = new Set();
export let currentSongObj = null;

export async function refreshFavoritePaths() {
    try {
        const r = await api('/api/music/favorites');
        const songs = (r.data && r.data.songs) || [];
        favoritePaths = new Set(songs.map(s => s.filepath));
        updatePlayerFavorite(currentSongObj);
    } catch (e) { /* 静默 */ }
}

export function updatePlayerFavorite(song) {
    const btn = document.getElementById('playerFavBtn');
    const icon = document.getElementById('playerFavIcon');
    if (!btn || !icon) return;
    const hasPath = song && song.filepath;
    btn.classList.toggle('d-none', !hasPath);
    if (!hasPath) return;
    // R3-08: 优先用歌曲自带的 favorite（后端统一返回），本地集合兜底
    const fav = (typeof song.favorite === 'boolean') ? song.favorite : favoritePaths.has(song.filepath);
    icon.className = fav ? 'bi bi-heart-fill' : 'bi bi-heart';
    btn.style.color = fav ? '#ef4444' : '#9ca3b0';
}

// R3-08: 收藏切换后同步所有在展示的列表与计数
export function _syncFavoriteFlag(filepath, fav) {
    songsCache.forEach(s => { if (s.filepath === filepath) s.favorite = fav; });
    filteredCache.forEach(s => { if (s.filepath === filepath) s.favorite = fav; });
    if (window._currentPlaylist) {
        window._currentPlaylist.forEach(s => { if (s.filepath === filepath) s.favorite = fav; });
    }
    if (currentSongObj && currentSongObj.filepath === filepath) {
        currentSongObj.favorite = fav;
        updatePlayerFavorite(currentSongObj);
    }
    document.querySelectorAll('.fav-btn').forEach(b => {
        if (b.dataset.filepath !== filepath) return;
        const icon = b.querySelector('i');
        if (!icon) return;
        icon.className = 'bi ' + (fav ? 'bi-heart-fill' : 'bi-heart');
        icon.style.color = fav ? '#ef4444' : '';
    });
}

export async function toggleFavoriteCurrent() {
    if (!currentSongObj || !currentSongObj.filepath) return;
    const r = await api('/api/music/favorite', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({filepath: currentSongObj.filepath})
    });
    if (r.code === 0) {
        const fav = !!(r.data && r.data.favorite);
        if (fav) favoritePaths.add(currentSongObj.filepath);
        else favoritePaths.delete(currentSongObj.filepath);
        _syncFavoriteFlag(currentSongObj.filepath, fav);
        updatePlayerFavorite(currentSongObj);
        showToast(fav ? '已收藏' : '已取消收藏');
        refreshSongTableFavorite(currentSongObj.filepath);
    } else {
        showToast(r.msg || '操作失败', 'danger');
    }
}

export async function toggleFavoriteRow(btn) {
    const fp = btn.dataset.filepath;
    if (!fp) return;
    const r = await api('/api/music/favorite', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({filepath: fp})
    });
    if (r.code !== 0) {
        showToast(r.msg || '操作失败', 'danger');
        return;
    }
    const fav = !!(r.data && r.data.favorite);
    if (fav) favoritePaths.add(fp); else favoritePaths.delete(fp);
    _syncFavoriteFlag(fp, fav);
    showToast(fav ? '已收藏' : '已取消收藏');
    if (!fav && currentMusicView === 'favorites') refreshSongTableFavorite(fp);
}

export function refreshSongTableFavorite(filepath) {
    // 收藏视图下取消收藏需要把该行移除
    if (currentMusicView !== 'favorites') return;
    setSongsCache(songsCache.filter(s => s.filepath !== filepath));
    setFilteredCache(filteredCache.filter(s => s.filepath !== filepath));
    renderSongs(filteredCache.slice((currentPage - 1) * songPageSize, currentPage * songPageSize));
    _updateMusicCounts();
}

export function updateProgress(position, duration) {
    const posEl = document.getElementById('playerCurrentTime');
    const totalEl = document.getElementById('playerTotalTime');
    const barEl = document.getElementById('playerProgress');

    totalEl.textContent = formatDuration(duration);
    posEl.textContent = formatDuration(position);

    if (duration > 0) {
        const pct = Math.min(100, (position / duration) * 100);
        barEl.style.width = pct + '%';
    } else {
        barEl.style.width = '0%';
    }
    // P0-2: 歌词同步（面板关闭时 syncLyrics 内部直接返回）
    syncLyrics(position);
}

// ===== 进度条拖动/点击跳转 =====
export function _getSeekPosition(event) {
    const bar = document.getElementById('playerProgressBar');
    const rect = bar.getBoundingClientRect();
    const x = event.clientX - rect.left;
    const pct = Math.max(0, Math.min(1, x / rect.width));
    return Math.floor(pct * currentDuration);
}

export function seekProgress(event) {
    const seconds = _getSeekPosition(event);
    seekTo(seconds);
}

export let _seekDebounceTimer = null;
export function seekTo(seconds) {
    // seek 边界 clamp：position 必须落在 [0, duration]，duration 未知(NaN/0/负)按 0 处理，
    // 防止 NaN/负数/超大值下发给后端或播放器
    seconds = Math.max(0, Math.min(Number(seconds) || 0, currentDuration > 0 ? currentDuration : 0));
    // 立即更新本地UI，让用户即时看到进度变化
    localPosition = seconds;
    updateProgress(seconds, currentDuration);
    // P1-8: 本机播放时直接 seek 浏览器音频
    if (localPlaybackEnabled && localAudio) {
        try { localAudio.currentTime = seconds; } catch (e) { /* 忽略 */ }
        return;
    }
    // 去抖300ms请求API，防止拖动/快速点击时疯狂请求
    if (_seekDebounceTimer) clearTimeout(_seekDebounceTimer);
    _seekDebounceTimer = setTimeout(async () => {
        _seekDebounceTimer = null;
        const r = await api('/api/player/seek', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({position: seconds})
        });
        if (r.code === 0) {
            // 立即更新进度显示，重置本地计时
            localPosition = seconds;
            updateProgress(seconds, currentDuration);
        }
    }, 300);
}

export function startSeekDrag(event) {
    event.preventDefault();
    isDragging = true;
    // 立即跳转（更新UI + 去抖请求API）
    seekProgress(event);

    // 安全释放：鼠标移出窗口等情况下 mouseup 可能丢失
    const safetyTimer = setTimeout(() => {
        isDragging = false;
        document.removeEventListener('mousemove', onMove);
        document.removeEventListener('mouseup', onUp);
    }, 5000);

    const onMove = (e) => {
        // 拖动时只更新本地UI，不调用seekTo（避免疯狂请求API）
        const seconds = _getSeekPosition(e);
        localPosition = seconds;
        updateProgress(seconds, currentDuration);
    };
    const onUp = (e) => {
        isDragging = false;
        clearTimeout(safetyTimer);
        document.removeEventListener('mousemove', onMove);
        document.removeEventListener('mouseup', onUp);
        // 释放时才发一次seekTo请求
        seekTo(_getSeekPosition(e));
    };
    document.addEventListener('mousemove', onMove);
    document.addEventListener('mouseup', onUp);
}

// ===== 音量控制 =====
export let _volumeDebounceTimer = null;
export function playerSetVolume(vol) {
    const value = Math.min(Math.max(parseInt(vol) || 0, 0), 100);
    // R6-07(优化): 本机播放时音量直接作用在 audio.volume，并回写状态
    if (localPlaybackEnabled && localAudio) {
        localAudio.volume = value / 100;
        localStorage.setItem('musicnest_localVolume', String(value));
        _reportLocalState({volume: value});
        return;
    }
    if (_volumeDebounceTimer) clearTimeout(_volumeDebounceTimer);
    _volumeDebounceTimer = setTimeout(async () => {
        _volumeDebounceTimer = null;
        await api('/api/player/volume', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({volume: value})
        });
    }, 200);
}

// 播放控制类按钮防抖（500ms内忽略重复点击，避免并发请求）
export let _playerActionLock = false;
export function _lockPlayerAction() {
    if (_playerActionLock) return false;
    _playerActionLock = true;
    setTimeout(() => { _playerActionLock = false; }, 500);
    return true;
}

// ===== P1-8: 本机播放（浏览器出声，不占用音箱）=====
export let localAudio = null;
export let localPlaybackEnabled = localStorage.getItem('musicnest_localPlayback') === '1';

export function _ensureLocalAudio() {
    if (localAudio) return localAudio;
    localAudio = new Audio();
    // R6-07(优化): 本机音量与播放器音量条联动，刷新后保持
    const savedVol = parseInt(localStorage.getItem('musicnest_localVolume') || '100', 10);
    localAudio.volume = Math.min(Math.max(isNaN(savedVol) ? 100 : savedVol, 0), 100) / 100;
    localAudio.addEventListener('timeupdate', () => {
        if (!localPlaybackEnabled) return;
        const dur = isFinite(localAudio.duration) ? localAudio.duration : currentDuration;
        localPosition = localAudio.currentTime;
        currentDuration = dur;
        apiStarted = true;
        // R4-06: 传整秒，避免进度显示小数
        updateProgress(Math.floor(localAudio.currentTime), Math.floor(dur));
    });
    localAudio.addEventListener('ended', () => {
        if (localPlaybackEnabled) playerNext();
    });
    localAudio.addEventListener('error', () => {
        showToast('本机播放失败（该格式浏览器不支持，可尝试下载 MP3）', 'danger');
    });
    return localAudio;
}

// R6-06: 本机播放状态回写后端（current_index/is_playing/volume），
// 让 /api/player/state 轮询不再把封面与高亮清空，语音"什么歌"也能对上。
export function _reportLocalState(extra) {
    if (!localPlaybackEnabled) return;
    const payload = Object.assign({
        is_playing: localAudio ? !localAudio.paused : true,
    }, extra || {});
    if (payload.song_index === undefined && currentLibraryIdx !== null && currentLibraryIdx !== undefined) {
        payload.song_index = currentLibraryIdx;
    }
    if (payload.song_index === undefined && payload.volume === undefined) return;
    api('/api/player/local-state', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(payload),
    }).catch(() => { /* 本机播放不依赖后端，失败忽略 */ });
}

export function updateLocalPlayButton() {
    ['localPlayBtn', 'localPlayBtnM'].forEach(id => {
        const btn = document.getElementById(id);
        if (!btn) return;
        btn.style.color = localPlaybackEnabled ? 'var(--accent)' : '#9ca3b0';
        btn.title = localPlaybackEnabled ? '本机播放中（点击关闭）' : '本机播放（浏览器出声）';
    });
}

// ===== R3-25: Media Session（本机播放时上报元数据与媒体键）=====
export let _mediaSessionBound = false;

export function _bindMediaSessionHandlers() {
    if (!('mediaSession' in navigator) || _mediaSessionBound) return;
    _mediaSessionBound = true;
    const set = (action, fn) => {
        try { navigator.mediaSession.setActionHandler(action, fn); } catch (e) { /* 浏览器不支持该 action */ }
    };
    set('play', () => { if (localAudio) localAudio.play().catch(() => {}); });
    set('pause', () => { if (localAudio) localAudio.pause(); });
    set('previoustrack', () => { playerPrev(); });
    set('nexttrack', () => { playerNext(); });
}

export function _updateMediaSession(idx) {
    if (!('mediaSession' in navigator)) return;
    const song = (songsCache || []).find(s => s._idx === idx) || currentSongObj || null;
    const title = (song && (song.display_title || song.title)) || 'MusicNest';
    const artist = (song && (song.display_artist || song.artist)) || '';
    const artworkSrc = (song && song.cover_url) ? song.cover_url : ('/api/music/cover/' + idx);
    try {
        if (typeof MediaMetadata !== 'undefined') {
            navigator.mediaSession.metadata = new MediaMetadata({
                title: title,
                artist: artist,
                album: (song && song.album) || '',
                artwork: [{src: artworkSrc, sizes: '512x512', type: 'image/png'}]
            });
        }
    } catch (e) { /* 忽略 */ }
    _bindMediaSessionHandlers();
}

export function _playLocalIndex(idx, startAt) {
    if (idx === null || idx === undefined) return;
    const audio = _ensureLocalAudio();
    audio.src = '/api/music/play/' + idx + '?transcode=1';
    audio.currentTime = startAt || 0;
    _updateMediaSession(idx);
    audio.play().then(() => {
        showToast('本机播放中');
        if ('mediaSession' in navigator) navigator.mediaSession.playbackState = 'playing';
    }).catch(() => {
        showToast('本机播放被浏览器拦截，请再点一次', 'danger');
    });
}

export async function toggleLocalPlayback() {
    localPlaybackEnabled = !localPlaybackEnabled;
    localStorage.setItem('musicnest_localPlayback', localPlaybackEnabled ? '1' : '0');
    updateLocalPlayButton();
    if (!localPlaybackEnabled) {
        if (localAudio) localAudio.pause();
        // R6-06/R6-05: 关闭本机播放时同步"暂停"状态并切回设备模式
        api('/api/player/local-state', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({is_playing: false, source: 'device'}),
        }).catch(() => {});
        showToast('已关闭本机播放');
        return;
    }
    // 静音音箱，避免双声道
    try { await api('/api/player/pause', {method: 'POST'}); } catch (e) { /* 忽略 */ }
    if (currentLibraryIdx === null || currentLibraryIdx === undefined) {
        showToast('没有正在播放的歌曲', 'danger');
        return;
    }
    _playLocalIndex(currentLibraryIdx, localPosition || 0);
    _reportLocalState({is_playing: true});
}

export async function _localMoveAfterServer(r, action) {
    if (localPlaybackEnabled) {
        try { await api('/api/player/pause', {method: 'POST'}); } catch (e) { /* 忽略 */ }
        const song = r.data && r.data.song;
        let idx = song && song._idx;
        if ((idx === undefined || idx === null) && song && song.filepath) {
            const m = songsCache.find(x => x.filepath === song.filepath);
            if (m) idx = m._idx;
        }
        _playLocalIndex(idx, 0);
    }
}

// O4: 本机播放的队列切歌（不依赖后端/设备）
export async function _localStep(dir) {
    const list = (window._currentPlaylist || []).length ? window._currentPlaylist : filteredCache;
    if (!list || !list.length) return;
    let i = currentPlaylistIndex;
    if (i === null || i === undefined || i < 0 || i >= list.length) {
        i = list.findIndex(s => s._idx === currentLibraryIdx);
    }
    if (i < 0) i = 0;
    let next = i + dir;
    const mode = window._playerMode || 'list_loop';
    if (mode === 'single_loop' || mode === 'single') next = i;  // 单曲/单曲循环
    else if (next < 0) next = list.length - 1;
    else if (next >= list.length) next = 0;  // list_loop/仅列表播放都按循环处理
    const song = list[next];
    if (!song) return;
    currentPlaylistIndex = next;
    currentLibraryIdx = song._idx;
    currentSongObj = song;
    highlightCurrentSong();
    updatePlayerUI({
        song: song,
        current_index: song._idx,
        playlist_length: list.length,
        is_playing: true,
        duration: song.duration || 0,
        stale: false,
    });
    _playLocalIndex(song._idx, 0);
    _reportLocalState({song_index: song._idx, is_playing: true});
}

export async function playerToggle() {
    if (localPlaybackEnabled && localAudio) {
        if (localAudio.paused) {
            localAudio.play().catch(() => {});
            document.getElementById('playerPlayIcon').className = 'bi bi-pause-fill';
            if ('mediaSession' in navigator) navigator.mediaSession.playbackState = 'playing';
            _reportLocalState({is_playing: true});
        } else {
            localAudio.pause();
            document.getElementById('playerPlayIcon').className = 'bi bi-play-fill';
            if ('mediaSession' in navigator) navigator.mediaSession.playbackState = 'paused';
            _reportLocalState({is_playing: false});
        }
        return;
    }
    if (!_lockPlayerAction()) return;
    const r = await api('/api/player/toggle_play', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({})
    });
    if (r.code === 0 && r.data) {
        updatePlayerUI(r.data);
    } else {
        showToast('操作失败: ' + (r.msg || '未知错误'), 'danger');
    }
}

export async function playerNext() {
    // O4: 本机播放时切歌只走浏览器队列，不要求设备在线
    if (localPlaybackEnabled) return _localStep(1);
    if (!_lockPlayerAction()) return;
    const r = await api('/api/player/next', { method: 'POST' });
    if (r.code === 0 && r.data) {
        updatePlayerUI(r.data);
        await _localMoveAfterServer(r, 'next');
        if (r.msg) {
            console.log(r.msg);
        }
    } else {
        showToast('操作失败: ' + (r.msg || '未知错误'), 'danger');
    }
}

export async function playerPrev() {
    // O4: 本机播放时切歌只走浏览器队列
    if (localPlaybackEnabled) return _localStep(-1);
    if (!_lockPlayerAction()) return;
    const r = await api('/api/player/prev', { method: 'POST' });
    if (r.code === 0 && r.data) {
        updatePlayerUI(r.data);
        await _localMoveAfterServer(r, 'prev');
    } else {
        showToast('操作失败: ' + (r.msg || '未知错误'), 'danger');
    }
}

export async function playerCycleMode() {
    if (!_lockPlayerAction()) return;
    const r = await api('/api/player/mode', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({mode: 'cycle'})
    });
    if (r.code === 0 && r.data) {
        updatePlayerUI(r.data);
    }
}

export function togglePlaylist() {
    const panel = document.getElementById('playlistPanel');
    closeMobilePlayerMore();
    if (panel.classList.contains('d-none')) {
        panel.classList.remove('d-none');
        refreshPlaylistPanel();
    } else {
        panel.classList.add('d-none');
    }
}

export async function refreshPlaylistPanel() {
    const state = await fetchPlayerState();
    // Q-5: 5s 轮询只带 current_index 附近的窗口；面板展开时按需拉一次完整队列并覆盖渲染
    try {
        const plR = await api('/api/player/playlist');
        if (plR.code === 0 && plR.data) {
            renderPlaylistPanelFromState({
                playlist: plR.data.playlist || [],
                playlist_length: plR.data.playlist_length || 0,
                playlist_offset: 0,
                current_index: plR.data.current_index
            });
            // R5-10: 记录"面板已展示完整队列"的长度，后续 state 轮询不再用窗口覆盖
            window._playlistPanelFullLength = plR.data.playlist_length || 0;
            return;
        }
    } catch (e) { /* 拉取失败时回退到轮询窗口 */ }
    if (!state) {
        document.getElementById('playlistItems').innerHTML =
            '<li class="text-muted px-3 py-2">暂无播放列表</li>';
        return;
    }
    window._playlistPanelFullLength = undefined;
    renderPlaylistPanelFromState(state);
}

export function _highlightPlaylistPanelRow(currentIndex) {
    const box = document.getElementById('playlistItems');
    if (!box) return;
    box.querySelectorAll('li[data-index]').forEach(li => {
        li.classList.toggle('current', String(li.dataset.index) === String(currentIndex));
    });
}

export async function playlistPlaySong(index) {
    // 使用缓存的当前播放列表（由 refreshPlaylistPanel 写入），统一走 playSongByList
    const songs = window._currentPlaylist || [];
    const i = parseInt(index);
    if (isNaN(i) || i < 0) return;
    // Q-5: 队列面板点击播放只按全局索引切歌，不能用窗口化数组替换整个队列
    await playSongByList(songs, i, false);
    refreshPlaylistPanel();
}

// ===== 版本号（从后端动态获取）=====
// ===== 批量播放（歌单/专辑/歌手/当前筛选结果）=====
export function playSongs(songs) {
    // songs: 要播放的歌曲对象数组
    playSongByList(songs, 0);
}

// R3-16: 播放当前筛选结果（随机时先洗牌）
export function playAllFiltered() {
    const songs = filteredCache || [];
    if (!songs.length) {
        showToast('当前列表没有可播放的歌曲', 'danger');
        return;
    }
    playSongByList(songs, 0);
}

export function shuffleFiltered() {
    const songs = [...(filteredCache || [])];
    if (!songs.length) {
        showToast('当前列表没有可播放的歌曲', 'danger');
        return;
    }
    for (let i = songs.length - 1; i > 0; i--) {
        const j = Math.floor(Math.random() * (i + 1));
        [songs[i], songs[j]] = [songs[j], songs[i]];
    }
    playSongByList(songs, 0);
}

export async function playSongByList(songs, startIndex, replaceList = true) {
    if (replaceList && (!songs || songs.length === 0)) {
        showToast('没有可播放的歌曲', 'danger');
        return;
    }
    try {
        const {device: targetDevice, devices} = await resolvePlayDevice();
        if (!targetDevice) {
            _noDeviceToast(devices);
            return;
        }
        const payload = {song_index: startIndex, device_id: targetDevice.deviceID};
        // Q-5: replaceList=false 时只切歌，保留服务端完整队列（队列面板窗口化数据不能覆盖队列）
        if (replaceList) payload.songs = songs;
        const r = await api('/api/player/play', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify(payload)
        });
        if (r.code === 0) {
            updatePlayerUI(r.data);
            document.getElementById('bottomPlayer').classList.remove('d-none');
            // 转码进度展示
            if (r.data.needs_transcode && r.data.transcode_real_index !== undefined) {
                startTranscodePolling(r.data.transcode_real_index);
            } else {
                stopTranscodePolling();
            }
        } else {
            showToast('播放失败: ' + (r.msg || '未知错误'), 'danger');
        }
    } catch (e) {
        showToast('播放出错: ' + e.message, 'danger');
    }
}

// ===== 转码进度轮询 =====
export let _transcodePollTimer = null;
export let _transcodePollStart = 0;

export function startTranscodePolling(realIndex) {
    stopTranscodePolling();
    _transcodePollStart = Date.now();
    const el = document.getElementById('playerTranscodeStatus');
    const txt = document.getElementById('playerTranscodeText');
    if (el) el.style.display = '';
    if (txt) txt.textContent = '转码中...';

    const poll = async () => {
        // 最大轮询时长5分钟，超时停止并提示
        if (Date.now() - _transcodePollStart > 300000) {
            if (txt) txt.textContent = '转码超时';
            stopTranscodePolling();
            return;
        }
        try {
            const r = await api(`/api/music/transcode/status/${realIndex}`);
            if (!r || r.code !== 0) return;
            const status = r.data && r.data.status;
            if (status === 'done' || status === 'not_required') {
                stopTranscodePolling();
                return;
            }
            if (status === 'failed') {
                if (txt) txt.textContent = '转码失败';
                stopTranscodePolling();
                return;
            }
            // transcoding / not_started：更新已耗时
            const elapsed = r.data && r.data.elapsed ? Math.round(r.data.elapsed) : Math.round((Date.now() - _transcodePollStart) / 1000);
            if (txt) txt.textContent = `转码中... ${elapsed}s`;
        } catch (e) { /* ignore */ }
    };
    poll(); // 立即查一次
    _transcodePollTimer = setInterval(poll, 1000);
}

export function stopTranscodePolling() {
    if (_transcodePollTimer) {
        clearInterval(_transcodePollTimer);
        _transcodePollTimer = null;
    }
    const el = document.getElementById('playerTranscodeStatus');
    if (el) el.style.display = 'none';
}

export async function playPlaylistSongs(playlistId) {
    const plR = await api('/api/playlist');
    const playlists = plR.data || [];
    const pl = playlists.find(p => p.id === playlistId);
    if (!pl || !pl.songs || pl.songs.length === 0) {
        showToast('歌单为空', 'danger');
        return;
    }
    const songsR = await api('/api/music/songs?limit=' + SONG_FETCH_LIMIT);
    const allSongs = songsR.data?.songs || [];
    const playlistSongs = pl.songs.map(fp => allSongs.find(s => s.filepath === fp)).filter(Boolean);
    if (playlistSongs.length === 0) {
        showToast('歌单中的歌曲已被移除', 'danger');
        return;
    }
    playSongByList(playlistSongs, 0);
}

export async function playAlbumSongs(album, artist) {
    const songsR = await api('/api/music/songs?limit=' + SONG_FETCH_LIMIT);
    const allSongs = songsR.data?.songs || [];
    const albumSongs = allSongs.filter(s =>
        (s.album || '未知专辑') === album && (s.artist || '') === artist
    );
    if (albumSongs.length === 0) {
        showToast('专辑中没有歌曲', 'danger');
        return;
    }
    playSongByList(albumSongs, 0);
}

// ===== 在线下载 =====

export function setFavoritePaths(v) { favoritePaths = v; }
