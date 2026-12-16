"""R6-B9: 多房间同步播放 API（默认关闭，关闭时全部端点返回"未开启"）

路由只做参数收敛与错误映射，业务逻辑在 app/multiroom.py。
"""

from fastapi import APIRouter

from app.multiroom import MultiRoomError, multiroom

router = APIRouter()


def _ok(data) -> dict:
    return {"code": 0, "data": data}


def _err(exc: Exception) -> dict:
    return {"code": 1, "msg": str(exc)}


@router.get("/api/multiroom/status")
async def api_multiroom_status() -> dict:
    """多房间总状态（enabled=false 时不暴露分组与设备状态）"""
    return _ok(multiroom.status())


@router.get("/api/multiroom/groups")
async def api_multiroom_groups() -> dict:
    """分组列表（关闭时返回空列表）"""
    enabled = multiroom.enabled()
    return _ok({"enabled": enabled, "groups": multiroom.groups() if enabled else []})


@router.post("/api/multiroom/groups")
async def api_multiroom_group_save(body: dict) -> dict:
    """新建/更新分组（{id?, name, devices[]}；设备必须已启用且只能属于一个分组）"""
    try:
        return _ok(multiroom.save_group(body))
    except MultiRoomError as e:
        return _err(e)


@router.post("/api/multiroom/groups/delete")
async def api_multiroom_group_delete(body: dict) -> dict:
    """删除分组（只删分组与跟踪状态，不向设备下发停止）"""
    try:
        return _ok(multiroom.delete_group(str(body.get("id", "") or "")))
    except MultiRoomError as e:
        return _err(e)


@router.post("/api/multiroom/play")
async def api_multiroom_play(body: dict) -> dict:
    """组内同步播放（songs/index 省略时为"暂停后恢复"，首次则用全局队列起播）"""
    try:
        return _ok(await multiroom.play(
            str(body.get("group_id", "") or ""),
            songs=body.get("songs", None),
            index=body.get("index", None),
            device_id=body.get("device_id", None),
            mode=body.get("mode", None),
        ))
    except MultiRoomError as e:
        return _err(e)


@router.post("/api/multiroom/pause")
async def api_multiroom_pause(body: dict) -> dict:
    """组内同步暂停"""
    try:
        return _ok(await multiroom.pause(
            str(body.get("group_id", "") or ""),
            device_id=body.get("device_id", None),
        ))
    except MultiRoomError as e:
        return _err(e)


@router.post("/api/multiroom/stop")
async def api_multiroom_stop(body: dict) -> dict:
    """组内同步停止（指定 device_id 时只停该设备，其它设备不受影响）"""
    try:
        return _ok(await multiroom.stop(
            str(body.get("group_id", "") or ""),
            device_id=body.get("device_id", None),
        ))
    except MultiRoomError as e:
        return _err(e)


@router.post("/api/multiroom/seek")
async def api_multiroom_seek(body: dict) -> dict:
    """组内同步跳转（按每台设备已知时长 clamp）"""
    try:
        return _ok(await multiroom.seek(
            str(body.get("group_id", "") or ""),
            body.get("position", 0),
            device_id=body.get("device_id", None),
        ))
    except MultiRoomError as e:
        return _err(e)


@router.post("/api/multiroom/volume")
async def api_multiroom_volume(body: dict) -> dict:
    """组内同步音量（0-100，逐设备下发）"""
    try:
        return _ok(await multiroom.set_volume(
            str(body.get("group_id", "") or ""),
            body.get("volume", 50),
            device_id=body.get("device_id", None),
        ))
    except MultiRoomError as e:
        return _err(e)
