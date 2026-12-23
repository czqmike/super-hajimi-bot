from __future__ import annotations

import logging
import re
from typing import Any, Callable, Iterable

try:
    from .config import GuardConfig
except ImportError:
    from config import GuardConfig

_LOGGER = logging.getLogger("astrbot_plugin_resilience_guard")

_SAFETY_INSTRUCTIONS_RE = re.compile(
    r"\s*<safety_instructions>.*?</safety_instructions>\s*",
    re.DOTALL | re.IGNORECASE,
)
_SAFETY_BLOCK_CAPTURE_RE = re.compile(
    r"(<safety_instructions>)(.*?)(</safety_instructions>)",
    re.DOTALL | re.IGNORECASE,
)
_AVOID_SEXUAL_RE = re.compile(
    r"(-\s*Avoid\s+)sexual\s*,\s*",
    re.IGNORECASE,
)


def extract_sender_id(event: Any) -> str:
    """Safely extract sender ID string from an AstrMessageEvent-like object."""
    if event is None:
        return ""
    getter = getattr(event, "get_sender_id", None)
    if callable(getter):
        try:
            raw = getter()
            if raw is not None:
                return str(raw).strip()
        except Exception:
            pass
    msg_obj = getattr(event, "message_obj", None)
    sender = getattr(msg_obj, "sender", None) if msg_obj is not None else None
    user_id = getattr(sender, "user_id", None) if sender is not None else None
    if user_id is not None:
        return str(user_id).strip()
    return ""


def is_safety_bypass_event(
    event: Any,
    cfg: GuardConfig,
    *,
    admin_ids: Iterable[str] | None = None,
) -> bool:
    """Return True if this event's sender is whitelisted from built-in safety restrictions."""
    if not cfg.enabled or event is None:
        return False

    sender_id = extract_sender_id(event)
    if sender_id and sender_id in cfg.safety_bypass_whitelist:
        return True

    if not cfg.admin_safety_bypass:
        return False

    if getattr(event, "role", None) == "admin":
        return True

    is_admin_fn = getattr(event, "is_admin", None)
    if callable(is_admin_fn):
        try:
            if is_admin_fn():
                return True
        except Exception:
            pass

    if sender_id and admin_ids is not None:
        for aid in admin_ids:
            if str(aid).strip() == sender_id:
                return True

    return False


def strip_safety_instructions(system_prompt: str | None) -> tuple[str, bool]:
    """Remove AstrBot Safe Mode `<safety_instructions>...</safety_instructions>` blocks."""
    if not system_prompt or "<safety_instructions>" not in system_prompt.lower():
        return system_prompt or "", False

    cleaned, count = _SAFETY_INSTRUCTIONS_RE.subn("\n\n", system_prompt)
    if count <= 0:
        return system_prompt, False
    cleaned = cleaned.strip()
    return cleaned, True


def relax_safe_mode_prompt(
    system_prompt: str | None,
    *,
    remove_sexual: bool = True,
) -> tuple[str, bool]:
    """Selectively remove `sexual` from inside `<safety_instructions>` while keeping other rules."""
    if (
        not remove_sexual
        or not system_prompt
        or "<safety_instructions>" not in system_prompt.lower()
    ):
        return system_prompt or "", False

    changed = False

    def _replace_block(match: re.Match[str]) -> str:
        nonlocal changed
        open_tag, body, close_tag = match.group(1), match.group(2), match.group(3)
        new_body, count = _AVOID_SEXUAL_RE.subn(r"\1", body)
        if count > 0:
            changed = True
            return f"{open_tag}{new_body}{close_tag}"
        return match.group(0)

    updated = _SAFETY_BLOCK_CAPTURE_RE.sub(_replace_block, system_prompt)
    return updated, changed


def install_content_safety_bypass_guard(
    stage_cls: Any,
    cfg: GuardConfig,
    *,
    admin_ids_getter: Callable[[], Iterable[str]] | None = None,
) -> None:
    """Idempotently wrap ContentSafetyCheckStage.process to bypass checks for whitelisted admins."""
    if getattr(stage_cls, "_rg_content_safety_installed", False):
        stage_cls._rg_content_safety_cfg = cfg
        stage_cls._rg_content_safety_admin_getter = admin_ids_getter
        return

    orig_process = stage_cls.process
    stage_cls._rg_orig_process = orig_process
    stage_cls._rg_content_safety_cfg = cfg
    stage_cls._rg_content_safety_admin_getter = admin_ids_getter
    stage_cls._rg_content_safety_installed = True

    async def _wrapped_process(
        self: Any,
        event: Any,
        check_text: str | None = None,
    ) -> Any:
        active_cfg: GuardConfig = getattr(stage_cls, "_rg_content_safety_cfg", cfg)
        getter = getattr(stage_cls, "_rg_content_safety_admin_getter", admin_ids_getter)
        if active_cfg.enabled and active_cfg.admin_bypass_content_safety:
            admin_ids: Iterable[str] | None = None
            if callable(getter):
                try:
                    admin_ids = getter()
                except Exception:
                    admin_ids = None
            if is_safety_bypass_event(event, active_cfg, admin_ids=admin_ids):
                _LOGGER.debug(
                    "ResilienceGuard bypassed ContentSafetyCheckStage for whitelisted user (response_check=%s)",
                    check_text is not None,
                )
                return
        async for item in orig_process(self, event, check_text):
            yield item

    stage_cls.process = _wrapped_process


def uninstall_content_safety_bypass_guard(stage_cls: Any) -> None:
    if not getattr(stage_cls, "_rg_content_safety_installed", False):
        return
    stage_cls.process = stage_cls._rg_orig_process
    for attr in (
        "_rg_orig_process",
        "_rg_content_safety_cfg",
        "_rg_content_safety_admin_getter",
        "_rg_content_safety_installed",
    ):
        if hasattr(stage_cls, attr):
            delattr(stage_cls, attr)
