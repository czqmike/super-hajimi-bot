from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)

from .exception import VideoDownloadSkippedException


class ForwardLevel:
    """群聊/会话视频搬运等级常量。"""

    ALL = "all"
    VIDEO_ONLY = "video_only"
    INTRO_ONLY = "intro_only"
    OFF = "off"


VALID_FORWARD_LEVELS: tuple[str, ...] = (
    ForwardLevel.ALL,
    ForwardLevel.VIDEO_ONLY,
    ForwardLevel.INTRO_ONLY,
    ForwardLevel.OFF,
)

FORWARD_LEVEL_LABELS: dict[str, str] = {
    ForwardLevel.ALL: "视频+简介",
    ForwardLevel.VIDEO_ONLY: "只搬视频",
    ForwardLevel.INTRO_ONLY: "只搬简介",
    ForwardLevel.OFF: "不搬运",
}

FORWARD_LEVEL_DESCRIPTIONS: dict[str, str] = {
    ForwardLevel.ALL: "同时搬运预览简介和视频/媒体（完整模式）",
    ForwardLevel.VIDEO_ONLY: "只搬运视频本体，不发预览卡片和简介",
    ForwardLevel.INTRO_ONLY: "只搬运预览卡片和简介，不下载也不发视频",
    ForwardLevel.OFF: "不搬运，直接忽略本群链接",
}

_LEVEL_ALIASES: dict[str, str] = {
    # all (3)
    "all": ForwardLevel.ALL,
    "full": ForwardLevel.ALL,
    "both": ForwardLevel.ALL,
    "3": ForwardLevel.ALL,
    "视频+简介": ForwardLevel.ALL,
    "简介+视频": ForwardLevel.ALL,
    "视频和简介": ForwardLevel.ALL,
    "简介和视频": ForwardLevel.ALL,
    "同时搬视频+简介": ForwardLevel.ALL,
    "全搬": ForwardLevel.ALL,
    "完整": ForwardLevel.ALL,
    "全部": ForwardLevel.ALL,
    "开启": ForwardLevel.ALL,
    # video_only (2)
    "video_only": ForwardLevel.VIDEO_ONLY,
    "video-only": ForwardLevel.VIDEO_ONLY,
    "video": ForwardLevel.VIDEO_ONLY,
    "2": ForwardLevel.VIDEO_ONLY,
    "只搬视频": ForwardLevel.VIDEO_ONLY,
    "仅搬视频": ForwardLevel.VIDEO_ONLY,
    "仅视频": ForwardLevel.VIDEO_ONLY,
    "纯视频": ForwardLevel.VIDEO_ONLY,
    "视频": ForwardLevel.VIDEO_ONLY,
    # intro_only (1)
    "intro_only": ForwardLevel.INTRO_ONLY,
    "intro-only": ForwardLevel.INTRO_ONLY,
    "intro": ForwardLevel.INTRO_ONLY,
    "card": ForwardLevel.INTRO_ONLY,
    "card_only": ForwardLevel.INTRO_ONLY,
    "card-only": ForwardLevel.INTRO_ONLY,
    "summary": ForwardLevel.INTRO_ONLY,
    "preview": ForwardLevel.INTRO_ONLY,
    "1": ForwardLevel.INTRO_ONLY,
    "只搬简介": ForwardLevel.INTRO_ONLY,
    "仅搬简介": ForwardLevel.INTRO_ONLY,
    "仅简介": ForwardLevel.INTRO_ONLY,
    "纯简介": ForwardLevel.INTRO_ONLY,
    "简介": ForwardLevel.INTRO_ONLY,
    "仅卡片": ForwardLevel.INTRO_ONLY,
    "只搬卡片": ForwardLevel.INTRO_ONLY,
    "只发简介": ForwardLevel.INTRO_ONLY,
    "只发卡片": ForwardLevel.INTRO_ONLY,
    # off (0)
    "off": ForwardLevel.OFF,
    "none": ForwardLevel.OFF,
    "close": ForwardLevel.OFF,
    "disable": ForwardLevel.OFF,
    "disabled": ForwardLevel.OFF,
    "0": ForwardLevel.OFF,
    "不搬运": ForwardLevel.OFF,
    "不搬": ForwardLevel.OFF,
    "关闭": ForwardLevel.OFF,
    "禁用": ForwardLevel.OFF,
    "停用": ForwardLevel.OFF,
}

_RESET_KEYWORDS: frozenset[str] = frozenset(
    {
        "reset",
        "default",
        "clear",
        "unset",
        "del",
        "delete",
        "remove",
        "恢复默认",
        "默认",
        "清除",
        "重置",
        "跟随默认",
    }
)

_GLOBAL_KEYWORDS: frozenset[str] = frozenset(
    {"global", "default", "全局", "默认"}
)

_LIST_KEYWORDS: frozenset[str] = frozenset(
    {"list", "ls", "status", "all-list", "列表", "查看", "查询", "状态", "全部列表"}
)

_skip_video_download_var: ContextVar[bool] = ContextVar(
    "parserurl_skip_video_download", default=False
)


def parse_forward_level(raw: Any) -> str | None:
    """将用户输入或配置值规范化为标准搬运等级；无法识别时返回 None。"""
    if raw is None:
        return None
    normalized = (
        str(raw)
        .strip()
        .lower()
        .replace("＋", "+")
        .replace(" ", "")
        .replace("\t", "")
    )
    return _LEVEL_ALIASES.get(normalized)


def normalize_forward_level(raw: Any, fallback: str = ForwardLevel.ALL) -> str:
    return parse_forward_level(raw) or fallback


def format_forward_level(level: str) -> str:
    canonical = normalize_forward_level(level)
    return f"{FORWARD_LEVEL_LABELS[canonical]}（{canonical}）"


def is_reset_keyword(raw: str) -> bool:
    return raw.strip().lower() in _RESET_KEYWORDS


def is_global_keyword(raw: str) -> bool:
    return raw.strip().lower() in _GLOBAL_KEYWORDS


def is_list_keyword(raw: str) -> bool:
    return raw.strip().lower() in _LIST_KEYWORDS


def parse_target_key(token: str) -> str | None:
    """解析目标群号或完整 UMO；无法识别为目标时返回 None。"""
    raw = token.strip()
    if not raw:
        return None
    if ":" in raw and len(raw.split(":")) >= 3:
        return raw
    if raw.isdigit() and len(raw) >= 5:
        return raw
    if len(raw) >= 6 and raw[0] in ("g", "G") and raw[1:].isdigit():
        return raw[1:]
    return None


def extract_group_id(event: AstrMessageEvent) -> str:
    """提取群聊 ID；私聊或非群聊消息返回空字符串。"""
    try:
        if event.is_private_chat():
            return ""
    except Exception:
        pass

    if isinstance(event, AiocqhttpMessageEvent):
        raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
        if isinstance(raw, dict):
            gid = raw.get("group_id")
            if gid is not None and str(gid).strip():
                return str(gid).strip()

    get_gid = getattr(event, "get_group_id", None)
    if callable(get_gid):
        gid = get_gid()
        if gid is not None and str(gid).strip():
            return str(gid).strip()

    msg_obj = getattr(event, "message_obj", None)
    gid = getattr(msg_obj, "group_id", None)
    if gid is not None and str(gid).strip():
        return str(gid).strip()

    umo = str(getattr(event, "unified_msg_origin", "") or "")
    parts = umo.split(":")
    if len(parts) >= 3 and parts[1] == "GroupMessage" and parts[2].strip():
        return parts[2].strip()
    return ""


def should_skip_video_download() -> bool:
    return _skip_video_download_var.get()


@contextmanager
def skip_video_downloads(enabled: bool = True) -> Iterator[None]:
    if not enabled:
        yield
        return
    token = _skip_video_download_var.set(True)
    try:
        yield
    finally:
        _skip_video_download_var.reset(token)


def consume_task_result(task: asyncio.Task[Any]) -> None:
    if task.cancelled():
        return
    try:
        task.exception()
    except asyncio.CancelledError:
        pass


def cancel_task_safely(task: Any) -> None:
    if not isinstance(task, asyncio.Task):
        return
    if task.done():
        consume_task_result(task)
        return
    task.add_done_callback(consume_task_result)
    task.cancel()


def create_skipped_video_task(name: str = "skipped_video_download") -> asyncio.Task[Path]:
    async def _skipped() -> Path:
        raise VideoDownloadSkippedException()

    task = asyncio.create_task(_skipped(), name=name)
    task.add_done_callback(consume_task_result)
    return task
