from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
from typing import Any, Mapping
import uuid
from zoneinfo import ZoneInfo

VALID_CATEGORIES: tuple[str, ...] = (
    "基本情况",
    "偏好",
    "近期状态",
    "重要约定",
    "习惯",
    "一般",
)

CATEGORY_ALIASES: dict[str, str] = {
    "基本": "基本情况",
    "资料": "基本情况",
    "信息": "基本情况",
    "背景": "基本情况",
    "人设": "基本情况",
    "profile": "基本情况",
    "喜好": "偏好",
    "喜欢": "偏好",
    "preference": "偏好",
    "近况": "近期状态",
    "状态": "近期状态",
    "status": "近期状态",
    "约定": "重要约定",
    "计划": "重要约定",
    "提醒": "重要约定",
    "plan": "重要约定",
    "作息": "习惯",
    "habit": "习惯",
    "其他": "一般",
    "general": "一般",
}

GROUP_CATEGORIES: tuple[str, ...] = (
    "群友画像",
    "群内共识",
    "群梗文化",
    "近期动态",
    "重要约定",
    "一般",
)

GROUP_CATEGORY_ALIASES: dict[str, str] = {
    "群友": "群友画像",
    "成员": "群友画像",
    "人物": "群友画像",
    "画像": "群友画像",
    "昵称": "群友画像",
    "外号": "群友画像",
    "基本情况": "群友画像",
    "偏好": "群友画像",
    "喜好": "群友画像",
    "member": "群友画像",
    "profile": "群友画像",
    "共识": "群内共识",
    "群规": "群内共识",
    "规则": "群内共识",
    "习惯": "群内共识",
    "consensus": "群内共识",
    "rule": "群内共识",
    "梗": "群梗文化",
    "群梗": "群梗文化",
    "黑话": "群梗文化",
    "文化": "群梗文化",
    "名场面": "群梗文化",
    "meme": "群梗文化",
    "动态": "近期动态",
    "近况": "近期动态",
    "近期状态": "近期动态",
    "话题": "近期动态",
    "进展": "近期动态",
    "status": "近期动态",
    "topic": "近期动态",
    "约定": "重要约定",
    "计划": "重要约定",
    "活动": "重要约定",
    "提醒": "重要约定",
    "开黑": "重要约定",
    "plan": "重要约定",
    "其他": "一般",
    "general": "一般",
}

MEMORY_PROMPT_MARKER = "## 长期记忆（跨对话保留"
MEMORY_RULES_MARKER = "## 长期记忆使用规则（仅私聊）"
GROUP_MEMORY_PROMPT_MARKER = "## 群聊长期记忆（仅限当前群共享"
GROUP_MEMORY_RULES_MARKER = "## 群聊记忆使用规则"
ASTRBOT_SUMMARY_PREFIX = "Our previous history conversation summary:"
VALID_ROLLBACK_MODES: tuple[str, ...] = ("all_unanswered_errors", "block_only")

MAX_CONTENT_CHARS = 220
MAX_PROCESSED_HASHES = 40
MAX_ROLLING_SUMMARY_CHARS = 450
MAX_AMBIENT_LINE_CHARS = 240

# Block obvious API keys / private keys from ever being written to memory.
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
)

# Recognize upstream content-safety blocks and invalid-input rejections across providers.
_CONTENT_BLOCK_ERROR_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"candidates\s+is\s+empty", re.IGNORECASE),
    re.compile(r"\bprohibited_content\b", re.IGNORECASE),
    re.compile(r"\bimage_safety\b", re.IGNORECASE),
    re.compile(r"\bblock_reason\b", re.IGNORECASE),
    re.compile(r"\bprompt_feedback\b", re.IGNORECASE),
    re.compile(r"\bblocklist\b", re.IGNORECASE),
    re.compile(r"\bspii\b", re.IGNORECASE),
    re.compile(r"content[_\s-]?filter", re.IGNORECASE),
    re.compile(r"content\s+management\s+policy", re.IGNORECASE),
    re.compile(r"content\s+moderated", re.IGNORECASE),
    re.compile(r"safety\s+violation", re.IGNORECASE),
    re.compile(r"policy\s+violation", re.IGNORECASE),
    re.compile(r"failed\s+.*safety\s+checks?", re.IGNORECASE),
    re.compile(r"platform\s+safety\s+checks?", re.IGNORECASE),
    re.compile(r"finish_reason[^a-z0-9]+(safety|prohibited_content|image_safety|blocklist|spii)", re.IGNORECASE),
    re.compile(r"\bblocked\b.*\b(safety|policy|content|prompt|input)\b", re.IGNORECASE),
    re.compile(r"\b(safety|policy|content|prompt|input)\b.*\bblocked\b", re.IGNORECASE),
    re.compile(r"\binvalid_request_error\b", re.IGNORECASE),
    re.compile(r"\binvalid_argument\b", re.IGNORECASE),
    re.compile(r"(unable|could\s+not)\s+to\s+process\s+(input\s+)?image", re.IGNORECASE),
    re.compile(r"unsupported\s+image", re.IGNORECASE),
    re.compile(r"(payload|request\s+entity)\s+too\s+large", re.IGNORECASE),
    re.compile(r"(敏感内容|违规内容|内容安全|审核未通过|安全拦截|禁止的内容|输入包含不当|触发.*安全)"),
)

_SYSTEM_TAG_RE = re.compile(
    r"<(?:system_reminder|system_notice)>[\s\S]*?</(?:system_reminder|system_notice)>",
    re.IGNORECASE,
)
_QUOTED_BLOCK_RE = re.compile(
    r"<Quoted Message>[\s\S]*?(?:</Quoted Message>|$)",
    re.IGNORECASE,
)
_IMAGE_PATH_TAG_RE = re.compile(
    r"\[Image\s+\d+(?:\s+in\s+quoted\s+message)?\s*:\s*original\s+path\s+[^\]]+\]",
    re.IGNORECASE,
)
_SUMMARY_ACK_TEXTS = {
    "acknowledged.",
    "acknowledged the summary of our previous conversation history.",
}


@dataclass(frozen=True)
class MemoryConfig:
    enabled: bool = True
    private_only: bool = True
    enable_llm_tools: bool = True
    auto_extract_on_compress: bool = True
    auto_extract_every_turns: int = 6
    bg_extract_delay_seconds: float = 1.5
    max_memories_per_user: int = 50
    max_inject_chars: int = 1800
    timezone: str = "Asia/Shanghai"
    rollback_failed_user_context: bool = True
    rollback_failed_mode: str = "all_unanswered_errors"
    group_memory_enabled: bool = True
    group_memory_whitelist: tuple[str, ...] = ()
    group_icl_max_messages: int = 60
    group_history_max_messages: int = 700
    group_auto_distill_every_messages: int = 40
    group_auto_distill_interval_minutes: int = 60
    group_periodic_min_messages: int = 8
    group_enable_llm_tools: bool = True
    max_memories_per_group: int = 60
    max_group_inject_chars: int = 2200
    private_distill_provider_id: str = ""
    group_distill_provider_id: str = ""
    group_ignore_sender_ids: tuple[str, ...] = ()

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None) -> "MemoryConfig":
        data = dict(raw or {})
        enabled = bool(data.get("enabled", True))
        private_only = bool(data.get("private_only", True))
        enable_llm_tools = bool(data.get("enable_llm_tools", True))
        auto_compress = bool(data.get("auto_extract_on_compress", True))
        try:
            every_turns = max(0, min(50, int(data.get("auto_extract_every_turns", 6))))
        except (TypeError, ValueError):
            every_turns = 6
        try:
            bg_delay = max(0.0, min(15.0, float(data.get("bg_extract_delay_seconds", 1.5))))
        except (TypeError, ValueError):
            bg_delay = 1.5
        try:
            max_items = max(5, min(200, int(data.get("max_memories_per_user", 50))))
        except (TypeError, ValueError):
            max_items = 50
        try:
            max_chars = max(300, min(6000, int(data.get("max_inject_chars", 1800))))
        except (TypeError, ValueError):
            max_chars = 1800
        tz_name = str(data.get("timezone") or "Asia/Shanghai").strip() or "Asia/Shanghai"
        try:
            ZoneInfo(tz_name)
        except Exception:
            tz_name = "Asia/Shanghai"
        rollback_enabled = bool(data.get("rollback_failed_user_context", True))
        rollback_mode = str(
            data.get("rollback_failed_mode") or "all_unanswered_errors"
        ).strip()
        if rollback_mode not in VALID_ROLLBACK_MODES:
            rollback_mode = "all_unanswered_errors"

        group_memory_enabled = bool(data.get("group_memory_enabled", True))
        raw_wl = data.get("group_memory_whitelist")
        wl_items: list[str] = []
        if isinstance(raw_wl, (list, tuple, set)):
            for entry in raw_wl:
                norm = normalize_group_target(entry)
                if norm and norm not in wl_items:
                    wl_items.append(norm)
        try:
            group_icl_max = max(5, min(500, int(data.get("group_icl_max_messages", 60))))
        except (TypeError, ValueError):
            group_icl_max = 60
        try:
            group_hist_max = max(50, min(5000, int(data.get("group_history_max_messages", 700))))
        except (TypeError, ValueError):
            group_hist_max = 700
        try:
            group_every_msgs = max(
                0, min(500, int(data.get("group_auto_distill_every_messages", 40)))
            )
        except (TypeError, ValueError):
            group_every_msgs = 40
        try:
            group_interval_min = max(
                0, min(1440, int(data.get("group_auto_distill_interval_minutes", 60)))
            )
        except (TypeError, ValueError):
            group_interval_min = 60
        try:
            group_min_msgs = max(
                1, min(100, int(data.get("group_periodic_min_messages", 8)))
            )
        except (TypeError, ValueError):
            group_min_msgs = 8
        group_enable_tools = bool(data.get("group_enable_llm_tools", True))
        try:
            max_group_items = max(10, min(200, int(data.get("max_memories_per_group", 60))))
        except (TypeError, ValueError):
            max_group_items = 60
        try:
            max_group_chars = max(400, min(8000, int(data.get("max_group_inject_chars", 2200))))
        except (TypeError, ValueError):
            max_group_chars = 2200
        private_distill_provider_id = str(
            data.get("private_distill_provider_id") or ""
        ).strip()
        group_distill_provider_id = str(
            data.get("group_distill_provider_id") or ""
        ).strip()
        raw_ignored = data.get("group_ignore_sender_ids")
        ignored_senders: list[str] = []
        if isinstance(raw_ignored, (list, tuple, set)):
            for entry in raw_ignored:
                s = str(entry).strip()
                if s and s not in ignored_senders:
                    ignored_senders.append(s)

        return cls(
            enabled=enabled,
            private_only=private_only,
            enable_llm_tools=enable_llm_tools,
            auto_extract_on_compress=auto_compress,
            auto_extract_every_turns=every_turns,
            bg_extract_delay_seconds=bg_delay,
            max_memories_per_user=max_items,
            max_inject_chars=max_chars,
            timezone=tz_name,
            rollback_failed_user_context=rollback_enabled,
            rollback_failed_mode=rollback_mode,
            group_memory_enabled=group_memory_enabled,
            group_memory_whitelist=tuple(wl_items),
            group_icl_max_messages=group_icl_max,
            group_history_max_messages=group_hist_max,
            group_auto_distill_every_messages=group_every_msgs,
            group_auto_distill_interval_minutes=group_interval_min,
            group_periodic_min_messages=group_min_msgs,
            group_enable_llm_tools=group_enable_tools,
            max_memories_per_group=max_group_items,
            max_group_inject_chars=max_group_chars,
            private_distill_provider_id=private_distill_provider_id,
            group_distill_provider_id=group_distill_provider_id,
            group_ignore_sender_ids=tuple(ignored_senders),
        )

    def now_str(self) -> str:
        return datetime.now(ZoneInfo(self.timezone)).strftime("%Y-%m-%d %H:%M")

    def now_hhmm(self) -> str:
        return datetime.now(ZoneInfo(self.timezone)).strftime("%H:%M")

    def is_group_whitelisted(self, group_id: str = "", umo: str = "") -> bool:
        if not self.enabled or not self.group_memory_enabled:
            return False
        return matches_group_whitelist(
            self.group_memory_whitelist, group_id=group_id, umo=umo
        )


@dataclass
class MemoryItem:
    id: str
    content: str
    category: str = "一般"
    source: str = "manual"
    created_at: str = ""
    updated_at: str = ""

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "MemoryItem | None":
        content = normalize_content(str(raw.get("content", "")))
        if not content:
            return None
        item_id = str(raw.get("id") or "").strip() or generate_memory_id()
        raw_cat = str(raw.get("category", "一般")).strip()
        category = raw_cat if raw_cat in GROUP_CATEGORIES else normalize_category(raw_cat)
        source = str(raw.get("source") or "manual").strip()
        if source not in ("manual", "auto"):
            source = "manual"
        created_at = str(raw.get("created_at") or "").strip()
        updated_at = str(raw.get("updated_at") or created_at).strip()
        return cls(
            id=item_id,
            content=content,
            category=category,
            source=source,
            created_at=created_at,
            updated_at=updated_at,
        )

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


def generate_memory_id() -> str:
    return f"m_{uuid.uuid4().hex[:6]}"


def normalize_category(category: str | None) -> str:
    cleaned = str(category or "").strip()
    if cleaned in VALID_CATEGORIES:
        return cleaned
    lowered = cleaned.lower()
    if lowered in CATEGORY_ALIASES:
        return CATEGORY_ALIASES[lowered]
    for key, mapped in CATEGORY_ALIASES.items():
        if key in lowered:
            return mapped
    return "一般"


def normalize_content(text: str | None) -> str:
    if not text:
        return ""
    s = str(text).strip()
    s = re.sub(r"^[\-\*•·\s]+", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) > MAX_CONTENT_CHARS:
        s = s[: MAX_CONTENT_CHARS - 1].rstrip() + "…"
    return s


def contains_sensitive_secret(text: str) -> bool:
    for pattern in _SECRET_PATTERNS:
        if pattern.search(text):
            return True
    return False


_PLACEHOLDER_MEMORY_VALUES: frozenset[str] = frozenset(
    {
        "dummy",
        "test",
        "testing",
        "placeholder",
        "sample",
        "example",
        "none",
        "null",
        "nil",
        "na",
        "n/a",
        "todo",
        "tbd",
        "foo",
        "bar",
        "baz",
        "测试",
        "示例",
        "占位",
        "占位符",
        "无",
        "空",
    }
)


def is_placeholder_memory_content(text: str) -> bool:
    """Return True if text is an obvious LLM hallucinated placeholder (e.g. 'dummy', 'test')."""
    cleaned = re.sub(r'[\s\.,!?;:\'"`~_()\[\]{}。，！？；：、“”‘’（）【】]+', "", (text or "").strip().lower())
    if not cleaned:
        return True
    return cleaned in _PLACEHOLDER_MEMORY_VALUES


def is_private_chat(
    group_id: str | None,
    umo: str | None = None,
    message_type: str | None = None,
) -> bool:
    """Return True strictly for non-group conversations."""
    if group_id and str(group_id).strip():
        return False
    if umo and ":GroupMessage:" in str(umo):
        return False
    if message_type and "group" in str(message_type).lower():
        return False
    return True


def resolve_user_key(
    platform_id: str | None,
    sender_id: str | None,
    platform_name: str | None = None,
) -> str:
    sid = str(sender_id or "").strip()
    if not sid:
        return ""
    pid = str(platform_id or platform_name or "default").strip() or "default"
    return f"{pid}:{sid}"


def normalize_group_category(category: str | None) -> str:
    cleaned = str(category or "").strip()
    if cleaned in GROUP_CATEGORIES:
        return cleaned
    lowered = cleaned.lower()
    if lowered in GROUP_CATEGORY_ALIASES:
        return GROUP_CATEGORY_ALIASES[lowered]
    for key, mapped in GROUP_CATEGORY_ALIASES.items():
        if key in lowered:
            return mapped
    return "一般"


def normalize_group_target(raw: Any) -> str:
    """Normalize group ID (e.g. '100000001' / 'g100000001') or full GroupMessage UMO."""
    text = str(raw or "").strip()
    if not text:
        return ""
    if ":" in text:
        parts = text.split(":", 2)
        if len(parts) == 3 and parts[1] == "GroupMessage" and parts[2].strip():
            return f"{parts[0].strip()}:GroupMessage:{parts[2].strip()}"
        return ""
    if len(text) >= 6 and text[0] in ("g", "G") and text[1:].isdigit():
        return text[1:]
    if text.isdigit() and len(text) >= 5:
        return text
    return ""


def extract_group_id_from_target(target: str | None) -> str:
    norm = normalize_group_target(target)
    if not norm:
        return ""
    if ":GroupMessage:" in norm:
        return norm.split(":", 2)[2].strip()
    return norm


def resolve_group_key(group_id: str | None, umo: str | None = None) -> str:
    """Return strictly isolated group memory bucket key (never collides with user keys)."""
    gid = str(group_id or "").strip()
    if not gid and umo and ":GroupMessage:" in str(umo):
        parts = str(umo).split(":", 2)
        if len(parts) == 3:
            gid = parts[2].strip()
    if gid:
        return f"group:{gid}"
    cleaned_umo = str(umo or "").strip()
    if cleaned_umo and ":GroupMessage:" in cleaned_umo:
        return f"group_umo:{cleaned_umo}"
    return ""


def is_group_memory_key(key: str | None) -> bool:
    return str(key or "").startswith(("group:", "group_umo:"))


def matches_group_whitelist(
    whitelist: tuple[str, ...] | list[str],
    *,
    group_id: str = "",
    umo: str = "",
) -> bool:
    if not whitelist:
        return False
    gid = str(group_id or "").strip()
    cleaned_umo = str(umo or "").strip()
    if not gid and ":GroupMessage:" in cleaned_umo:
        gid = cleaned_umo.split(":", 2)[2].strip()
    for entry in whitelist:
        norm = normalize_group_target(entry)
        if not norm:
            continue
        if cleaned_umo and norm == cleaned_umo:
            return True
        if gid and norm == gid:
            return True
        if gid and norm.endswith(f":GroupMessage:{gid}"):
            if not cleaned_umo or norm.startswith(":") or cleaned_umo == norm:
                return True
    return False


def extract_command_arg(message_str: str | None, command_names: tuple[str, ...]) -> str:
    """Extract the full argument string after a slash/plain command, preserving spaces."""
    raw = str(message_str or "").strip()
    if not raw:
        return ""
    body = raw.lstrip("/／!！").strip()
    for name in sorted(command_names, key=len, reverse=True):
        if body.lower().startswith(name.lower()):
            rest = body[len(name) :]
            if not rest or rest[0].isspace() or rest[0] in (":", "："):
                return rest.lstrip(" \t\r\n:：").strip()
    parts = raw.split(maxsplit=1)
    return parts[1].strip() if len(parts) > 1 else ""


def is_content_block_error(error_text: str | None) -> bool:
    """Return True when an LLM error string indicates content safety block or invalid input."""
    text = str(error_text or "").strip()
    if not text:
        return False
    return any(pattern.search(text) for pattern in _CONTENT_BLOCK_ERROR_PATTERNS)


def _message_role_and_content(raw_msg: Any) -> tuple[str, Any]:
    if isinstance(raw_msg, Mapping):
        return str(raw_msg.get("role", "")).strip(), raw_msg.get("content", "")
    return str(getattr(raw_msg, "role", "") or "").strip(), getattr(raw_msg, "content", "")


def _is_turn_continuation(raw_msg: Any) -> bool:
    if isinstance(raw_msg, Mapping):
        return bool(raw_msg.get("_turn_continuation", False))
    return bool(getattr(raw_msg, "_turn_continuation", False))


def _serialize_part_for_fingerprint(part: Any) -> Any:
    if isinstance(part, Mapping):
        return {str(k): v for k, v in part.items()}
    model_dump = getattr(part, "model_dump", None)
    if callable(model_dump):
        try:
            return model_dump(mode="json")
        except Exception:
            try:
                return model_dump()
            except Exception:
                pass
    ptype = str(getattr(part, "type", "") or "").strip()
    if ptype == "text":
        return {"type": "text", "text": str(getattr(part, "text", "") or "")}
    if ptype == "image_url":
        img = getattr(part, "image_url", None)
        url = img.get("url", "") if isinstance(img, Mapping) else getattr(img, "url", "")
        return {"type": "image_url", "url": str(url or "")}
    return repr(part)


def message_fingerprint(raw_msg: Any) -> str:
    """Compute a stable 16-hex fingerprint for matching a turn's user message across copies."""
    role, content = _message_role_and_content(raw_msg)
    if isinstance(content, list):
        norm_content: Any = [_serialize_part_for_fingerprint(p) for p in content]
    else:
        norm_content = str(content or "")
    try:
        serialized = json.dumps(
            {"role": role, "content": norm_content},
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        )
    except Exception:
        serialized = f"{role}:{norm_content!r}"
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()[:16]


def _sanitize_memory_text_part(text: str) -> str:
    """Remove AstrBot internal tags, temp media paths, and third-party quoted chat logs."""
    raw = str(text or "").strip()
    if not raw:
        return ""
    if raw.lower().startswith("<quoted message>"):
        return ""
    cleaned = _QUOTED_BLOCK_RE.sub("", raw)
    cleaned = _SYSTEM_TAG_RE.sub("", cleaned)
    cleaned = _IMAGE_PATH_TAG_RE.sub("", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _message_to_text(raw_msg: Any, *, for_memory: bool = False) -> tuple[str, str]:
    """Return (role, flattened_text) from a Message object or dict."""
    role, content = _message_role_and_content(raw_msg)

    text_parts: list[str] = []
    if isinstance(content, str):
        chunk = (
            _sanitize_memory_text_part(content)
            if (for_memory and role == "user" and not content.lstrip().startswith(ASTRBOT_SUMMARY_PREFIX))
            else content.strip()
        )
        if chunk:
            text_parts.append(chunk)
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, Mapping):
                ptype = str(part.get("type", "")).strip()
                if ptype == "text" and part.get("text"):
                    raw_part = str(part["text"]).strip()
                    chunk = (
                        _sanitize_memory_text_part(raw_part)
                        if (for_memory and role == "user" and not raw_part.startswith(ASTRBOT_SUMMARY_PREFIX))
                        else raw_part
                    )
                    if chunk:
                        text_parts.append(chunk)
                elif ptype == "image_url":
                    text_parts.append("[图片]")
            else:
                ptype = str(getattr(part, "type", "") or "").strip()
                if ptype == "text" and getattr(part, "text", None):
                    raw_part = str(getattr(part, "text")).strip()
                    chunk = (
                        _sanitize_memory_text_part(raw_part)
                        if (for_memory and role == "user" and not raw_part.startswith(ASTRBOT_SUMMARY_PREFIX))
                        else raw_part
                    )
                    if chunk:
                        text_parts.append(chunk)
                elif ptype == "image_url":
                    text_parts.append("[图片]")

    joined = re.sub(r"\s+", " ", " ".join(p for p in text_parts if p)).strip()
    return role, joined


def is_compaction_summary_message(raw_msg: Any) -> bool:
    role, text = _message_to_text(raw_msg, for_memory=False)
    return role == "user" and text.startswith(ASTRBOT_SUMMARY_PREFIX)


def pop_failed_turn_user_messages(
    messages: list[Any],
    *,
    turn_user_id: int | None = None,
    turn_user_fingerprint: str = "",
) -> int:
    """In-place pop trailing unanswered user message(s) from a failed turn.

    Never removes system messages, compaction summaries, assistant/tool messages,
    or earlier completed turns. Returns the number of popped messages.
    """
    if not isinstance(messages, list) or not messages:
        return 0

    tail_role, _ = _message_role_and_content(messages[-1])
    if tail_role != "user" or is_compaction_summary_message(messages[-1]):
        return 0

    removed = 0
    # 1. Remove any steering/continuation user messages appended during the same failed step.
    while messages:
        role, _ = _message_role_and_content(messages[-1])
        if role != "user" or is_compaction_summary_message(messages[-1]):
            break
        if _is_turn_continuation(messages[-1]):
            messages.pop()
            removed += 1
        else:
            break

    if not messages:
        return removed

    tail = messages[-1]
    role, _ = _message_role_and_content(tail)
    if role != "user" or is_compaction_summary_message(tail):
        return removed

    if turn_user_id is not None or turn_user_fingerprint:
        matched = (turn_user_id is not None and id(tail) == turn_user_id) or (
            bool(turn_user_fingerprint)
            and message_fingerprint(tail) == turn_user_fingerprint
        )
        if matched:
            messages.pop()
            removed += 1
        return removed

    # Fallback when on_agent_begin metadata was unavailable: pop only the single trailing user turn.
    messages.pop()
    removed += 1
    return removed


def extract_compression_summary(messages: Any) -> tuple[str, str] | None:
    """Find AstrBot's latest LLMSummaryCompressor summary message and return (summary_text, hash16)."""
    if not isinstance(messages, list):
        return None
    for raw_msg in reversed(messages):
        role, text = _message_to_text(raw_msg)
        if role == "user" and text.startswith(ASTRBOT_SUMMARY_PREFIX):
            summary_body = text[len(ASTRBOT_SUMMARY_PREFIX) :].strip()
            if len(summary_body) >= 12:
                digest = hashlib.sha256(summary_body.encode("utf-8")).hexdigest()[:16]
                return summary_body, digest
    return None


class MemoryStore:
    """Ultra-lightweight JSON-backed per-user memory store with atomic writes."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def _load_state(self) -> tuple[dict[str, list[MemoryItem]], dict[str, dict[str, Any]]]:
        if not self.path.exists():
            return {}, {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            try:
                backup = self.path.with_suffix(".json.corrupt")
                os.replace(self.path, backup)
            except OSError:
                pass
            return {}, {}
        if not isinstance(raw, dict):
            return {}, {}

        users_raw = raw.get("users", raw)
        parsed_users: dict[str, list[MemoryItem]] = {}
        if isinstance(users_raw, dict):
            for user_key, entries in users_raw.items():
                if not isinstance(user_key, str) or not isinstance(entries, list):
                    continue
                items: list[MemoryItem] = []
                for entry in entries:
                    if isinstance(entry, Mapping):
                        item = MemoryItem.from_dict(entry)
                        if item is not None:
                            items.append(item)
                if items:
                    parsed_users[user_key] = items

        meta_raw = raw.get("meta", {})
        parsed_meta: dict[str, dict[str, Any]] = {}
        if isinstance(meta_raw, dict):
            for user_key, m in meta_raw.items():
                if not isinstance(user_key, str) or not isinstance(m, Mapping):
                    continue
                hashes = m.get("processed_summary_hashes", [])
                clean_hashes = [str(h) for h in hashes if isinstance(h, str) and h][-MAX_PROCESSED_HASHES:]
                try:
                    turns = max(0, int(m.get("turns_since_extract", 0)))
                except (TypeError, ValueError):
                    turns = 0
                entry_meta: dict[str, Any] = {
                    "processed_summary_hashes": clean_hashes,
                    "turns_since_extract": turns,
                }
                rolling = str(m.get("rolling_summary") or "").strip()
                if rolling:
                    entry_meta["rolling_summary"] = rolling[:MAX_ROLLING_SUMMARY_CHARS]
                rolling_at = str(m.get("rolling_summary_updated_at") or "").strip()
                if rolling_at:
                    entry_meta["rolling_summary_updated_at"] = rolling_at
                try:
                    last_ts = float(m.get("last_distill_ts", 0.0) or 0.0)
                except (TypeError, ValueError):
                    last_ts = 0.0
                if last_ts > 0:
                    entry_meta["last_distill_ts"] = last_ts
                last_at = str(m.get("last_distill_at") or "").strip()
                if last_at:
                    entry_meta["last_distill_at"] = last_at
                parsed_meta[user_key] = entry_meta
        return parsed_users, parsed_meta

    def _save_state(
        self,
        users: dict[str, list[MemoryItem]],
        meta: dict[str, dict[str, Any]],
    ) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        clean_meta: dict[str, dict[str, Any]] = {}
        for k, v in meta.items():
            hashes = list(v.get("processed_summary_hashes", []))[-MAX_PROCESSED_HASHES:]
            turns = max(0, int(v.get("turns_since_extract", 0) or 0))
            rolling = str(v.get("rolling_summary") or "").strip()[:MAX_ROLLING_SUMMARY_CHARS]
            rolling_at = str(v.get("rolling_summary_updated_at") or "").strip()
            try:
                last_ts = float(v.get("last_distill_ts", 0.0) or 0.0)
            except (TypeError, ValueError):
                last_ts = 0.0
            last_at = str(v.get("last_distill_at") or "").strip()
            if not (hashes or turns > 0 or rolling or last_ts > 0):
                continue
            item_meta: dict[str, Any] = {
                "processed_summary_hashes": hashes,
                "turns_since_extract": turns,
            }
            if rolling:
                item_meta["rolling_summary"] = rolling
            if rolling_at:
                item_meta["rolling_summary_updated_at"] = rolling_at
            if last_ts > 0:
                item_meta["last_distill_ts"] = last_ts
            if last_at:
                item_meta["last_distill_at"] = last_at
            clean_meta[k] = item_meta
        payload: dict[str, Any] = {
            "version": 2,
            "users": {
                user_key: [item.to_dict() for item in items]
                for user_key, items in users.items()
                if items
            },
        }
        if clean_meta:
            payload["meta"] = clean_meta

        tmp_path = self.path.with_suffix(".json.tmp")
        tmp_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, self.path)

    def list_memories(self, user_key: str) -> list[MemoryItem]:
        if not user_key:
            return []
        users, _ = self._load_state()
        return list(users.get(user_key, []))

    def has_processed_summary(self, user_key: str, summary_hash: str) -> bool:
        if not user_key or not summary_hash:
            return False
        _, meta = self._load_state()
        hashes = meta.get(user_key, {}).get("processed_summary_hashes", [])
        return summary_hash in hashes

    def mark_summary_processed(self, user_key: str, summary_hash: str) -> None:
        if not user_key or not summary_hash:
            return
        users, meta = self._load_state()
        entry = meta.setdefault(
            user_key, {"processed_summary_hashes": [], "turns_since_extract": 0}
        )
        hashes = list(entry.get("processed_summary_hashes", []))
        if summary_hash not in hashes:
            hashes.append(summary_hash)
        entry["processed_summary_hashes"] = hashes[-MAX_PROCESSED_HASHES:]
        entry["turns_since_extract"] = 0
        self._save_state(users, meta)

    def bump_turn_counter(self, user_key: str) -> int:
        if not user_key:
            return 0
        users, meta = self._load_state()
        entry = meta.setdefault(
            user_key, {"processed_summary_hashes": [], "turns_since_extract": 0}
        )
        entry["turns_since_extract"] = int(entry.get("turns_since_extract", 0)) + 1
        self._save_state(users, meta)
        return entry["turns_since_extract"]

    def reset_turn_counter(self, user_key: str) -> None:
        if not user_key:
            return
        users, meta = self._load_state()
        if user_key in meta:
            meta[user_key]["turns_since_extract"] = 0
            self._save_state(users, meta)

    @staticmethod
    def _upsert_in_list(
        items: list[MemoryItem],
        content: str,
        *,
        category: str = "一般",
        source: str = "manual",
        replace_id: str = "",
        max_items: int = 50,
        now_str: str = "",
        is_group: bool = False,
    ) -> tuple[str, MemoryItem | None, str]:
        cleaned = normalize_content(content)
        if len(cleaned) < 2:
            return "invalid", None, "记忆内容太短，请提供至少 2 个字的有效信息。"
        if contains_sensitive_secret(cleaned):
            return "invalid", None, "检测到疑似 API Key 或私钥，为保障安全不会写入长期记忆。"
        if source != "manual" and is_placeholder_memory_content(cleaned):
            return "invalid", None, "内容疑似测试或占位符，已忽略保存；如需记录真实信息请提供具体内容。"

        cat = (
            normalize_group_category(category)
            if category in GROUP_CATEGORIES or is_group
            else normalize_category(category)
        )
        src = "manual" if source == "manual" else "auto"
        ts = now_str or datetime.now().strftime("%Y-%m-%d %H:%M")

        target_replace = str(replace_id or "").strip()
        if target_replace:
            for item in items:
                if item.id == target_replace:
                    item.content = cleaned
                    if cat != "一般" or item.category == "一般":
                        item.category = cat
                    if src == "manual":
                        item.source = "manual"
                    item.updated_at = ts
                    return "replaced", item, f"已更新记忆 [{item.id}]：{item.content}"

        norm_new = cleaned.lower()
        for item in items:
            if item.content.lower() == norm_new:
                changed = False
                if cat != "一般" and item.category != cat:
                    item.category = cat
                    changed = True
                if src == "manual" and item.source != "manual":
                    item.source = "manual"
                    changed = True
                item.updated_at = ts
                if changed:
                    return "updated", item, f"已有相同记忆，已更新分类/来源 [{item.id}]：{item.content}"
                return "duplicate", item, f"这条记忆已经记着啦 [{item.id}]：{item.content}"

        evicted_content = ""
        if len(items) >= max_items:
            evict_idx = next(
                (idx for idx, it in enumerate(items) if it.source == "auto"),
                None,
            )
            if evict_idx is None:
                return (
                    "full",
                    None,
                    f"长期记忆已达上限（{max_items} 条且均为手动记忆），请先用 /忘掉 删除旧记忆后再添加。",
                )
            evicted = items.pop(evict_idx)
            evicted_content = evicted.content

        existing_ids = {it.id for it in items}
        new_id = generate_memory_id()
        while new_id in existing_ids:
            new_id = generate_memory_id()

        new_item = MemoryItem(
            id=new_id,
            content=cleaned,
            category=cat,
            source=src,
            created_at=ts,
            updated_at=ts,
        )
        items.append(new_item)
        if evicted_content:
            return (
                "evicted_and_added",
                new_item,
                f"已记住 [{new_item.id}]：{new_item.content}（同时自动清理了最早一条自动记忆）",
            )
        return "added", new_item, f"已记住 [{new_item.id}]：{new_item.content}"

    def upsert_memory(
        self,
        user_key: str,
        content: str,
        *,
        category: str = "一般",
        source: str = "manual",
        replace_id: str = "",
        max_items: int = 50,
        now_str: str = "",
        is_group: bool = False,
    ) -> tuple[str, MemoryItem | None, str]:
        users, meta = self._load_state()
        items = list(users.get(user_key, []))
        status, item, msg = self._upsert_in_list(
            items,
            content,
            category=category,
            source=source,
            replace_id=replace_id,
            max_items=max_items,
            now_str=now_str,
            is_group=is_group or is_group_memory_key(user_key),
        )
        if status in ("added", "updated", "duplicate", "replaced", "evicted_and_added"):
            users[user_key] = items
            self._save_state(users, meta)
        return status, item, msg

    def apply_distill_operations(
        self,
        user_key: str,
        operations: list[dict[str, str]],
        *,
        max_items: int = 50,
        now_str: str = "",
        summary_hash: str = "",
    ) -> dict[str, int]:
        """Atomically apply structured background add/update/delete operations."""
        users, meta = self._load_state()
        items = list(users.get(user_key, []))
        stats = {"added": 0, "updated": 0, "deleted": 0, "skipped": 0}
        ts = now_str or datetime.now().strftime("%Y-%m-%d %H:%M")

        for op in operations:
            action = str(op.get("action") or "add").strip().lower()
            if action == "delete":
                target_id = str(op.get("id") or op.get("replace_id") or "").strip()
                before = len(items)
                if target_id:
                    # Only allow background auto-delete on auto memories or explicit ID match
                    items = [it for it in items if it.id != target_id]
                if len(items) < before:
                    stats["deleted"] += 1
                else:
                    stats["skipped"] += 1
                continue

            replace_id = str(op.get("replace_id") or op.get("id") or "").strip() if action == "update" else ""
            status, _, _ = self._upsert_in_list(
                items,
                str(op.get("content") or ""),
                category=str(op.get("category") or "一般"),
                source="auto",
                replace_id=replace_id,
                max_items=max_items,
                now_str=ts,
                is_group=is_group_memory_key(user_key),
            )
            if status in ("added", "evicted_and_added"):
                stats["added"] += 1
            elif status in ("replaced", "updated"):
                stats["updated"] += 1
            else:
                stats["skipped"] += 1

        users[user_key] = items
        entry = meta.setdefault(
            user_key, {"processed_summary_hashes": [], "turns_since_extract": 0}
        )
        if summary_hash:
            hashes = list(entry.get("processed_summary_hashes", []))
            if summary_hash not in hashes:
                hashes.append(summary_hash)
            entry["processed_summary_hashes"] = hashes[-MAX_PROCESSED_HASHES:]
        entry["turns_since_extract"] = 0
        self._save_state(users, meta)
        return stats

    def delete_memory(
        self,
        user_key: str,
        selector: str,
    ) -> tuple[str, list[tuple[int, MemoryItem]], str]:
        sel = str(selector or "").strip()
        is_group = is_group_memory_key(user_key)
        view_cmd = "/群记忆" if is_group else "/记忆"
        forget_cmd = "/群记忆 忘掉" if is_group else "/忘掉"
        if not sel:
            return "invalid", [], f"请提供要忘掉的编号、ID 或关键词，例如：{forget_cmd} 1 或 {forget_cmd} 拿铁"

        users, meta = self._load_state()
        items = list(users.get(user_key, []))
        if not items:
            return "not_found", [], "当前还没有保存任何长期记忆。"

        for idx, item in enumerate(items):
            if item.id == sel:
                removed = items.pop(idx)
                users[user_key] = items
                self._save_state(users, meta)
                return "deleted", [(idx + 1, removed)], f"已忘掉 #{idx + 1} [{removed.id}]：{removed.content}"

        m = re.fullmatch(r"(?:#|第)?(\d+)(?:条)?", sel)
        if m:
            one_based = int(m.group(1))
            if 1 <= one_based <= len(items):
                removed = items.pop(one_based - 1)
                users[user_key] = items
                self._save_state(users, meta)
                return (
                    "deleted",
                    [(one_based, removed)],
                    f"已忘掉 #{one_based}：{removed.content}",
                )
            return "not_found", [], f"编号 #{one_based} 超出范围（当前共 {len(items)} 条，可用 {view_cmd} 查看）。"

        needle = sel.lower()
        matches: list[tuple[int, MemoryItem]] = [
            (idx + 1, item)
            for idx, item in enumerate(items)
            if needle in item.content.lower() or needle in item.category.lower()
        ]
        if not matches:
            return "not_found", [], f"没有找到包含「{sel}」的长期记忆。"
        if len(matches) == 1:
            one_based, target = matches[0]
            items.pop(one_based - 1)
            users[user_key] = items
            self._save_state(users, meta)
            return "deleted", matches, f"已忘掉 #{one_based}：{target.content}"

        lines = [f"找到 {len(matches)} 条包含「{sel}」的记忆，请用编号精确删除："]
        for one_based, item in matches[:8]:
            lines.append(f"  {one_based}. [{item.category}] {item.content}")
        lines.append(f"示例：{forget_cmd} 编号")
        return "ambiguous", matches, "\n".join(lines)

    def clear_user_memories(self, user_key: str) -> int:
        users, meta = self._load_state()
        items = users.pop(user_key, [])
        had_meta = meta.pop(user_key, None) is not None
        if items or had_meta:
            self._save_state(users, meta)
        return len(items)

    def get_rolling_summary(self, key: str) -> tuple[str, str]:
        if not key:
            return "", ""
        _, meta = self._load_state()
        entry = meta.get(key, {})
        return (
            str(entry.get("rolling_summary") or "").strip(),
            str(entry.get("rolling_summary_updated_at") or "").strip(),
        )

    def get_distill_meta(self, key: str) -> dict[str, Any]:
        if not key:
            return {}
        _, meta = self._load_state()
        return dict(meta.get(key, {}))

    def list_group_keys(self) -> list[str]:
        users, meta = self._load_state()
        keys = {k for k in (*users.keys(), *meta.keys()) if is_group_memory_key(k)}
        return sorted(keys)

    def apply_group_distill_result(
        self,
        group_key: str,
        *,
        ops: list[dict[str, str]],
        compressed_summary: str | None = None,
        max_items: int = 60,
        now_str: str = "",
        now_ts: float = 0.0,
        summary_hash: str = "",
    ) -> dict[str, int]:
        stats = self.apply_distill_operations(
            group_key,
            ops,
            max_items=max_items,
            now_str=now_str,
            summary_hash=summary_hash,
        )
        users, meta = self._load_state()
        entry = meta.setdefault(
            group_key, {"processed_summary_hashes": [], "turns_since_extract": 0}
        )
        entry["turns_since_extract"] = 0
        if now_ts > 0:
            entry["last_distill_ts"] = float(now_ts)
        if now_str:
            entry["last_distill_at"] = now_str
        if compressed_summary is not None:
            cleaned = re.sub(r"\s+", " ", str(compressed_summary)).strip()
            if cleaned and not contains_sensitive_secret(cleaned):
                if len(cleaned) > MAX_ROLLING_SUMMARY_CHARS:
                    cleaned = cleaned[: MAX_ROLLING_SUMMARY_CHARS - 1].rstrip() + "…"
                entry["rolling_summary"] = cleaned
                if now_str:
                    entry["rolling_summary_updated_at"] = now_str
        self._save_state(users, meta)
        return stats


class GroupBufferStore:
    """Atomic JSON persistence for pending ordinary group chat messages."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def _load(self) -> dict[str, dict[str, Any]]:
        if not self.path.exists():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return {}
        if not isinstance(raw, dict):
            return {}
        groups = raw.get("groups", {})
        if not isinstance(groups, dict):
            return {}
        cleaned: dict[str, dict[str, Any]] = {}
        for gid, entry in groups.items():
            if not isinstance(gid, str) or not isinstance(entry, dict):
                continue
            msgs = entry.get("messages", [])
            valid_msgs = [
                {
                    "ts": float(m.get("ts", 0.0) or 0.0),
                    "text": str(m.get("text", "")).strip()[:MAX_AMBIENT_LINE_CHARS],
                }
                for m in msgs
                if isinstance(m, dict) and str(m.get("text", "")).strip()
            ]
            umo = str(entry.get("umo") or "").strip()
            if valid_msgs or umo:
                cleaned[gid] = {"umo": umo, "messages": valid_msgs}
        return cleaned

    def _save(self, groups: dict[str, dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "groups": groups}
        tmp_path = self.path.with_suffix(".json.tmp")
        tmp_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, self.path)

    def append_message(
        self,
        group_id: str,
        text: str,
        *,
        umo: str = "",
        ts: float = 0.0,
        max_pending: int = 240,
    ) -> int:
        gid = str(group_id or "").strip()
        cleaned = re.sub(r"\s+", " ", str(text or "")).strip()
        if not gid or not cleaned:
            return 0
        if len(cleaned) > MAX_AMBIENT_LINE_CHARS:
            cleaned = cleaned[: MAX_AMBIENT_LINE_CHARS - 1].rstrip() + "…"
        groups = self._load()
        entry = groups.setdefault(gid, {"umo": "", "messages": []})
        if umo:
            entry["umo"] = str(umo).strip()
        entry["messages"].append({"ts": float(ts), "text": cleaned})
        if len(entry["messages"]) > max_pending:
            entry["messages"] = entry["messages"][-max_pending:]
        self._save(groups)
        return len(entry["messages"])

    def snapshot_messages(
        self, group_id: str, *, max_items: int = 120
    ) -> tuple[str, list[dict[str, Any]]]:
        gid = str(group_id or "").strip()
        if not gid:
            return "", []
        groups = self._load()
        entry = groups.get(gid)
        if not entry:
            return "", []
        msgs = list(entry.get("messages", []))
        if max_items > 0 and len(msgs) > max_items:
            msgs = msgs[:max_items]
        return str(entry.get("umo") or ""), msgs

    def consume_messages(self, group_id: str, count: int) -> int:
        gid = str(group_id or "").strip()
        if not gid or count <= 0:
            return 0
        groups = self._load()
        entry = groups.get(gid)
        if not entry:
            return 0
        msgs = list(entry.get("messages", []))
        removed = min(len(msgs), count)
        entry["messages"] = msgs[removed:]
        if not entry["messages"] and not entry.get("umo"):
            groups.pop(gid, None)
        self._save(groups)
        return len(entry.get("messages", []))

    def get_pending_count(self, group_id: str) -> int:
        gid = str(group_id or "").strip()
        if not gid:
            return 0
        groups = self._load()
        return len(groups.get(gid, {}).get("messages", []))

    def get_group_umo(self, group_id: str) -> str:
        gid = str(group_id or "").strip()
        if not gid:
            return ""
        groups = self._load()
        return str(groups.get(gid, {}).get("umo") or "")

    def clear_group(self, group_id: str) -> int:
        gid = str(group_id or "").strip()
        if not gid:
            return 0
        groups = self._load()
        entry = groups.pop(gid, None)
        if entry is None:
            return 0
        self._save(groups)
        return len(entry.get("messages", []))


def render_memory_block(
    items: list[MemoryItem],
    *,
    max_chars: int = 1800,
    include_tool_rules: bool = True,
) -> str:
    """Build a compact system-prompt snippet for private-chat LLM turns."""
    sections: list[str] = []

    if items:
        header = (
            f"{MEMORY_PROMPT_MARKER}，仅限当前私聊用户）\n"
            "以下事实来自过往对话或自动沉淀，请在聊天中自然参考，不要生硬提及“根据记忆库”："
        )
        ranked = sorted(
            enumerate(items),
            key=lambda pair: (
                0 if pair[1].source == "manual" else 1,
                -(pair[0]),
            ),
        )
        selected_indices: list[int] = []
        used_chars = len(header)
        for orig_idx, item in ranked:
            line = f"\n- [id:{item.id} | {item.category}] {item.content}"
            if used_chars + len(line) > max_chars and selected_indices:
                continue
            selected_indices.append(orig_idx)
            used_chars += len(line)

        selected_indices.sort()
        body_lines = [header] + [
            f"- [id:{items[i].id} | {items[i].category}] {items[i].content}"
            for i in selected_indices
        ]
        sections.append("\n".join(body_lines))

    if include_tool_rules:
        sections.append(
            f"{MEMORY_RULES_MARKER}\n"
            "- 平时普通聊天无需主动调用记忆工具（系统会在回复后自动后台沉淀长期记忆，避免拖慢对话）。\n"
            "- 仅当用户**明确直接要求**你立刻记住或忘掉某件事时，才调用 `save_long_term_memory` / `delete_long_term_memory`；切勿保存密码或密钥。"
        )

    return "\n\n".join(sections)


def format_memory_list(items: list[MemoryItem], max_cap: int = 50) -> str:
    if not items:
        return (
            "当前还没有保存任何长期记忆。\n"
            "私聊中系统会自动在后台沉淀长期信息，也可以随时用 /记住 手动添加。"
        )
    lines = [f"当前长期记忆（{len(items)}/{max_cap} 条，跨对话自动保留，仅私聊可见）："]
    for idx, item in enumerate(items, 1):
        tag = "手动" if item.source == "manual" else "自动"
        lines.append(f"{idx}. [{item.category}·{tag}] {item.content}")
    lines.append("提示：平时无需手动操作；如需微调可用 /记住 或 /忘掉 编号")
    return "\n".join(lines)


def build_auto_distill_prompt(
    source_text: str,
    existing_items: list[MemoryItem],
    *,
    reason: str = "periodic",
) -> str:
    existing_block = (
        "\n".join(f"- [id:{it.id} | {it.category}] {it.content}" for it in existing_items)
        if existing_items
        else "（暂无）"
    )
    scene_hint = (
        "以下是一段刚刚自动压缩的历史对话摘要及近期对话"
        if reason == "compression"
        else "以下是最近的私聊对话片段"
    )
    return (
        f"{scene_hint}。请提炼关于“用户本人”且**长期稳定、跨对话仍有价值**的记忆更新操作。\n"
        "严格要求：\n"
        "1. 仅关注长期信息：称呼、偏好、习惯、工作学习背景、持续近况、重要人际或长期约定。\n"
        "2. 忽略一次性闲聊、当天琐事、纯情绪发泄、机器人自身回复细节、以及任何密码/密钥/验证码。\n"
        "3. 如果新事实与“已有长期记忆”完全重复，不要输出；如果已有记忆过时或变化，请用 update + 原 id 替换；若某条已有记忆明确失效，可用 delete + 原 id。\n"
        "4. 最多输出 8 条操作；如果没有值得新增或更新的内容，输出空数组 []。\n"
        "5. 只输出合法 JSON 数组，不要输出任何额外解释：\n"
        '[{"action": "add", "category": "偏好", "content": "一句话简洁描述（不超过60字）"}, '
        '{"action": "update", "replace_id": "m_xxxxxx", "category": "近期状态", "content": "更新后的描述"}]\n'
        "category 只能是：基本情况、偏好、近期状态、重要约定、习惯、一般。\n\n"
        f"已有长期记忆：\n{existing_block}\n\n"
        f"内容：\n{source_text}"
    )


def build_extraction_prompt(
    conversation_excerpt: str,
    existing_items: list[MemoryItem],
) -> str:
    return build_auto_distill_prompt(
        conversation_excerpt, existing_items, reason="manual_sync"
    )


def parse_distill_operations(raw_text: str) -> list[dict[str, str]]:
    """Parse structured add/update/delete JSON array from LLM output."""
    text = str(raw_text or "").strip()
    if not text:
        return []
    fence = re.search(r"```(?:json)?\s*(\[[\s\S]*?\])\s*```", text, re.IGNORECASE)
    if fence:
        candidate = fence.group(1)
    else:
        start = text.find("[")
        end = text.rfind("]")
        if start == -1 or end == -1 or end <= start:
            return []
        candidate = text[start : end + 1]
    try:
        parsed = json.loads(candidate)
    except Exception:
        return []
    if not isinstance(parsed, list):
        return []

    ops: list[dict[str, str]] = []
    seen_contents: set[str] = set()
    for entry in parsed:
        if isinstance(entry, str):
            content = normalize_content(entry)
            if len(content) < 2 or contains_sensitive_secret(content):
                continue
            key = content.lower()
            if key in seen_contents:
                continue
            seen_contents.add(key)
            ops.append({"action": "add", "category": "一般", "content": content})
            continue

        if not isinstance(entry, Mapping):
            continue
        action = str(entry.get("action") or "add").strip().lower()
        if action not in ("add", "update", "delete"):
            action = "add"

        if action == "delete":
            target_id = str(entry.get("id") or entry.get("replace_id") or "").strip()
            if target_id:
                ops.append({"action": "delete", "id": target_id})
            continue

        cat = normalize_category(str(entry.get("category", "一般")))
        content = normalize_content(str(entry.get("content", "")))
        if len(content) < 2 or contains_sensitive_secret(content):
            continue
        key = f"{action}:{content.lower()}"
        if key in seen_contents:
            continue
        seen_contents.add(key)
        op: dict[str, str] = {"action": action, "category": cat, "content": content}
        if action == "update":
            rid = str(entry.get("replace_id") or entry.get("id") or "").strip()
            if rid:
                op["replace_id"] = rid
            else:
                op["action"] = "add"
        ops.append(op)
    return ops[:8]


def parse_extracted_memories(raw_text: str) -> list[tuple[str, str]]:
    """Backwards-compatible helper returning [(category, content), ...]."""
    return [
        (op.get("category", "一般"), op.get("content", ""))
        for op in parse_distill_operations(raw_text)
        if op.get("action") in ("add", "update") and op.get("content")
    ]


def extract_dialogue_excerpt(
    history: Any,
    *,
    max_chars: int = 12000,
) -> str:
    """Convert AstrBot conversation history into a clean text excerpt for memory extraction.

    Excludes trailing unanswered user turns (e.g. failed/blocked inputs), third-party
    quoted chat logs, internal system reminders, and summary acknowledgements.
    """
    if isinstance(history, str):
        try:
            history = json.loads(history)
        except Exception:
            return ""
    if not isinstance(history, list):
        return ""

    turns: list[tuple[str, str]] = []
    for raw_msg in history:
        role, raw_joined = _message_to_text(raw_msg, for_memory=False)
        if role not in ("user", "assistant") or not raw_joined:
            continue
        if raw_joined.startswith("[系统：") and "每日早安问好" in raw_joined:
            continue
        if role == "user" and raw_joined.startswith(ASTRBOT_SUMMARY_PREFIX):
            body = raw_joined[len(ASTRBOT_SUMMARY_PREFIX) :].strip()
            if body:
                turns.append(("summary", f"[历史对话摘要]：{body[:2400]}"))
            continue
        if role == "assistant" and raw_joined.strip().lower() in _SUMMARY_ACK_TEXTS:
            continue

        _, joined = _message_to_text(raw_msg, for_memory=True)
        if not joined:
            continue
        if len(joined) > 600:
            joined = joined[:599].rstrip() + "…"
        label = "用户" if role == "user" else "助手"
        turns.append((role, f"{label}：{joined}"))

    # Never feed trailing unanswered user messages (e.g. blocked/failed inputs) into memory extraction.
    while turns and turns[-1][0] == "user":
        turns.pop()

    if not turns:
        return ""

    selected: list[str] = []
    used = 0
    for _, line in reversed(turns):
        add_len = len(line) + (1 if selected else 0)
        if used + add_len > max_chars and selected:
            break
        selected.append(line)
        used += add_len
    selected.reverse()
    return "\n".join(selected)
def render_group_memory_block(
    items: list[MemoryItem],
    *,
    rolling_summary: str = "",
    max_chars: int = 2200,
    include_tool_rules: bool = True,
) -> str:
    """Build a compact system-prompt snippet strictly for an enabled group chat."""
    sections: list[str] = []
    used_chars = 0

    summary_clean = str(rolling_summary or "").strip()
    if summary_clean or items:
        header = (
            f"{GROUP_MEMORY_PROMPT_MARKER}，与私聊个人记忆完全隔离）\n"
            "以下内容仅来自本群过往聊天与定期自动压缩，请在群聊中自然参考并分清发言人，不要生硬提及“根据记忆库”，也切勿混入任何私聊个人隐私："
        )
        body_parts = [header]
        used_chars += len(header)

        if summary_clean:
            summary_block = f"\n### 近期群聊压缩摘要\n{summary_clean}"
            if used_chars + len(summary_block) <= max_chars or not items:
                body_parts.append(summary_block)
                used_chars += len(summary_block)

        if items:
            list_header = "\n### 群长期记忆条目"
            ranked = sorted(
                enumerate(items),
                key=lambda pair: (
                    0 if pair[1].source == "manual" else 1,
                    -(pair[0]),
                ),
            )
            selected_indices: list[int] = []
            used_with_header = used_chars + len(list_header)
            for orig_idx, item in ranked:
                line = f"\n- [id:{item.id} | {item.category}] {item.content}"
                if used_with_header + len(line) > max_chars and selected_indices:
                    continue
                selected_indices.append(orig_idx)
                used_with_header += len(line)

            if selected_indices:
                selected_indices.sort()
                body_parts.append(list_header)
                for i in selected_indices:
                    it = items[i]
                    body_parts.append(f"- [id:{it.id} | {it.category}] {it.content}")

        sections.append("\n".join(body_parts))

    if include_tool_rules:
        sections.append(
            f"{GROUP_MEMORY_RULES_MARKER}\n"
            "- 平时群聊无需主动调用记忆工具（系统会定期在后台自动压缩群聊并提炼群长期记忆）。\n"
            "- 仅当群内成员**明确要求**记住或忘掉某件群内共享事项时，才调用 `save_long_term_memory` / `delete_long_term_memory`（仅写入本群共享桶，绝不涉及私聊记忆）；记录具体成员信息时务必写明昵称，切勿保存密码、密钥或敏感隐私。"
        )

    return "\n\n".join(sections)


def format_group_memory_view(
    group_id: str,
    items: list[MemoryItem],
    *,
    enabled: bool,
    rolling_summary: str = "",
    summary_updated_at: str = "",
    pending_count: int = 0,
    last_distill_at: str = "",
    max_cap: int = 60,
) -> str:
    status_label = "已开启（原生群聊感知/历史 + 独立长期记忆 + 定期自动压缩）" if enabled else "未开启"
    lines = [
        f"群 {group_id} 记忆状态：{status_label}",
        f"• 长期记忆：{len(items)}/{max_cap} 条 | 待整理普通群聊：{pending_count} 条",
    ]
    if last_distill_at:
        lines.append(f"• 上次自动压缩/提炼：{last_distill_at}")
    if rolling_summary:
        ts_part = f"（更新于 {summary_updated_at}）" if summary_updated_at else ""
        lines.append(f"\n【近期群聊压缩摘要{ts_part}】\n{rolling_summary}")
    if items:
        lines.append("\n【群长期记忆条目（仅本群共享）】")
        for idx, item in enumerate(items, 1):
            tag = "手动" if item.source == "manual" else "自动"
            lines.append(f"{idx}. [{item.category}·{tag}] {item.content}")
    else:
        lines.append("\n当前还没有保存任何群长期记忆条目。")
    lines.append("\n管理提示：/群记忆 整理 · /群记忆 记住 <内容> · /群记忆 忘掉 <编号/词> · /群记忆 关闭")
    return "\n".join(lines)


def build_group_distill_prompt(
    source_text: str,
    existing_items: list[MemoryItem],
    *,
    rolling_summary: str = "",
    reason: str = "periodic",
    compact_mode: bool = False,
) -> str:
    existing_block = (
        "\n".join(
            f"- {item.id} [{item.category}]: {item.content}"
            for item in existing_items
        )
        if existing_items
        else "（暂无已有群长期记忆）"
    )
    summary_block = rolling_summary.strip() if rolling_summary else "（暂无已有压缩摘要）"
    reason_map = {
        "ambient_threshold": "以下是一段刚刚累积达标的普通群聊流水",
        "periodic_timer": "以下是本群在定时周期内新产生的普通群聊流水",
        "compression": "以下是本群触发自动对话压缩后的摘要及近期对话",
        "periodic": "以下是本群最近几轮与机器人互动的对话",
        "manual_sync": "以下是管理员手动触发整理的本群近期聊天与对话记录",
    }
    scene_hint = reason_map.get(reason, "以下是本群近期的聊天记录")
    compact_rule = (
        "\n5. **重点压缩**：当前群记忆条目已较多，请积极将主题相近、可合并的旧条目用 update 合并精简，并用 delete 删除已过时或重复的旧条目！"
        if compact_mode
        else ""
    )
    return (
        f"{scene_hint}。你需要同时完成两件事：\n"
        "A. **压缩近期群聊摘要 (`compressed_summary`)**：结合“已有近期压缩摘要”和“本批新群聊内容”，更新为一段 120~280 字的精炼中文摘要，保留近期正在讨论的核心话题、进展、关键人物和待办，淘汰过时水群与寒暄。若本批内容全无实质信息，可沿用或微调原摘要。\n"
        "B. **提炼群长期记忆更新 (`memory_ops`)**：仅提炼对本群**长期有价值、跨天仍有意义**的信息。\n"
        "严格要求：\n"
        "1. 涉及具体群友时，**必须写明是谁（昵称）**，避免张冠李戴；重点关注群友画像/外号/长期偏好、群内共识/习惯、反复出现的群梗文化、持续多日的近期动态、明确的重要约定。\n"
        "2. 忽略一次性水群、复读、刷屏、单句情绪宣泄、机器人自我介绍，以及任何密码/密钥/验证码/手机号/住址等敏感隐私。\n"
        "3. 若与“已有群长期记忆”重复，不要重复输出；若旧记忆变化/可合并，用 update + replace_id 更新；若某条旧记忆明显过时失效，用 delete + id 删除。\n"
        f"4. memory_ops 最多输出 10 条；若无值得更新的长期记忆，memory_ops 输出空数组 []。{compact_rule}\n"
        "6. 只输出一个合法 JSON 对象，不要输出任何额外解释：\n"
        '{"compressed_summary": "精炼的近期群聊动态摘要", '
        '"memory_ops": [{"action": "add", "category": "群友画像", "content": "一句话简洁描述（不超过70字）"}, '
        '{"action": "update", "replace_id": "m_xxxxxx", "category": "近期动态", "content": "更新后的描述"}, '
        '{"action": "delete", "id": "m_yyyyyy"}]}\n'
        "category 只能是：群友画像、群内共识、群梗文化、近期动态、重要约定、一般。\n\n"
        f"已有近期压缩摘要：\n{summary_block}\n\n"
        f"已有群长期记忆：\n{existing_block}\n\n"
        f"本批群聊内容：\n{source_text}"
    )


def parse_group_distill_response(
    raw_text: str,
) -> tuple[str | None, list[dict[str, str]]]:
    """Parse group compression+distillation JSON object (falls back to JSON array)."""
    text = str(raw_text or "").strip()
    if not text:
        return None, []

    fence_obj = re.search(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", text, re.IGNORECASE)
    candidate_obj = fence_obj.group(1) if fence_obj else None
    if candidate_obj is None:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end > start:
            candidate_obj = text[start : end + 1]

    if candidate_obj:
        try:
            parsed = json.loads(candidate_obj)
        except Exception:
            parsed = None
        if isinstance(parsed, dict):
            raw_summary = parsed.get("compressed_summary")
            summary: str | None = None
            if isinstance(raw_summary, str):
                cleaned = re.sub(r"\s+", " ", raw_summary).strip()
                if cleaned and not contains_sensitive_secret(cleaned):
                    summary = cleaned[:MAX_ROLLING_SUMMARY_CHARS]
            raw_ops = parsed.get("memory_ops", [])
            ops = _parse_group_ops_list(raw_ops)
            return summary, ops

    fallback_ops = parse_distill_operations(text)
    for op in fallback_ops:
        if "category" in op:
            op["category"] = normalize_group_category(op["category"])
    return None, fallback_ops


def _parse_group_ops_list(raw_ops: Any) -> list[dict[str, str]]:
    if not isinstance(raw_ops, list):
        return []
    ops: list[dict[str, str]] = []
    seen_contents: set[str] = set()
    for entry in raw_ops:
        if isinstance(entry, str):
            content = normalize_content(entry)
            if len(content) < 2 or contains_sensitive_secret(content):
                continue
            key = content.lower()
            if key in seen_contents:
                continue
            seen_contents.add(key)
            ops.append({"action": "add", "category": "一般", "content": content})
            continue
        if not isinstance(entry, Mapping):
            continue
        action = str(entry.get("action") or "add").strip().lower()
        if action not in ("add", "update", "delete"):
            action = "add"
        if action == "delete":
            target_id = str(entry.get("id") or entry.get("replace_id") or "").strip()
            if target_id:
                ops.append({"action": "delete", "id": target_id})
            continue
        cat = normalize_group_category(str(entry.get("category", "一般")))
        content = normalize_content(str(entry.get("content", "")))
        if len(content) < 2 or contains_sensitive_secret(content):
            continue
        key = f"{action}:{content.lower()}"
        if key in seen_contents:
            continue
        seen_contents.add(key)
        op: dict[str, str] = {"action": action, "category": cat, "content": content}
        if action == "update":
            rid = str(entry.get("replace_id") or entry.get("id") or "").strip()
            if rid:
                op["replace_id"] = rid
            else:
                op["action"] = "add"
        ops.append(op)
    return ops[:10]
