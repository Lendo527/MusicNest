"""R6-B5: 智能歌单规则引擎

规则只描述"选歌条件"，命中结果在请求时实时计算，不落盘歌曲列表：
  artists/albums      包含匹配（任一命中）
  formats             容器类型（flac/mp3/ape…）
  favorite_only       只看歌曲收藏
  favorite_albums     只看收藏过的专辑
  favorite_artists    只看收藏过的歌手
  min_duration/max_duration  时长范围（秒，0=不限）
  added_within_days   最近 N 天入库（按文件 mtime）
  played_within_days  最近 N 天播放过
  order               title|artist|added_desc|random
  limit               1-500

全部为纯函数，便于离线用例；不读配置、不写数据库。
"""

import random
import time

_MAX_LIST = 20
_MAX_TEXT = 50

DEFAULT_ORDER = "added_desc"

ORDERS = ("title", "artist", "added_desc", "random")


def _norm_list(raw, field: str) -> tuple[list[str], str]:
    if raw is None:
        return [], ""
    if not isinstance(raw, list):
        return [], f"{field} 必须是字符串数组"
    if len(raw) > _MAX_LIST:
        return [], f"{field} 最多 {_MAX_LIST} 项"
    out = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            return [], f"{field} 必须是非空字符串数组"
        text = item.strip()
        if len(text) > _MAX_TEXT:
            return [], f"{field} 单项最多 {_MAX_TEXT} 个字符"
        out.append(text)
    return out, ""


def _norm_int(raw, field: str, low: int, high: int) -> tuple[int, str]:
    if raw is None or raw == "":
        return 0, ""
    if type(raw) is not int:
        return 0, f"{field} 必须是整数"
    if not (low <= raw <= high):
        return 0, f"{field} 必须在 {low}-{high} 之间"
    return raw, ""


def normalize_rules(raw) -> tuple[dict, str]:
    """校验并归一化规则，返回 (rules, error)；error 非空时 rules 不可用"""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        return {}, "rules 必须是对象"
    unknown = set(raw) - {
        "artists", "albums", "formats", "favorite_only", "favorite_albums",
        "favorite_artists", "min_duration", "max_duration", "added_within_days",
        "played_within_days", "order", "limit",
    }
    if unknown:
        return {}, f"不支持的规则项: {', '.join(sorted(unknown))}"

    rules: dict = {}
    for field in ("artists", "albums", "formats"):
        value, err = _norm_list(raw.get(field), field)
        if err:
            return {}, err
        rules[field] = value
    for field in ("favorite_only", "favorite_albums", "favorite_artists"):
        value = raw.get(field, False)
        if not isinstance(value, bool):
            return {}, f"{field} 必须是布尔值"
        rules[field] = value
    for field, high in (("min_duration", 86400), ("max_duration", 86400),
                        ("added_within_days", 3650), ("played_within_days", 3650)):
        value, err = _norm_int(raw.get(field), field, 0, high)
        if err:
            return {}, err
        rules[field] = value
    order = raw.get("order", DEFAULT_ORDER)
    if order not in ORDERS:
        return {}, f"order 仅支持 {'/'.join(ORDERS)}"
    rules["order"] = order
    limit, err = _norm_int(raw.get("limit", 100), "limit", 1, 500)
    if err:
        return {}, err
    rules["limit"] = limit or 100
    if rules["min_duration"] and rules["max_duration"] and \
            rules["min_duration"] > rules["max_duration"]:
        return {}, "min_duration 不能大于 max_duration"
    if not any((
        rules["artists"], rules["albums"], rules["formats"],
        rules["favorite_only"], rules["favorite_albums"], rules["favorite_artists"],
        rules["min_duration"], rules["max_duration"],
        rules["added_within_days"], rules["played_within_days"],
    )):
        return {}, "至少填写一个筛选条件"
    return rules, ""


def build_songs(
    rules: dict,
    songs: list[dict],
    favorite_paths=None,
    favorite_albums=None,
    favorite_artists=None,
    history_paths=None,
    now: float = 0.0,
) -> list[dict]:
    """按规则从曲库快照中选歌（返回浅拷贝列表，不改入参）"""
    favorite_paths = set(favorite_paths or ())
    favorite_albums = {str(x).lower() for x in (favorite_albums or ())}
    favorite_artists = {str(x).lower() for x in (favorite_artists or ())}
    history_paths = set(history_paths or ())
    now = now or time.time()

    artists = [a.lower() for a in rules.get("artists", [])]
    albums = [a.lower() for a in rules.get("albums", [])]
    formats = {f.lower() for f in rules.get("formats", [])}
    min_duration = int(rules.get("min_duration", 0) or 0)
    max_duration = int(rules.get("max_duration", 0) or 0)
    added_days = int(rules.get("added_within_days", 0) or 0)
    played_days = int(rules.get("played_within_days", 0) or 0)

    out = []
    for song in songs:
        artist = (song.get("artist") or "").strip()
        album = (song.get("album") or "").strip()
        filepath = song.get("filepath") or ""
        duration = int(song.get("duration") or 0)
        fmt = (song.get("format") or "").lower()
        if artists and not any(a in artist.lower() for a in artists):
            continue
        if albums and not any(a in album.lower() for a in albums):
            continue
        if formats and fmt not in formats:
            continue
        if rules.get("favorite_only") and filepath not in favorite_paths:
            continue
        if rules.get("favorite_albums") and album.lower() not in favorite_albums:
            continue
        if rules.get("favorite_artists") and artist.lower() not in favorite_artists:
            continue
        if min_duration and duration < min_duration:
            continue
        if max_duration and duration > max_duration:
            continue
        if added_days:
            mtime = float(song.get("mtime") or 0)
            if not mtime or now - mtime > added_days * 86400:
                continue
        if played_days and filepath not in history_paths:
            continue
        out.append(dict(song))

    order = rules.get("order", DEFAULT_ORDER)
    if order == "title":
        out.sort(key=lambda s: (s.get("title") or "").lower())
    elif order == "artist":
        out.sort(key=lambda s: ((s.get("artist") or "").lower(), (s.get("title") or "").lower()))
    elif order == "random":
        random.shuffle(out)
    else:
        out.sort(key=lambda s: float(s.get("mtime") or 0), reverse=True)
    return out[: int(rules.get("limit", 100) or 100)]
