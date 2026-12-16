"""R6-B9: 多房间同步播放（实验特性，默认关闭）

边界与口径：
* `multiroom_enabled=false`（默认）时本模块所有入口直接返回"未开启"，
  不读写全局 `play_state`，不注册任何后台任务，路由/拦截/语音行为与单设备完全一致；
* 开启后按「分组（zone）」管理：每台设备持有独立的 `PlayState`
  （队列 / current_index / 进度原点 / 音量 / 模式），与全局 `play_state` 隔离；
* 组内 play/pause/stop/seek/volume 逐设备下发；起播用「同一时间原点 +
  落后补偿 seek」做 best-effort 对齐（真机同步时序无法在沙箱验证，见 README 手工回归）；
* 每台设备一把独立锁，串行本设备收到的多房间指令；单设备 stop 只停该设备，
  不影响同组其它设备，也不改写全局播放状态；
* 拦截状态按设备记录：MediaWatcher 的拦截观察回调调用 `note_intercept`，
  只更新该设备的多房间状态，不改变拦截链路本身。

依赖说明：播放下发复用 core 的 URL 构造要素（`_ensure_server_host` /
`_get_device_hardware` / `needs_mp3` / `needs_music_api` / `_song_key` /
`_online_urls` / `scanner`），但**不复用** `_play_on_device`——后者会写全局
`play_state`，多房间必须保持全局状态不变。
"""

import asyncio
import copy
import hashlib
import logging
import time
import uuid
from typing import Optional

from app.config import config
from app import core as _core

logger = logging.getLogger("musicnest")

# 分组上限（配置面与前端同时约束，避免超长结构写进 config.yaml）
MAX_GROUPS = 8
MAX_GROUP_DEVICES = 16
MAX_GROUP_NAME = 30

# 起播对齐：落后超过该秒数才补发 seek（避免正常抖动产生多余 UBus 调用）
ALIGN_SEEK_THRESHOLD = 1.0

# 状态轮询间隔兜底（配置缺失/非法时）
DEFAULT_SYNC_INTERVAL = 5.0


class MultiRoomError(Exception):
    """多房间操作的可预期错误（路由层转成 {code:1, msg}）"""


class RoomState:
    """单台设备的多房间运行状态（与全局 play_state 完全隔离）"""

    def __init__(self, device_id: str):
        self.device_id = device_id
        self.play = _core.PlayState()
        self.play.device_id = device_id
        # 最近一次下发的曲目指纹（title|duration），供诊断展示与拦截对照
        self.fingerprint = ""
        self.last_dispatched_at = 0.0
        self.last_intercept_at = 0.0
        self.last_intercept_query = ""
        self.intercept_count = 0
        self.last_error = ""
        self.last_sync_at = 0.0
        self.position = 0
        self._lock: Optional[asyncio.Lock] = None
        self._lock_loop = None

    def lock(self) -> asyncio.Lock:
        """每设备独立锁；按当前事件循环惰性重建（测试里 asyncio.run 会换循环）"""
        loop = asyncio.get_running_loop()
        if self._lock is None or self._lock_loop is not loop:
            self._lock = asyncio.Lock()
            self._lock_loop = loop
        return self._lock


def _normalize_devices_ids(raw) -> list[str]:
    out: list[str] = []
    for item in raw or []:
        if not isinstance(item, str):
            continue
        did = item.strip()
        if did and did not in out:
            out.append(did)
    return out


class MultiRoomManager:
    """多房间管理器（分组 + 每设备独立播控）"""

    def __init__(self):
        self._states: dict[str, RoomState] = {}
        self._sync_task: Optional[asyncio.Task] = None

    # ===== 基础状态 =====

    def enabled(self) -> bool:
        try:
            return bool(config.get("multiroom_enabled", False))
        except Exception:
            return False

    def sync_interval(self) -> float:
        try:
            val = float(config.get("multiroom_sync_interval", DEFAULT_SYNC_INTERVAL))
        except (TypeError, ValueError):
            return DEFAULT_SYNC_INTERVAL
        return max(2.0, min(60.0, val))

    def groups(self) -> list[dict]:
        """读取并规范化分组配置（丢弃坏结构；不改写配置文件）"""
        raw = config.get("multiroom_groups", []) or []
        if not isinstance(raw, list):
            return []
        out: list[dict] = []
        seen_groups: set[str] = set()
        used_devices: set[str] = set()
        for item in raw:
            if not isinstance(item, dict):
                continue
            gid = str(item.get("id") or "").strip()
            if not gid or gid in seen_groups:
                continue
            name = "".join(ch for ch in str(item.get("name") or "") if ch.isprintable()).strip()
            devices = [d for d in _normalize_devices_ids(item.get("devices")) if d not in used_devices]
            if not devices:
                logger.debug("[MultiRoom] 跳过没有可用设备的分组: %s", gid)
                continue
            seen_groups.add(gid)
            used_devices.update(devices)
            out.append({"id": gid, "name": name or gid, "devices": devices})
        return out

    def group(self, group_id: str) -> Optional[dict]:
        for g in self.groups():
            if g["id"] == group_id:
                return g
        return None

    def _require_enabled(self) -> None:
        if not self.enabled():
            raise MultiRoomError("多房间同步未开启（multiroom_enabled=false）")

    def _require_group(self, group_id: str) -> dict:
        group = self.group(str(group_id or "").strip())
        if not group:
            raise MultiRoomError(f"分组不存在: {group_id}")
        return group

    def _selected(self, device_id: str) -> bool:
        selections = config.get("device_selections", {}) or {}
        return bool(selections.get(device_id, False))

    def _target_devices(self, group: dict, device_id: Optional[str]) -> list[str]:
        """组内目标设备：可选单设备，且必须仍处于「已启用」状态"""
        if device_id:
            did = str(device_id)
            if did not in group["devices"]:
                raise MultiRoomError("设备不在该分组内")
            candidates = [did]
        else:
            candidates = list(group["devices"])
        selected = [d for d in candidates if self._selected(d)]
        if not selected:
            raise MultiRoomError("分组内没有已启用的设备")
        return selected

    def _state(self, device_id: str) -> RoomState:
        st = self._states.get(device_id)
        if st is None:
            st = RoomState(device_id)
            self._states[device_id] = st
        return st

    def get_state(self, device_id: str) -> Optional[RoomState]:
        """测试/诊断用：只读获取某设备的运行状态"""
        return self._states.get(device_id)

    def _prune_states(self) -> None:
        """移除已不在任何分组的设备状态（只丢跟踪，不发停止指令）"""
        if not self.enabled():
            self._states.clear()
            return
        valid = {d for g in self.groups() for d in g["devices"]}
        for did in [d for d in self._states if d not in valid]:
            self._states.pop(did, None)

    def reset(self) -> None:
        """清空全部运行状态（关闭多房间/配置重置时）"""
        self._states.clear()

    # ===== 分组 CRUD =====

    def save_group(self, body: dict) -> dict:
        self._require_enabled()
        if not isinstance(body, dict):
            raise MultiRoomError("请求体必须是 JSON 对象")
        name = "".join(
            ch for ch in str(body.get("name") or "") if ch.isprintable()
        ).strip()
        if not name:
            raise MultiRoomError("分组名称不能为空")
        if len(name) > MAX_GROUP_NAME:
            raise MultiRoomError(f"分组名称最多 {MAX_GROUP_NAME} 个字符")

        raw_devices = body.get("devices")
        if not isinstance(raw_devices, list) or not raw_devices:
            raise MultiRoomError("分组至少需要一台设备")
        if len(raw_devices) > MAX_GROUP_DEVICES:
            raise MultiRoomError(f"单个分组最多 {MAX_GROUP_DEVICES} 台设备")
        devices: list[str] = []
        for item in raw_devices:
            if not isinstance(item, str) or not item.strip():
                raise MultiRoomError("devices 必须是设备 ID 字符串数组")
            did = item.strip()
            if did in devices:
                continue
            if not self._selected(did):
                raise MultiRoomError(f"设备未启用，不能加入分组: {did[:12]}...")
            devices.append(did)
        if not devices:
            raise MultiRoomError("分组至少需要一台已启用设备")

        groups = self.groups()
        group_id = str(body.get("id") or "").strip()
        if group_id:
            if group_id not in {g["id"] for g in groups}:
                raise MultiRoomError(f"分组不存在: {group_id}")
        else:
            if len(groups) >= MAX_GROUPS:
                raise MultiRoomError(f"最多支持 {MAX_GROUPS} 个分组")
            group_id = uuid.uuid4().hex[:8]

        for g in groups:
            if g["id"] == group_id:
                continue
            dup = set(g["devices"]) & set(devices)
            if dup:
                other = next(iter(dup))
                raise MultiRoomError(f"设备已属于分组「{g['name']}」，一台设备只能在一个分组: {other[:12]}...")

        new_group = {"id": group_id, "name": name, "devices": devices}
        out: list[dict] = []
        replaced = False
        for g in groups:
            if g["id"] == group_id:
                out.append(new_group)
                replaced = True
            else:
                out.append(g)
        if not replaced:
            out.append(new_group)
        config.set("multiroom_groups", out)
        self._prune_states()
        logger.info("[MultiRoom] 分组已保存: %s (%s) devices=%d", name, group_id, len(devices))
        return new_group

    def delete_group(self, group_id: str) -> dict:
        self._require_enabled()
        gid = str(group_id or "").strip()
        groups = self.groups()
        target = next((g for g in groups if g["id"] == gid), None)
        if target is None:
            raise MultiRoomError(f"分组不存在: {group_id}")
        config.set("multiroom_groups", [g for g in groups if g["id"] != gid])
        self._prune_states()
        logger.info("[MultiRoom] 分组已删除: %s (%s)", target["name"], gid)
        return {"id": gid, "deleted": True}

    # ===== 播放下发 =====

    async def _dispatch_song(self, client, device_id: str, song: dict) -> tuple[bool, str]:
        """向单台设备下发一首歌（不写全局 play_state）"""
        if not isinstance(song, dict):
            return False, "无有效歌曲"
        filepath = str(song.get("filepath") or "")
        if not filepath:
            return False, "歌曲缺少 filepath"
        server_host = _core._ensure_server_host()
        if not server_host or "localhost" in server_host or "127.0.0.1" in server_host:
            return False, "server_host 仍为 localhost，音箱无法拉流"
        hardware = await _core._get_device_hardware(device_id)
        auto_api = config.get("auto_music_api", True)
        use_music_api = bool(auto_api and _core.needs_music_api(hardware))

        if filepath.startswith(("http://", "https://")):
            url_hash = hashlib.md5(filepath.encode()).hexdigest()[:16]
            _core._online_urls[url_hash] = (filepath, time.time())
            _core._online_urls.move_to_end(url_hash)
            if len(_core._online_urls) > 5000:
                _core._online_urls.popitem(last=False)
            url = f"{server_host}/api/music/proxy/{url_hash}"
        else:
            real_index = _core.scanner.get_index_by_filepath(filepath)
            if real_index is None:
                return False, "文件不在曲库索引中（可能尚未扫描完成）"
            needs_mp3_flag = _core.needs_mp3(hardware)
            suffix = "?transcode=1" if needs_mp3_flag else ""
            url = f"{server_host}/api/music/play/key/{_core._song_key(filepath)}{suffix}"
            if needs_mp3_flag and not filepath.lower().endswith(".mp3"):
                _core._create_background_task(
                    _core._ensure_transcode_cached(filepath), "multiroom_pretranscode"
                )

        try:
            # 与单设备路径一致：先标记自播（轨道2 依赖该指纹避免误拦截）
            client.mark_own_play(device_id, song.get("title"), song.get("duration"))
            if use_music_api:
                ok = await client.play_music_url(device_id, url)
            else:
                ok = await client.play_url(device_id, url)
        except Exception as e:
            logger.warning("[MultiRoom] 下发失败 device=%s: %s", device_id[:12], e)
            return False, str(e)[:120]
        return bool(ok), "" if ok else "播放指令发送失败"

    async def _dispatch_one(self, client, st: RoomState, song: dict) -> tuple[bool, str, float]:
        """设备锁内下发，返回 (ok, error, 完成时间)"""
        async with st.lock():
            ok, err = await self._dispatch_song(client, st.device_id, song)
            finish = time.monotonic()
            if ok:
                st.play.is_playing = True
                st.play._pause_elapsed = 0.0
                st.play._play_start_time = finish
                st.play.duration = int(song.get("duration") or 0)
                st.fingerprint = f"{song.get('title') or ''}|{int(song.get('duration') or 0)}"
                st.position = 0
                st.last_dispatched_at = time.time()
                st.last_error = ""
            else:
                st.play.is_playing = False
                st.last_error = err
            return ok, err, finish

    def _coerce_songs(self, songs) -> Optional[list[dict]]:
        if not isinstance(songs, list):
            raise MultiRoomError("songs 必须是数组")
        return [s for s in songs if isinstance(s, dict)]

    # ===== 同步控制 =====

    async def play(self, group_id: str, songs=None, index=None,
                   device_id: Optional[str] = None, mode: Optional[str] = None) -> dict:
        """组内同步播放：首播下发 / 暂停后恢复（best-effort 对齐）"""
        self._require_enabled()
        group = self._require_group(group_id)
        devices = self._target_devices(group, device_id)
        client = _core.miot_client
        if client is None:
            raise MultiRoomError("小米账号未登录，无法同步播放")

        # 暂停后恢复：所有目标设备都已有队列且当前未在播放
        resume = (
            songs is None and index is None
            and all(
                (self._states.get(d) is not None
                 and self._states[d].play.current_index is not None
                 and not self._states[d].play.is_playing)
                for d in devices
            )
        )
        if resume:
            return await self._resume(group, devices, client)

        playlist = self._coerce_songs(songs) if songs is not None else None
        if playlist is None:
            base_state = self._states.get(devices[0])
            if base_state is not None and base_state.play.playlist:
                playlist = list(base_state.play.playlist)
            else:
                playlist = [s for s in (_core.play_state.playlist or []) if isinstance(s, dict)]
        if not playlist:
            raise MultiRoomError("播放队列为空（请先选歌或传入 songs）")
        if index is None:
            base_state = self._states.get(devices[0])
            if base_state is not None and base_state.play.current_index is not None:
                index = base_state.play.current_index
            elif _core.play_state.current_index is not None:
                index = _core.play_state.current_index
            else:
                index = 0
        if isinstance(index, bool) or not isinstance(index, int):
            raise MultiRoomError("index 必须是整数")
        if index < 0 or index >= len(playlist):
            raise MultiRoomError(f"歌曲索引越界: {index}")

        play_mode = None
        if mode is not None:
            try:
                play_mode = _core.PlayMode(str(mode))
            except ValueError:
                raise MultiRoomError(f"无效的播放模式: {mode}")

        started: list[str] = []
        failed: list[dict] = []
        finishes: dict[str, float] = {}
        async def _one(did: str):
            st = self._state(did)
            had_queue = bool(st.play.playlist)
            st.play.playlist = [copy.deepcopy(s) for s in playlist]
            st.play.current_index = index
            if play_mode is not None:
                st.play.mode = play_mode
            elif not had_queue:
                # 首次组内起播沿用用户当前的全局播放模式（之后按设备独立保存）
                st.play.mode = _core.play_state.mode
            st.play.source = "device"
            song = st.play.current_song() or {}
            ok, err, finish = await self._dispatch_one(client, st, song)
            return did, ok, err, finish

        results = await asyncio.gather(*[_one(d) for d in devices], return_exceptions=True)
        for item in results:
            if isinstance(item, Exception):
                logger.warning("[MultiRoom] 组内起播异常: %s", item)
                continue
            did, ok, err, finish = item
            if ok:
                started.append(did)
                finishes[did] = finish
            else:
                failed.append({"device_id": did, "error": err})

        # best-effort 对齐：统一进度原点，落后超过阈值的设备补发 seek
        aligned: dict[str, int] = {}
        if finishes:
            t0 = min(finishes.values())
            for did, finish in finishes.items():
                st = self._states[did]
                st.play._play_start_time = t0
                lag = finish - t0
                if lag >= ALIGN_SEEK_THRESHOLD and st.play.duration > int(lag):
                    try:
                        if await client.seek(did, int(lag)):
                            aligned[did] = int(lag)
                    except Exception as e:
                        logger.debug("[MultiRoom] 对齐 seek 失败 device=%s: %s", did[:12], e)

        logger.info(
            "[MultiRoom] 组内起播: group=%s index=%s started=%d failed=%d aligned=%d",
            group["id"], index, len(started), len(failed), len(aligned),
        )
        return {
            "group_id": group["id"],
            "index": index,
            "started": started,
            "failed": failed,
            "aligned": aligned,
            "states": self._group_states(group),
        }

    async def _resume(self, group: dict, devices: list[str], client) -> dict:
        started: list[str] = []
        failed: list[dict] = []

        async def _one(did: str):
            st = self._state(did)
            async with st.lock():
                try:
                    ok = await client.player_play(did)
                except Exception as e:
                    ok, err = False, str(e)[:120]
                else:
                    err = "" if ok else "恢复播放失败"
                if ok:
                    st.play.is_playing = True
                    st.play._play_start_time = time.monotonic() - max(0.0, st.play._pause_elapsed)
                    st.position = int(st.play._pause_elapsed)
                    st.last_error = ""
                else:
                    st.last_error = err
                return did, ok, err

        results = await asyncio.gather(*[_one(d) for d in devices], return_exceptions=True)
        for item in results:
            if isinstance(item, Exception):
                continue
            did, ok, err = item
            (started if ok else failed).append(did if ok else {"device_id": did, "error": err})
        logger.info("[MultiRoom] 组内恢复播放: group=%s ok=%d failed=%d",
                    group["id"], len(started), len(failed))
        return {
            "group_id": group["id"],
            "resumed": True,
            "started": started,
            "failed": failed,
            "states": self._group_states(group),
        }

    async def pause(self, group_id: str, device_id: Optional[str] = None) -> dict:
        self._require_enabled()
        group = self._require_group(group_id)
        devices = self._target_devices(group, device_id)
        client = _core.miot_client
        if client is None:
            raise MultiRoomError("小米账号未登录，无法同步暂停")

        paused: list[str] = []
        failed: list[dict] = []
        for did in devices:
            st = self._state(did)
            async with st.lock():
                try:
                    ok = await client.player_pause(did)
                except Exception as e:
                    ok, err = False, str(e)[:120]
                else:
                    err = "" if ok else "暂停指令发送失败"
                if ok:
                    if st.play._play_start_time > 0:
                        st.play._pause_elapsed = time.monotonic() - st.play._play_start_time
                        st.position = int(st.play._pause_elapsed)
                    st.play.is_playing = False
                    st.last_error = ""
                    paused.append(did)
                else:
                    st.last_error = err
                    failed.append({"device_id": did, "error": err})
        return {
            "group_id": group["id"],
            "paused": paused,
            "failed": failed,
            "states": self._group_states(group),
        }

    async def stop(self, group_id: str, device_id: Optional[str] = None) -> dict:
        self._require_enabled()
        group = self._require_group(group_id)
        devices = self._target_devices(group, device_id)
        client = _core.miot_client
        if client is None:
            raise MultiRoomError("小米账号未登录，无法同步停止")

        stopped: list[str] = []
        failed: list[dict] = []
        for did in devices:
            st = self._state(did)
            async with st.lock():
                try:
                    ok = await client.player_stop(did)
                except Exception as e:
                    ok, err = False, str(e)[:120]
                else:
                    err = "" if ok else "停止指令发送失败"
                if ok:
                    st.play.stop_playing()
                    st.position = 0
                    st.last_error = ""
                    stopped.append(did)
                else:
                    st.last_error = err
                    failed.append({"device_id": did, "error": err})
        logger.info("[MultiRoom] 组内停止: group=%s stopped=%d failed=%d",
                    group["id"], len(stopped), len(failed))
        return {
            "group_id": group["id"],
            "stopped": stopped,
            "failed": failed,
            "states": self._group_states(group),
        }

    async def seek(self, group_id: str, position, device_id: Optional[str] = None) -> dict:
        self._require_enabled()
        group = self._require_group(group_id)
        devices = self._target_devices(group, device_id)
        if isinstance(position, bool) or not isinstance(position, (int, float)):
            raise MultiRoomError("position 必须是整数")
        pos = max(0, int(position))
        client = _core.miot_client
        if client is None:
            raise MultiRoomError("小米账号未登录，无法同步跳转")

        seeked: list[str] = []
        failed: list[dict] = []
        for did in devices:
            st = self._state(did)
            async with st.lock():
                target = pos
                if st.play.duration > 0:
                    target = min(pos, st.play.duration)
                try:
                    ok = await client.seek(did, target)
                except Exception as e:
                    ok, err = False, str(e)[:120]
                else:
                    err = "" if ok else "跳转指令发送失败"
                if ok:
                    st.position = target
                    if st.play.is_playing:
                        st.play._play_start_time = time.monotonic() - target
                    else:
                        st.play._pause_elapsed = float(target)
                    st.last_error = ""
                    seeked.append(did)
                else:
                    st.last_error = err
                    failed.append({"device_id": did, "error": err})
        return {
            "group_id": group["id"],
            "position": pos,
            "seeked": seeked,
            "failed": failed,
            "states": self._group_states(group),
        }

    async def set_volume(self, group_id: str, volume, device_id: Optional[str] = None) -> dict:
        self._require_enabled()
        group = self._require_group(group_id)
        devices = self._target_devices(group, device_id)
        if isinstance(volume, bool) or not isinstance(volume, (int, float)):
            raise MultiRoomError("volume 必须是 0-100 的整数")
        vol = max(0, min(100, int(volume)))
        client = _core.miot_client
        if client is None:
            raise MultiRoomError("小米账号未登录，无法同步音量")

        applied: list[str] = []
        failed: list[dict] = []
        for did in devices:
            st = self._state(did)
            async with st.lock():
                try:
                    ok = await client.set_volume(did, vol)
                except Exception as e:
                    ok, err = False, str(e)[:120]
                else:
                    err = "" if ok else "音量指令发送失败"
                if ok:
                    st.play.volume = vol
                    st.last_error = ""
                    applied.append(did)
                else:
                    st.last_error = err
                    failed.append({"device_id": did, "error": err})
        if applied:
            try:
                from app.events import emit
                emit("volume_change", device_id=",".join(applied), volume=vol, source="multiroom")
            except Exception:
                pass
        return {
            "group_id": group["id"],
            "volume": vol,
            "applied": applied,
            "failed": failed,
            "states": self._group_states(group),
        }

    # ===== 全屋（所有分组）批量操作 =====

    async def play_all_rooms(self, index=None) -> dict:
        """对全部分组下发同步播放（语音“全屋播放”复用）"""
        self._require_enabled()
        groups = self.groups()
        if not groups:
            raise MultiRoomError("尚未配置多房间分组")
        started: list[str] = []
        failed: list[dict] = []
        results: list[dict] = []
        for g in groups:
            try:
                data = await self.play(g["id"], index=index)
            except MultiRoomError as e:
                failed.append({"group_id": g["id"], "error": str(e)})
                continue
            started.extend(data.get("started") or [])
            failed.extend(data.get("failed") or [])
            results.append(data)
        return {
            "groups": [g["id"] for g in groups],
            "started": started,
            "failed": failed,
            "results": results,
        }

    async def stop_all_rooms(self) -> dict:
        """停止全部分组的设备（语音“全屋停止”复用；逐组独立，互不影响）"""
        self._require_enabled()
        groups = self.groups()
        if not groups:
            raise MultiRoomError("尚未配置多房间分组")
        stopped: list[str] = []
        failed: list[dict] = []
        results: list[dict] = []
        for g in groups:
            try:
                data = await self.stop(g["id"])
            except MultiRoomError as e:
                failed.append({"group_id": g["id"], "error": str(e)})
                continue
            stopped.extend(data.get("stopped") or [])
            failed.extend(data.get("failed") or [])
            results.append(data)
        return {
            "groups": [g["id"] for g in groups],
            "stopped": stopped,
            "failed": failed,
            "results": results,
        }

    # ===== 状态 =====

    def _device_alias(self, device_id: str) -> str:
        aliases = config.get("device_aliases", {}) or {}
        return str(aliases.get(device_id, "") or "")

    def _state_snapshot(self, st: RoomState) -> dict:
        play = st.play
        song = play.current_song() or {}
        position = st.position
        if play.is_playing and play._play_start_time > 0:
            position = int(max(0, time.monotonic() - play._play_start_time))
            if play.duration > 0:
                position = min(position, play.duration)
        elif play._pause_elapsed > 0:
            position = int(play._pause_elapsed)
        return {
            "device_id": st.device_id,
            "alias": self._device_alias(st.device_id),
            "selected": self._selected(st.device_id),
            "is_playing": bool(play.is_playing),
            "current_index": play.current_index,
            "title": song.get("title", ""),
            "artist": song.get("artist", ""),
            "volume": play.volume,
            "mode": play.mode.value,
            "duration": play.duration,
            "position": position,
            "playlist_length": len(play.playlist or []),
            "fingerprint": st.fingerprint,
            "last_intercept_at": st.last_intercept_at or None,
            "last_intercept_query": st.last_intercept_query,
            "intercept_count": st.intercept_count,
            "last_error": st.last_error,
            "last_sync_at": st.last_sync_at or None,
        }

    def _group_states(self, group: dict) -> list[dict]:
        out = []
        for did in group["devices"]:
            st = self._states.get(did)
            if st is None:
                out.append({
                    "device_id": did,
                    "alias": self._device_alias(did),
                    "selected": self._selected(did),
                    "is_playing": False,
                    "current_index": None,
                    "title": "",
                    "artist": "",
                    "volume": 50,
                    "mode": _core.PlayMode.SINGLE.value,
                    "duration": 0,
                    "position": 0,
                    "playlist_length": 0,
                    "fingerprint": "",
                    "last_intercept_at": None,
                    "last_intercept_query": "",
                    "intercept_count": 0,
                    "last_error": "",
                    "last_sync_at": None,
                })
                continue
            out.append(self._state_snapshot(st))
        return out

    def status(self) -> dict:
        """多房间状态（关闭时只回 enabled=false，不暴露分组）"""
        enabled = self.enabled()
        selections = config.get("device_selections", {}) or {}
        devices = [
            {"device_id": did, "alias": self._device_alias(did)}
            for did, selected in selections.items() if selected
        ]
        if not enabled:
            return {
                "enabled": False,
                "sync_interval": self.sync_interval(),
                "devices": devices,
                "groups": [],
                "states": [],
            }
        groups = self.groups()
        states = [self._state_snapshot(st) for st in self._states.values()]
        return {
            "enabled": True,
            "sync_interval": self.sync_interval(),
            "devices": devices,
            "groups": [
                {**g, "states": self._group_states(g)} for g in groups
            ],
            "states": states,
        }

    # ===== 拦截观察（只记录，不影响拦截） =====

    def note_intercept(self, device_id: str, query: Optional[str] = None) -> None:
        """MediaWatcher 拦截回调：更新该设备的多房间状态"""
        if not self.enabled():
            return
        st = self._states.get(device_id)
        if st is None:
            return
        st.last_intercept_at = time.time()
        st.last_intercept_query = (query or "")[:120]
        st.intercept_count += 1
        st.play.is_playing = False
        st.fingerprint = ""
        st.last_error = "设备原生播放已被拦截"

    # ===== 后台状态轮询（每设备独立读取，只读不改播放） =====

    def start(self) -> None:
        """启动状态轮询任务（未开启/无事件循环时静默跳过）"""
        if not self.enabled():
            return
        if self._sync_task is not None and not self._sync_task.done():
            return
        try:
            self._sync_task = asyncio.create_task(self._sync_loop())
        except RuntimeError:
            self._sync_task = None

    async def stop_task(self) -> None:
        task = self._sync_task
        self._sync_task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    async def on_config_changed(self) -> None:
        """配置热更新：开启/关闭/分组变化后收敛运行状态"""
        if not self.enabled():
            await self.stop_task()
            self.reset()
            return
        self._prune_states()
        self.start()

    async def _sync_loop(self) -> None:
        while True:
            try:
                if not self.enabled():
                    return
                interval = self.sync_interval()
                client = _core.miot_client
                states = [s for s in self._states.values() if s.play.current_index is not None]
                if client is not None:
                    for st in states:
                        await self._sync_one(client, st)
                await asyncio.sleep(interval)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.debug("[MultiRoom] 状态轮询异常（忽略）: %s", e)
                await asyncio.sleep(self.sync_interval())

    async def _sync_one(self, client, st: RoomState) -> None:
        """读取单台设备播放状态（只更新本设备的多房间状态）"""
        try:
            raw = await asyncio.wait_for(client.get_player_status(st.device_id), timeout=2.0)
        except asyncio.TimeoutError:
            st.last_error = "状态查询超时"
            return
        except Exception as e:
            st.last_error = f"状态查询失败: {e}"[:120]
            return
        info = _core._parse_player_info(raw)
        if not isinstance(info, dict) or info.get("status", -1) < 0:
            st.last_error = "播放状态解析失败"
            return
        st.last_error = ""
        st.last_sync_at = time.time()
        st.play.is_playing = info.get("status") == 1
        duration = int(info.get("duration") or 0)
        if duration > 0:
            st.play.duration = duration
        position = int(info.get("position") or 0)
        st.position = position
        if st.play.is_playing:
            st.play._play_start_time = time.monotonic() - max(0, position)
            st.play._pause_elapsed = 0.0
        elif position > 0:
            st.play._pause_elapsed = float(position)


# 进程内单例（路由与生命周期共享）
multiroom = MultiRoomManager()
