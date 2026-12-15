"""Persisted Bilibili broadcast metadata and Beijing-time end notices."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import math

BEIJING = timezone(timedelta(hours=8))
DEFAULT_END_TEMPLATE = (
    "⚪ 【下播提醒】{uname} 下播了\n"
    "下播时间：{end_time}\n"
    "直播时长：{duration}\n"
    "开播时间：{start_time}\n"
    "直播标题：{title}\n"
    "> UID {uid} · 个人主页：{profile_url} · {end_time}"
)


def start_timestamp(value, now: float):
    """The batch API's live_time is an epoch timestamp, never a duration."""
    if isinstance(value, bool) or value in (None, "", 0, "0"):
        return None
    try:
        stamp = float(value)
    except (ValueError, TypeError):
        try:
            stamp = datetime.strptime(str(value), "%Y-%m-%d %H:%M:%S").replace(tzinfo=BEIJING).timestamp()
        except (ValueError, TypeError, OverflowError):
            return None
    if not math.isfinite(stamp) or not 946684800 <= stamp <= now:
        return None
    return stamp


def remember_live(session: dict | None, info: dict, now: float) -> dict:
    """Refresh metadata while live, retaining the first observation if needed."""
    saved = dict(session or {})
    authoritative = start_timestamp(info.get("live_time"), now)
    if authoritative is not None:
        # A new API start time also handles a quick restart missed by polling.
        if saved.get("start_time") != authoritative:
            saved["observed_at"] = now
        saved["start_time"] = authoritative
        saved["start_source"] = "bilibili"
    elif not saved:
        saved.update(start_time=None, start_source="observed", observed_at=now)
    for name in ("uname", "title", "room_id", "cover"):
        if info.get(name):
            saved[name] = info[name]
    return saved


def format_time(stamp: float) -> str:
    return datetime.fromtimestamp(stamp, BEIJING).strftime("%Y-%m-%d %H:%M")


def format_duration(seconds: float) -> str:
    minutes = max(0, int(seconds) // 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours} 小时 {minutes} 分钟" if hours else f"{minutes} 分钟"


def end_fields(uid: str, info: dict, monitor: dict, session: dict | None, now: float) -> dict:
    saved = session or {}
    start = start_timestamp(saved.get("start_time"), now)
    observed = start_timestamp(saved.get("observed_at"), now)
    if start is not None:
        started = format_time(start)
        duration = format_duration(now - start)
    elif observed is not None:
        started = "未知（未取得开播时间）"
        duration = f"至少 {format_duration(now - observed)}（自监测起）"
    else:
        started = "未知（未记录）"
        duration = "未知（未记录开播时间）"
    return {
        "uid": str(uid), "uname": saved.get("uname") or info.get("uname") or monitor.get("uname") or "未知UP主",
        "title": saved.get("title") or info.get("title") or "未获取到标题",
        "room_id": saved.get("room_id") or info.get("room_id") or monitor.get("room_id", 0),
        "cover": saved.get("cover") or info.get("cover") or "",
        "start_time": started, "end_time": format_time(now), "duration": duration,
        "profile_url": f"https://space.bilibili.com/{uid}",
    }


def render_end(template: str, fields: dict) -> str:
    # {cover} remains an image marker, with the image appended separately.
    values = {**fields, "cover": ""}
    try:
        return template.format(**values)
    except (KeyError, IndexError, ValueError):
        return DEFAULT_END_TEMPLATE.format(**values)
