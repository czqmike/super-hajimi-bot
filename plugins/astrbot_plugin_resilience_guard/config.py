from __future__ import annotations

import dataclasses
from typing import Any, Mapping


DEFAULT_SLOW_NOTICE_TEXT = "本咪还在查资料，马上就好，稍等一下哦～"
DEFAULT_FALLBACK_NOTICE_TEXT = "主线路刚刚有点卡，本咪切到备用线路继续查，稍等一下哦～"
DEFAULT_ERROR_BACKUP_TEXT = (
    "呜哇，刚才大脑断线了（上游接口波动/超时），这条没能顺利回上，过几秒再 @ 本咪一次试试呀～"
)
DEFAULT_MAX_STEPS_BACKUP_TEXT = (
    "本咪查得太久先停下来啦，可以换个更具体的问法再 @ 我一次哦～"
)
DEFAULT_EMPTY_REPLY_BACKUP_TEXT = (
    "唔，本咪刚才想说话结果嘴瓢没发出来，再 @ 我试一次呀～"
)


def _parse_id_tuple(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        raw_items: list[Any] = value.replace("，", ",").split(",")
    elif isinstance(value, (list, tuple, set)):
        raw_items = list(value)
    else:
        return ()
    items: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        s = str(item).strip()
        if s and s not in seen:
            seen.add(s)
            items.append(s)
    return tuple(items)


@dataclasses.dataclass
class GuardConfig:
    enabled: bool = True
    gemini_signature_guard: bool = True
    gemini_server_parts_retry: bool = True
    xai_native_web_search: bool = True
    xai_native_x_search: bool = True
    xai_search_in_agent_turns: bool = True
    xai_strip_history_reasoning: bool = True
    xai_max_reasoning_chars: int = 8000
    context_compression_fallback_truncate: bool = True
    admin_safety_bypass: bool = True
    safety_bypass_whitelist: tuple[str, ...] = ()
    admin_bypass_safe_mode_prompt: bool = True
    safe_mode_remove_sexual: bool = True
    admin_bypass_content_safety: bool = True
    admin_bypass_gemini_safety: bool = True
    slow_notice_enabled: bool = True
    slow_notice_delay_sec: float = 15.0
    slow_notice_text: str = DEFAULT_SLOW_NOTICE_TEXT
    fallback_notice_text: str = DEFAULT_FALLBACK_NOTICE_TEXT
    error_backup_text: str = DEFAULT_ERROR_BACKUP_TEXT
    max_steps_backup_text: str = DEFAULT_MAX_STEPS_BACKUP_TEXT
    empty_reply_backup_text: str = DEFAULT_EMPTY_REPLY_BACKUP_TEXT

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None) -> "GuardConfig":
        raw = raw or {}
        try:
            delay = float(raw.get("slow_notice_delay_sec", 15.0))
        except (TypeError, ValueError):
            delay = 15.0
        delay = max(1.0, delay)
        try:
            max_xai_reasoning = int(raw.get("xai_max_reasoning_chars", 8000))
        except (TypeError, ValueError):
            max_xai_reasoning = 8000
        max_xai_reasoning = max(0, max_xai_reasoning)

        def _text(key: str, default: str) -> str:
            val = raw.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
            return default

        return cls(
            enabled=bool(raw.get("enabled", True)),
            gemini_signature_guard=bool(raw.get("gemini_signature_guard", True)),
            gemini_server_parts_retry=bool(raw.get("gemini_server_parts_retry", True)),
            xai_native_web_search=bool(raw.get("xai_native_web_search", True)),
            xai_native_x_search=bool(raw.get("xai_native_x_search", True)),
            xai_search_in_agent_turns=bool(raw.get("xai_search_in_agent_turns", True)),
            xai_strip_history_reasoning=bool(raw.get("xai_strip_history_reasoning", True)),
            xai_max_reasoning_chars=max_xai_reasoning,
            context_compression_fallback_truncate=bool(
                raw.get("context_compression_fallback_truncate", True)
            ),
            admin_safety_bypass=bool(raw.get("admin_safety_bypass", True)),
            safety_bypass_whitelist=_parse_id_tuple(raw.get("safety_bypass_whitelist")),
            admin_bypass_safe_mode_prompt=bool(
                raw.get("admin_bypass_safe_mode_prompt", True)
            ),
            safe_mode_remove_sexual=bool(raw.get("safe_mode_remove_sexual", True)),
            admin_bypass_content_safety=bool(
                raw.get("admin_bypass_content_safety", True)
            ),
            admin_bypass_gemini_safety=bool(
                raw.get("admin_bypass_gemini_safety", True)
            ),
            slow_notice_enabled=bool(raw.get("slow_notice_enabled", True)),
            slow_notice_delay_sec=delay,
            slow_notice_text=_text("slow_notice_text", DEFAULT_SLOW_NOTICE_TEXT),
            fallback_notice_text=_text("fallback_notice_text", DEFAULT_FALLBACK_NOTICE_TEXT),
            error_backup_text=_text("error_backup_text", DEFAULT_ERROR_BACKUP_TEXT),
            max_steps_backup_text=_text("max_steps_backup_text", DEFAULT_MAX_STEPS_BACKUP_TEXT),
            empty_reply_backup_text=_text(
                "empty_reply_backup_text", DEFAULT_EMPTY_REPLY_BACKUP_TEXT
            ),
        )
