from __future__ import annotations

import asyncio
import json
from pathlib import Path
import time
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import (
    At,
    AtAll,
    File,
    Image,
    Json,
    Plain,
    Record,
    Reply,
    Video,
)
from astrbot.api.provider import LLMResponse, ProviderRequest
from astrbot.api.star import Context, Star
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.star.filter.command import GreedyStr
from astrbot.core.utils.astrbot_path import get_astrbot_data_path

from .native_sync import (
    extract_native_group_history_lines,
    sync_native_group_memory,
)
from .store import (
    GROUP_MEMORY_PROMPT_MARKER,
    GROUP_MEMORY_RULES_MARKER,
    MEMORY_PROMPT_MARKER,
    MEMORY_RULES_MARKER,
    GroupBufferStore,
    MemoryConfig,
    MemoryStore,
    build_auto_distill_prompt,
    build_group_distill_prompt,
    extract_command_arg,
    extract_compression_summary,
    extract_dialogue_excerpt,
    extract_group_id_from_target,
    format_group_memory_view,
    format_memory_list,
    is_compaction_summary_message,
    is_content_block_error,
    is_private_chat,
    message_fingerprint,
    normalize_group_target,
    parse_distill_operations,
    parse_group_distill_response,
    pop_failed_turn_user_messages,
    render_group_memory_block,
    render_memory_block,
    resolve_group_key,
    resolve_user_key,
)

SAVE_TOOL_NAME = "save_long_term_memory"
DELETE_TOOL_NAME = "delete_long_term_memory"

HELP_MENU = (
    "\n\n长期记忆\n"
    "私聊（全自动）：/记忆 查看 · /记住 手动加 · /忘掉 编号或词\n"
    "指定群聊：/群记忆 查看本群 · /群记忆 开启|关闭|整理|列表 [群号]（仅管理员）"
)

PRIVATE_ONLY_NOTICE = "长期记忆仅支持在私聊中使用，群聊中不会读取或保存个人记忆。"
GROUP_USE_GROUP_CMD_NOTICE = (
    "私聊个人记忆与群聊严格隔离；如需查看或管理本群记忆，请使用 /群记忆。"
)
ADMIN_ONLY_NOTICE = "该操作仅限管理员使用。"
PERIODIC_CHECK_INTERVAL_SECONDS = 60.0
DISTILL_FAILURE_BASE_COOLDOWN_SECONDS = 300.0
DISTILL_FAILURE_MAX_COOLDOWN_SECONDS = 1800.0
DISTILL_QUOTA_BASE_COOLDOWN_SECONDS = 900.0
DISTILL_QUOTA_MAX_COOLDOWN_SECONDS = 3600.0
DISTILL_CONTENT_BLOCK_BASE_COOLDOWN_SECONDS = 300.0
DISTILL_CONTENT_BLOCK_MAX_COOLDOWN_SECONDS = 3600.0
GROUP_CONTENT_BLOCK_DROP_AFTER_FAILS = 2

_QUOTA_OR_AUTH_ERROR_MARKERS = (
    "429",
    "resource_exhausted",
    "spending cap",
    "rate limit",
    "quota",
    "no valid api keys",
    "insufficient_quota",
    "401",
    "403",
    "permission_denied",
    "invalid api key",
    "unauthenticated",
)


def classify_distill_error(exc: BaseException) -> str:
    """Classify background distillation errors into 'content_block', 'quota', or 'transient'."""
    parts = [f"{type(exc).__name__}: {exc}"]
    seen: set[int] = {id(exc)}
    cur: BaseException | None = exc
    while cur is not None:
        nxt = getattr(cur, "__cause__", None) or getattr(cur, "__context__", None)
        if nxt is None or id(nxt) in seen:
            break
        seen.add(id(nxt))
        parts.append(f"{type(nxt).__name__}: {nxt}")
        cur = nxt
    haystack = "\n".join(parts)
    lower = haystack.lower()
    if is_content_block_error(haystack):
        return "content_block"
    if any(marker in lower for marker in _QUOTA_OR_AUTH_ERROR_MARKERS):
        return "quota"
    return "transient"


def compute_distill_backoff_seconds(
    consecutive_failures: int, error_kind: str
) -> float:
    """Compute exponential backoff delay (seconds) after consecutive distill failures."""
    step = max(0, int(consecutive_failures) - 1)
    if error_kind == "quota":
        base = DISTILL_QUOTA_BASE_COOLDOWN_SECONDS
        cap = DISTILL_QUOTA_MAX_COOLDOWN_SECONDS
    elif error_kind == "content_block":
        base = DISTILL_CONTENT_BLOCK_BASE_COOLDOWN_SECONDS
        cap = DISTILL_CONTENT_BLOCK_MAX_COOLDOWN_SECONDS
    else:
        base = DISTILL_FAILURE_BASE_COOLDOWN_SECONDS
        cap = DISTILL_FAILURE_MAX_COOLDOWN_SECONDS
    return float(min(cap, base * (2**step)))


def _group_buffer_head_sig(snapshot: list[dict[str, Any]]) -> str:
    if not snapshot:
        return ""
    first = snapshot[0]
    ts = float(first.get("ts", 0.0) or 0.0)
    text = str(first.get("text", "") or "")[:64]
    return f"{ts:.3f}:{text}"


def _strip_memory_tools(req: ProviderRequest) -> None:
    """Remove memory tools from a ProviderRequest toolset (e.g. non-whitelisted groups)."""
    tool_set = getattr(req, "func_tool", None)
    if tool_set is None:
        return
    for name in (SAVE_TOOL_NAME, DELETE_TOOL_NAME):
        for method_name in ("remove_tool", "remove_func"):
            fn = getattr(tool_set, method_name, None)
            if callable(fn):
                try:
                    fn(name)
                except Exception:
                    pass


def _extract_json_card_summary(raw_data: Any) -> str:
    card_data = raw_data
    if isinstance(card_data, str):
        try:
            card_data = json.loads(card_data)
        except Exception:
            return ""
    if isinstance(card_data, dict) and isinstance(card_data.get("data"), str):
        try:
            nested = json.loads(card_data["data"])
            if isinstance(nested, dict):
                card_data = nested
        except Exception:
            pass
    if not isinstance(card_data, dict):
        return ""
    meta = card_data.get("meta")
    if not isinstance(meta, dict):
        return ""
    detail = meta.get("detail_1") or meta.get("news")
    if not isinstance(detail, dict):
        return ""
    parts: list[str] = []
    for key in ("title", "desc"):
        val = detail.get(key)
        if isinstance(val, str) and val.strip():
            parts.append(" ".join(val.split())[:80])
    if not parts:
        return ""
    return f"[分享: {' - '.join(parts)}]"


def format_ambient_group_message(
    event: AstrMessageEvent, hhmm: str = ""
) -> str:
    """Extract a concise, human-readable line for an ordinary group chat message.

    Returns an empty string for commands or non-substantive media-only noise.
    """
    sender_name = ""
    try:
        sender_name = str(event.get_sender_name() or "").strip()
    except Exception:
        sender_name = ""
    if not sender_name:
        msg_obj = getattr(event, "message_obj", None)
        sender_obj = getattr(msg_obj, "sender", None)
        sender_name = str(getattr(sender_obj, "nickname", "") or "").strip()
    if not sender_name:
        try:
            sender_name = str(event.get_sender_id() or "").strip()
        except Exception:
            sender_name = ""
    sender_name = sender_name or "群友"

    parts: list[str] = []
    has_substantive_text = False
    try:
        chain = list(event.get_messages() or [])
    except Exception:
        chain = []

    for comp in chain:
        if isinstance(comp, Plain):
            t = " ".join(str(getattr(comp, "text", "") or "").split())
            if t:
                has_substantive_text = True
                parts.append(t)
        elif isinstance(comp, At):
            name = str(getattr(comp, "name", "") or getattr(comp, "qq", "") or "").strip()
            if name:
                parts.append(f"@{name}")
        elif isinstance(comp, AtAll):
            parts.append("@全体成员")
        elif isinstance(comp, Reply):
            r_sender = str(getattr(comp, "sender_nickname", "") or "").strip()
            r_text = " ".join(str(getattr(comp, "message_str", "") or "").split())
            if r_text:
                has_substantive_text = True
                prefix = f"回复{r_sender}:" if r_sender else "回复:"
                parts.append(f"[{prefix}{r_text[:80]}]")
        elif isinstance(comp, Json):
            summary = _extract_json_card_summary(getattr(comp, "data", None))
            if summary:
                has_substantive_text = True
                parts.append(summary)
        elif isinstance(comp, Image):
            parts.append("[图片]")
        elif isinstance(comp, Video):
            parts.append("[视频]")
        elif isinstance(comp, Record):
            parts.append("[语音]")
        elif isinstance(comp, File):
            fname = str(getattr(comp, "name", "") or "").strip()
            if fname:
                has_substantive_text = True
                parts.append(f"[文件:{fname[:60]}]")
            else:
                parts.append("[文件]")

    if not parts:
        fallback = " ".join(str(getattr(event, "message_str", "") or "").split())
        if fallback:
            has_substantive_text = True
            parts.append(fallback)

    body = " ".join(parts).strip()
    if not body or not has_substantive_text:
        return ""
    if body.startswith("/"):
        return ""
    ts_part = f" {hhmm}" if hhmm else ""
    return f"[{sender_name}{ts_part}]: {body}"


class LongTermMemoryPlugin(Star):
    """Cross-conversation long-term memory: isolated private memory + opt-in per-group native+LTM memory."""

    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.raw_config = config if config is not None else {}
        self.cfg = MemoryConfig.from_mapping(
            dict(self.raw_config) if self.raw_config else {}
        )
        data_dir = (
            Path(get_astrbot_data_path())
            / "plugin_data"
            / "astrbot_plugin_long_term_memory"
        )
        self.store_path = data_dir / "memories.json"
        self.buffer_path = data_dir / "group_buffers.json"
        self.store = MemoryStore(self.store_path)
        self.group_buffers = GroupBufferStore(self.buffer_path)
        self._lock = asyncio.Lock()
        self._sync_lock = asyncio.Lock()
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._inflight_users: set[str] = set()
        self._distill_backoff: dict[str, tuple[float, int, str]] = {}
        self._last_distill_providers: dict[str, str] = {}
        self._last_group_distill_snapshots: dict[str, tuple[str, int]] = {}
        self._group_content_block_heads: dict[str, tuple[str, int]] = {}
        self._periodic_task: asyncio.Task[Any] | None = None
        logger.info(
            "LongTermMemoryPlugin v1.3.1 started: enabled=%s private_only=%s "
            "auto_compress=%s every_turns=%d tools=%s cap=%d rollback=%s(%s) "
            "group_enabled=%s group_whitelist=%d icl_max=%d hist_max=%d "
            "group_every_msgs=%d group_interval_min=%d",
            self.cfg.enabled,
            self.cfg.private_only,
            self.cfg.auto_extract_on_compress,
            self.cfg.auto_extract_every_turns,
            self.cfg.enable_llm_tools,
            self.cfg.max_memories_per_user,
            self.cfg.rollback_failed_user_context,
            self.cfg.rollback_failed_mode,
            self.cfg.group_memory_enabled,
            len(self.cfg.group_memory_whitelist),
            self.cfg.group_icl_max_messages,
            self.cfg.group_history_max_messages,
            self.cfg.group_auto_distill_every_messages,
            self.cfg.group_auto_distill_interval_minutes,
        )

    @filter.on_astrbot_loaded()
    async def on_astrbot_loaded(self) -> None:
        """Sync native AstrBot per-group context/history routing and start periodic distiller."""
        await self._sync_native_routes()
        self._ensure_periodic_loop()

    async def initialize(self) -> None:
        self._ensure_periodic_loop()

    async def terminate(self) -> None:
        tasks = list(self._bg_tasks)
        if self._periodic_task is not None:
            tasks.append(self._periodic_task)
            self._periodic_task = None
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._bg_tasks.clear()
        self._inflight_users.clear()
        self._distill_backoff.clear()
        self._last_distill_providers.clear()
        self._last_group_distill_snapshots.clear()
        self._group_content_block_heads.clear()
        logger.info("LongTermMemoryPlugin stopped cleanly.")

    def _save_plugin_config(self) -> None:
        save_fn = getattr(self.raw_config, "save_config", None)
        if callable(save_fn):
            save_fn()

    def _reload_cfg_from_raw(self) -> None:
        self.cfg = MemoryConfig.from_mapping(
            dict(self.raw_config) if self.raw_config else {}
        )

    async def _sync_native_routes(self) -> dict[str, Any]:
        async with self._sync_lock:
            try:
                return await sync_native_group_memory(self.context, self.cfg)
            except Exception as exc:
                logger.warning(
                    "LongTermMemory native group route sync failed (%s: %s)",
                    type(exc).__name__,
                    exc,
                )
                return {"synced": False, "error": str(exc), "routes": []}

    def _ensure_periodic_loop(self) -> None:
        if self._periodic_task is not None and not self._periodic_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._periodic_task = loop.create_task(
            self._group_periodic_loop(),
            name="hajimi-ltm-group-periodic-loop",
        )

    async def _group_periodic_loop(self) -> None:
        """Periodically compress and distill pending ordinary group chats for whitelisted groups."""
        try:
            while True:
                await asyncio.sleep(PERIODIC_CHECK_INTERVAL_SECONDS)
                try:
                    await self.run_periodic_group_sweep(now_ts=time.time())
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning(
                        "LongTermMemory periodic group sweep error (%s: %s)",
                        type(exc).__name__,
                        exc,
                    )
        except asyncio.CancelledError:
            raise

    async def run_periodic_group_sweep(self, *, now_ts: float | None = None) -> list[str]:
        """Check all whitelisted groups and trigger periodic compression/distillation when due."""
        if (
            not self.cfg.enabled
            or not self.cfg.group_memory_enabled
            or self.cfg.group_auto_distill_interval_minutes <= 0
            or not self.cfg.group_memory_whitelist
        ):
            return []

        now = float(now_ts if now_ts is not None else time.time())
        interval_sec = self.cfg.group_auto_distill_interval_minutes * 60.0
        triggered: list[str] = []

        for entry in self.cfg.group_memory_whitelist:
            group_id = extract_group_id_from_target(entry)
            if not group_id:
                continue
            group_key = resolve_group_key(group_id)
            if not group_key or group_key in self._inflight_users:
                continue
            if self._get_distill_backoff_remaining(group_key, now_ts=now) > 0:
                continue
            pending = self.group_buffers.get_pending_count(group_id)
            if pending < self.cfg.group_periodic_min_messages:
                continue
            meta = self.store.get_distill_meta(group_key)
            last_ts = float(meta.get("last_distill_ts", 0.0) or 0.0)
            if last_ts > 0 and (now - last_ts) < interval_sec:
                continue
            # If never distilled yet, wait until oldest pending message is at least interval_sec old
            # (or pending count already reached threshold earlier).
            if last_ts <= 0:
                _, snap = self.group_buffers.snapshot_messages(group_id, max_items=1)
                oldest_ts = float(snap[0].get("ts", 0.0) or 0.0) if snap else 0.0
                if oldest_ts > 0 and (now - oldest_ts) < interval_sec:
                    continue

            umo = self.group_buffers.get_group_umo(group_id)
            if not umo:
                umo = entry if ":GroupMessage:" in entry else self._infer_group_umo(group_id)
            task = self._spawn_bg_group_distill(
                group_id=group_id,
                umo=umo,
                reason="periodic_timer",
                now_ts=now,
            )
            if task is not None:
                triggered.append(group_id)
        return triggered

    def _infer_group_umo(self, group_id: str) -> str:
        """Infer a group's UMO from saved buffer or configured platform adapters."""
        saved = self.group_buffers.get_group_umo(group_id)
        if saved:
            return saved
        platform_id = "qq-napcat"
        try:
            default_cfg = self.context.get_config()
            platforms = default_cfg.get("platform", []) if isinstance(default_cfg, dict) else []
            for p in platforms:
                if isinstance(p, dict) and p.get("enable", True) and p.get("id"):
                    platform_id = str(p["id"]).strip()
                    break
        except Exception:
            pass
        return f"{platform_id}:GroupMessage:{group_id}"

    def _extract_group_id(self, event: AstrMessageEvent) -> str:
        group_id = ""
        try:
            group_id = str(event.get_group_id() or "").strip()
        except Exception:
            group_id = ""
        if group_id:
            return group_id
        msg_obj = getattr(event, "message_obj", None)
        raw = getattr(msg_obj, "raw_message", None)
        if isinstance(raw, dict):
            gid = raw.get("group_id")
            if gid is not None and str(gid).strip():
                return str(gid).strip()
        umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
        if ":GroupMessage:" in umo:
            parts = umo.split(":", 2)
            if len(parts) == 3 and parts[2].strip():
                return parts[2].strip()
        return ""

    def _is_private_event(self, event: AstrMessageEvent) -> bool:
        group_id = self._extract_group_id(event)
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        msg_type = ""
        try:
            mt = event.get_message_type()
            msg_type = str(getattr(mt, "value", mt) or "")
        except Exception:
            msg_type = ""
        return is_private_chat(group_id, umo=umo, message_type=msg_type)

    def _event_allowed(self, event: AstrMessageEvent) -> bool:
        """Backward-compatible private-chat gate (never lets private memory leak into groups)."""
        if not self.cfg.enabled:
            return False
        if self.cfg.private_only and not self._is_private_event(event):
            return False
        return True

    def _is_group_memory_enabled(self, event: AstrMessageEvent) -> bool:
        if self._is_private_event(event):
            return False
        group_id = self._extract_group_id(event)
        umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
        return self.cfg.is_group_whitelisted(group_id=group_id, umo=umo)

    def _resolve_memory_scope(self, event: AstrMessageEvent) -> tuple[str, str]:
        """Strictly partition memory buckets: private -> user_key, whitelisted group -> group:<gid>."""
        if not self.cfg.enabled:
            return "disabled", ""
        if self._is_private_event(event):
            user_key = self._resolve_event_user_key(event)
            return ("private", user_key) if user_key else ("disabled", "")
        group_id = self._extract_group_id(event)
        umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
        if self.cfg.is_group_whitelisted(group_id=group_id, umo=umo):
            gkey = resolve_group_key(group_id, umo)
            return ("group", gkey) if gkey else ("disabled", "")
        return "disabled", ""

    def _resolve_event_user_key(self, event: AstrMessageEvent) -> str:
        sender_id = ""
        platform_id = ""
        platform_name = ""
        try:
            sender_id = str(event.get_sender_id() or "")
        except Exception:
            sender_id = ""
        try:
            platform_id = str(event.get_platform_id() or "")
        except Exception:
            platform_id = ""
        try:
            platform_name = str(event.get_platform_name() or "")
        except Exception:
            platform_name = ""
        if not sender_id:
            umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
            if umo and ":GroupMessage:" not in umo:
                return f"umo:{umo}"
            return ""
        return resolve_user_key(platform_id, sender_id, platform_name)

    async def _resolve_configured_distill_provider_id(
        self, preferred_ids: tuple[str, ...], umo: str
    ) -> str:
        getter = getattr(self.context, "get_provider_by_id", None)
        for pid in preferred_ids:
            cleaned = (pid or "").strip()
            if not cleaned:
                continue
            if callable(getter):
                try:
                    if getter(cleaned) is not None:
                        return cleaned
                except Exception:
                    pass
            else:
                return cleaned
        if umo:
            try:
                pid = await self.context.get_current_chat_provider_id(umo=umo)
                if pid:
                    return str(pid)
            except Exception:
                pass
        try:
            pid = await self.context.get_current_chat_provider_id(umo=None)
            if pid:
                return str(pid)
        except Exception:
            pass
        return ""

    async def _resolve_group_distill_provider_id(self, umo: str) -> str:
        return await self._resolve_configured_distill_provider_id(
            (self.cfg.group_distill_provider_id, self.cfg.private_distill_provider_id),
            umo,
        )

    async def _resolve_private_distill_provider_id(self, umo: str) -> str:
        return await self._resolve_configured_distill_provider_id(
            (self.cfg.private_distill_provider_id, self.cfg.group_distill_provider_id),
            umo,
        )

    def _get_distill_backoff_remaining(
        self,
        scope_key: str,
        *,
        provider_id: str = "",
        now_ts: float | None = None,
    ) -> float:
        now = float(now_ts if now_ts is not None else time.time())
        keys = [scope_key]
        if provider_id:
            keys.append(f"provider:{provider_id}")
        remaining = 0.0
        for key in keys:
            entry = self._distill_backoff.get(key)
            if entry is None:
                continue
            retry_after = entry[0]
            if retry_after > now:
                remaining = max(remaining, retry_after - now)
        return remaining

    def _record_distill_failure(
        self,
        scope_key: str,
        exc: BaseException,
        *,
        provider_id: str = "",
        now_ts: float | None = None,
    ) -> tuple[float, int, str]:
        now = float(now_ts if now_ts is not None else time.time())
        kind = classify_distill_error(exc)
        prev = self._distill_backoff.get(scope_key)
        failures = (prev[1] + 1) if prev is not None else 1
        cooldown = compute_distill_backoff_seconds(failures, kind)
        self._distill_backoff[scope_key] = (now + cooldown, failures, kind)
        if kind == "quota" and provider_id:
            pkey = f"provider:{provider_id}"
            pprev = self._distill_backoff.get(pkey)
            pfailures = (pprev[1] + 1) if pprev is not None else 1
            pcooldown = compute_distill_backoff_seconds(pfailures, kind)
            self._distill_backoff[pkey] = (now + pcooldown, pfailures, kind)
            cooldown = max(cooldown, pcooldown)
        return cooldown, failures, kind

    def _clear_distill_backoff(
        self,
        scope_key: str,
        *,
        provider_id: str = "",
    ) -> None:
        self._distill_backoff.pop(scope_key, None)
        if provider_id:
            self._distill_backoff.pop(f"provider:{provider_id}", None)

    def _spawn_bg_distill(
        self,
        *,
        user_key: str,
        umo: str,
        source_text: str,
        reason: str,
        summary_hash: str = "",
        now_ts: float | None = None,
    ) -> asyncio.Task[Any] | None:
        if user_key in self._inflight_users:
            return None
        if self._get_distill_backoff_remaining(user_key, now_ts=now_ts) > 0:
            return None
        self._inflight_users.add(user_key)
        task = asyncio.create_task(
            self._bg_distill_memories(
                user_key=user_key,
                umo=umo,
                source_text=source_text,
                reason=reason,
                summary_hash=summary_hash,
            ),
            name=f"hajimi-ltm-{reason}-{user_key}",
        )
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    async def _bg_distill_memories(
        self,
        *,
        user_key: str,
        umo: str,
        source_text: str,
        reason: str,
        summary_hash: str = "",
    ) -> dict[str, int]:
        """Silently distill durable private facts in the background without blocking chat latency."""
        provider_id = ""
        try:
            if self.cfg.bg_extract_delay_seconds > 0:
                await asyncio.sleep(self.cfg.bg_extract_delay_seconds)

            if self.context is None:
                return {"added": 0, "updated": 0, "deleted": 0, "skipped": 0}

            provider_id = await self._resolve_private_distill_provider_id(umo)
            if not provider_id:
                return {"added": 0, "updated": 0, "deleted": 0, "skipped": 0}
            if self._get_distill_backoff_remaining(user_key, provider_id=provider_id) > 0:
                return {"added": 0, "updated": 0, "deleted": 0, "skipped": 0}

            existing_items = self.store.list_memories(user_key)
            prompt = build_auto_distill_prompt(
                source_text, existing_items, reason=reason
            )
            resp = await asyncio.wait_for(
                self.context.llm_generate(
                    chat_provider_id=provider_id,
                    system_prompt="你是一个严谨的个人长期记忆后台整理器，只输出合法 JSON 数组。",
                    prompt=prompt,
                    contexts=[],
                ),
                timeout=45.0,
            )
            raw_text = (
                getattr(resp, "completion_text", None)
                or getattr(resp, "text", None)
                or ""
            )
            ops = parse_distill_operations(str(raw_text))

            async with self._lock:
                stats = self.store.apply_distill_operations(
                    user_key,
                    ops,
                    max_items=self.cfg.max_memories_per_user,
                    now_str=self.cfg.now_str(),
                    summary_hash=summary_hash,
                )
            self._clear_distill_backoff(user_key, provider_id=provider_id)
            logger.info(
                "LongTermMemory bg distill done: user=%s reason=%s added=%d updated=%d deleted=%d skipped=%d",
                user_key,
                reason,
                stats["added"],
                stats["updated"],
                stats["deleted"],
                stats["skipped"],
            )
            return stats
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            cooldown, fails, kind = self._record_distill_failure(
                user_key, exc, provider_id=provider_id
            )
            logger.warning(
                "LongTermMemory bg distill failed (user=%s reason=%s kind=%s fails=%d backoff=%ds %s: %s)",
                user_key,
                reason,
                kind,
                fails,
                int(cooldown),
                type(exc).__name__,
                exc,
            )
            return {"added": 0, "updated": 0, "deleted": 0, "skipped": 0}
        finally:
            self._inflight_users.discard(user_key)

    def _spawn_bg_group_distill(
        self,
        *,
        group_id: str,
        umo: str,
        reason: str,
        extra_source_text: str = "",
        summary_hash: str = "",
        now_ts: float | None = None,
    ) -> asyncio.Task[Any] | None:
        group_key = resolve_group_key(group_id, umo)
        if not group_key or group_key in self._inflight_users:
            return None
        if self._get_distill_backoff_remaining(group_key, now_ts=now_ts) > 0:
            return None
        self._inflight_users.add(group_key)
        task = asyncio.create_task(
            self._bg_distill_group_memories(
                group_id=group_id,
                group_key=group_key,
                umo=umo,
                reason=reason,
                extra_source_text=extra_source_text,
                summary_hash=summary_hash,
            ),
            name=f"hajimi-ltm-group-{reason}-{group_id}",
        )
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    async def _run_group_distill(
        self,
        *,
        group_id: str,
        group_key: str,
        umo: str,
        reason: str,
        extra_source_text: str = "",
        summary_hash: str = "",
        force_compact: bool = False,
        include_native_fallback: bool = False,
        respect_provider_backoff: bool = False,
    ) -> dict[str, Any]:
        if self.context is None:
            return {"ok": False, "error": "no_context"}

        buf_umo, snapshot = self.group_buffers.snapshot_messages(
            group_id, max_items=120
        )
        effective_umo = umo or buf_umo or self._infer_group_umo(group_id)

        source_sections: list[str] = []
        if extra_source_text.strip():
            source_sections.append(extra_source_text.strip())

        if snapshot:
            ambient_text = "\n".join(item["text"] for item in snapshot if item.get("text"))
            if ambient_text:
                source_sections.append(f"【普通群聊流水（{len(snapshot)}条）】\n{ambient_text[:7000]}")
        elif include_native_fallback and effective_umo:
            platform_id = effective_umo.split(":", 1)[0] if ":" in effective_umo else ""
            native_lines = await extract_native_group_history_lines(
                self.context,
                platform_id=platform_id,
                umo=effective_umo,
                limit=80,
            )
            if native_lines:
                source_sections.append(
                    f"【近期群聊历史记录（{len(native_lines)}条）】\n"
                    + "\n".join(native_lines)[:7000]
                )

        existing_items = self.store.list_memories(group_key)
        rolling_summary, _ = self.store.get_rolling_summary(group_key)

        combined_source = "\n\n".join(source_sections).strip()
        if len(combined_source) < 15 and not (force_compact and len(existing_items) >= 2):
            return {"ok": False, "error": "insufficient_content", "consumed": 0}

        if not combined_source:
            combined_source = "（本轮仅执行已有群记忆压缩去重整理，无新增聊天流水）"

        provider_id = await self._resolve_group_distill_provider_id(effective_umo)
        if not provider_id:
            return {"ok": False, "error": "no_provider"}
        self._last_distill_providers[group_key] = provider_id
        self._last_group_distill_snapshots[group_key] = (
            _group_buffer_head_sig(snapshot),
            len(snapshot),
        )
        if (
            respect_provider_backoff
            and self._get_distill_backoff_remaining(group_key, provider_id=provider_id) > 0
        ):
            return {"ok": False, "error": "backoff", "consumed": 0}

        compact_mode = force_compact or (
            len(existing_items) >= int(self.cfg.max_memories_per_group * 0.75)
        )
        prompt = build_group_distill_prompt(
            combined_source,
            existing_items,
            rolling_summary=rolling_summary,
            reason=reason,
            compact_mode=compact_mode,
        )
        resp = await asyncio.wait_for(
            self.context.llm_generate(
                chat_provider_id=provider_id,
                system_prompt="你是一个严谨的群聊聊天压缩与群长期记忆整理器，只输出合法 JSON 对象。",
                prompt=prompt,
                contexts=[],
            ),
            timeout=50.0,
        )
        raw_text = (
            getattr(resp, "completion_text", None)
            or getattr(resp, "text", None)
            or ""
        )
        new_summary, ops = parse_group_distill_response(str(raw_text))

        async with self._lock:
            stats = self.store.apply_group_distill_result(
                group_key,
                ops=ops,
                compressed_summary=new_summary,
                max_items=self.cfg.max_memories_per_group,
                now_str=self.cfg.now_str(),
                now_ts=time.time(),
                summary_hash=summary_hash,
            )
            if snapshot:
                self.group_buffers.consume_messages(group_id, len(snapshot))

        self._clear_distill_backoff(group_key, provider_id=provider_id)
        self._group_content_block_heads.pop(group_key, None)
        total = len(self.store.list_memories(group_key))
        return {
            "ok": True,
            "stats": stats,
            "summary_updated": bool(new_summary),
            "consumed": len(snapshot),
            "total": total,
        }

    async def _bg_distill_group_memories(
        self,
        *,
        group_id: str,
        group_key: str,
        umo: str,
        reason: str,
        extra_source_text: str = "",
        summary_hash: str = "",
    ) -> dict[str, Any]:
        try:
            if self.cfg.bg_extract_delay_seconds > 0 and reason in ("compression", "periodic"):
                await asyncio.sleep(self.cfg.bg_extract_delay_seconds)
            res = await self._run_group_distill(
                group_id=group_id,
                group_key=group_key,
                umo=umo,
                reason=reason,
                extra_source_text=extra_source_text,
                summary_hash=summary_hash,
                respect_provider_backoff=True,
            )
            if res.get("ok"):
                stats = res["stats"]
                logger.info(
                    "LongTermMemory group distill done: group=%s reason=%s consumed=%d "
                    "summary=%s added=%d updated=%d deleted=%d skipped=%d total=%d",
                    group_id,
                    reason,
                    res["consumed"],
                    res["summary_updated"],
                    stats["added"],
                    stats["updated"],
                    stats["deleted"],
                    stats["skipped"],
                    res["total"],
                )
            return res
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            pid = self._last_distill_providers.get(group_key, "")
            cooldown, fails, kind = self._record_distill_failure(
                group_key, exc, provider_id=pid
            )
            dropped_blocked = 0
            if kind == "content_block":
                head_sig, snap_len = self._last_group_distill_snapshots.get(
                    group_key, ("", 0)
                )
                if head_sig and snap_len > 0:
                    prev_head, prev_strikes = self._group_content_block_heads.get(
                        group_key, ("", 0)
                    )
                    strikes = (prev_strikes + 1) if prev_head == head_sig else 1
                    if strikes >= GROUP_CONTENT_BLOCK_DROP_AFTER_FAILS:
                        async with self._lock:
                            _, cur_head = self.group_buffers.snapshot_messages(
                                group_id, max_items=1
                            )
                            if _group_buffer_head_sig(cur_head) == head_sig:
                                drop_n = max(1, min(snap_len, (snap_len + 1) // 2))
                                remaining = self.group_buffers.consume_messages(
                                    group_id, drop_n
                                )
                                dropped_blocked = drop_n
                                logger.warning(
                                    "LongTermMemory dropped %d safety-blocked group buffer message(s) "
                                    "to unblock distillation (group=%s remaining=%d)",
                                    drop_n,
                                    group_id,
                                    remaining,
                                )
                        self._group_content_block_heads.pop(group_key, None)
                        if dropped_blocked > 0:
                            cooldown = DISTILL_CONTENT_BLOCK_BASE_COOLDOWN_SECONDS
                            self._distill_backoff[group_key] = (
                                time.time() + cooldown,
                                1,
                                kind,
                            )
                    else:
                        self._group_content_block_heads[group_key] = (head_sig, strikes)
            logger.warning(
                "LongTermMemory group distill failed (group=%s reason=%s kind=%s fails=%d backoff=%ds dropped=%d %s: %s)",
                group_id,
                reason,
                kind,
                fails,
                int(cooldown),
                dropped_blocked,
                type(exc).__name__,
                exc,
            )
            return {
                "ok": False,
                "error": str(exc),
                "error_kind": kind,
                "backoff_seconds": cooldown,
                "dropped_blocked": dropped_blocked,
            }
        finally:
            self._inflight_users.discard(group_key)

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE, priority=10)
    async def capture_group_ambient_message(self, event: AstrMessageEvent) -> None:
        """Silently capture ordinary group messages ONLY for whitelisted groups."""
        if not self.cfg.enabled or not self.cfg.group_memory_enabled:
            return
        if self._is_private_event(event):
            return
        group_id = self._extract_group_id(event)
        umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
        if not group_id or not self.cfg.is_group_whitelisted(group_id=group_id, umo=umo):
            return

        # Skip bot's own messages or ignored bot IDs
        sender_id = str(getattr(event, "get_sender_id", lambda: "")() or "").strip()
        self_id = str(getattr(event, "get_self_id", lambda: "")() or "").strip()
        if sender_id and self_id and sender_id == self_id:
            return
        if sender_id and sender_id in self.cfg.group_ignore_sender_ids:
            return

        # Skip slash commands so admin/bot commands don't pollute group memory
        if event.get_extra("handlers_parsed_params", {}):
            return
        raw_str = str(getattr(event, "message_str", "") or "").strip()
        if raw_str.startswith("/"):
            return

        line = format_ambient_group_message(event, self.cfg.now_hhmm())
        if not line:
            return

        async with self._lock:
            pending = self.group_buffers.append_message(
                group_id,
                line,
                umo=umo,
                ts=time.time(),
                max_pending=max(120, self.cfg.group_auto_distill_every_messages * 4),
            )

        if (
            self.cfg.group_auto_distill_every_messages > 0
            and pending >= self.cfg.group_auto_distill_every_messages
        ):
            self._spawn_bg_group_distill(
                group_id=group_id,
                umo=umo,
                reason="ambient_threshold",
            )

    @filter.on_llm_request(priority=50)
    async def inject_long_term_memory(
        self, event: AstrMessageEvent, req: ProviderRequest
    ) -> None:
        """Inject strictly isolated private or per-group long-term memory."""
        scope, bucket_key = self._resolve_memory_scope(event)
        if scope == "disabled" or not bucket_key:
            _strip_memory_tools(req)
            return

        existing_prompt = req.system_prompt or ""

        if scope == "private":
            if not self.cfg.enable_llm_tools:
                _strip_memory_tools(req)
            if (
                MEMORY_PROMPT_MARKER in existing_prompt
                or MEMORY_RULES_MARKER in existing_prompt
            ):
                return
            items = self.store.list_memories(bucket_key)
            block = render_memory_block(
                items,
                max_chars=self.cfg.max_inject_chars,
                include_tool_rules=self.cfg.enable_llm_tools,
            )
            if not block:
                return
            req.system_prompt = f"{existing_prompt}\n\n{block}" if existing_prompt else block
            return

        # scope == "group": strictly inject ONLY this group's isolated bucket (NEVER private memory!)
        if not self.cfg.group_enable_llm_tools:
            _strip_memory_tools(req)
        if (
            GROUP_MEMORY_PROMPT_MARKER in existing_prompt
            or GROUP_MEMORY_RULES_MARKER in existing_prompt
        ):
            return
        items = self.store.list_memories(bucket_key)
        rolling_summary, _ = self.store.get_rolling_summary(bucket_key)
        block = render_group_memory_block(
            items,
            rolling_summary=rolling_summary,
            max_chars=self.cfg.max_group_inject_chars,
            include_tool_rules=self.cfg.group_enable_llm_tools,
        )
        if not block:
            return
        req.system_prompt = f"{existing_prompt}\n\n{block}" if existing_prompt else block

    def _schedule_token_usage_reset(self, umo: str) -> asyncio.Task[Any] | None:
        if not umo:
            return None
        task = asyncio.create_task(
            self._bg_reset_token_usage(umo),
            name=f"hajimi-ltm-reset-tokens-{umo}",
        )
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    async def _bg_reset_token_usage(self, umo: str) -> bool:
        """Reset stale pre-compaction token_usage after a turn compacted then failed."""
        try:
            await asyncio.sleep(0.5)
            conv_mgr = getattr(self.context, "conversation_manager", None)
            if conv_mgr is None:
                return False
            cid = await conv_mgr.get_curr_conversation_id(umo)
            if not cid:
                return False
            for attempt in range(2):
                try:
                    await conv_mgr.update_conversation(
                        umo,
                        cid,
                        history=None,
                        token_usage=0,
                    )
                    logger.info(
                        "LongTermMemory reset stale token_usage=0 after compaction+error: umo=%s cid=%s",
                        umo,
                        cid,
                    )
                    return True
                except Exception as exc:
                    if attempt == 0 and "Conflict" in type(exc).__name__:
                        await asyncio.sleep(0.5)
                        continue
                    raise
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "LongTermMemory failed to reset stale token_usage (umo=%s %s: %s)",
                umo,
                type(exc).__name__,
                exc,
            )
            return False
        return False

    @filter.on_agent_begin(priority=100)
    async def capture_turn_baseline(
        self,
        event: AstrMessageEvent,
        run_context: ContextWrapper,
    ) -> None:
        """Record this turn's user message identity before compaction or LLM calls (all chats)."""
        if not self.cfg.enabled or not self.cfg.rollback_failed_user_context:
            return
        messages = getattr(run_context, "messages", None)
        if not isinstance(messages, list) or not messages:
            return
        pre_summary = extract_compression_summary(messages)
        event.set_extra("_ltm_pre_summary_hash", pre_summary[1] if pre_summary else "")
        tail = messages[-1]
        tail_role = (
            tail.get("role", "") if isinstance(tail, dict) else getattr(tail, "role", "")
        )
        if tail_role == "user" and not is_compaction_summary_message(tail):
            event.set_extra("_ltm_turn_user_id", id(tail))
            event.set_extra("_ltm_turn_user_fp", message_fingerprint(tail))
        else:
            event.set_extra("_ltm_turn_user_id", None)
            event.set_extra("_ltm_turn_user_fp", "")

    @filter.on_agent_done(priority=100)
    async def schedule_background_memory_distill(
        self,
        event: AstrMessageEvent,
        run_context: ContextWrapper,
        response: LLMResponse,
    ) -> None:
        """Guard failed turns (all chats) and distill private or whitelisted group memories."""
        end_reason = getattr(run_context, "run_end_reason", None)
        resp_role = getattr(response, "role", None) if response is not None else None
        is_failed = (end_reason == "error") or (
            end_reason is None and resp_role == "err"
        )

        # Phase 1: Failed-turn context rollback guard (applies to BOTH private and group chats).
        if is_failed:
            if self.cfg.enabled and self.cfg.rollback_failed_user_context:
                err_text = str(
                    getattr(run_context, "run_error", "")
                    or (getattr(response, "completion_text", "") if response is not None else "")
                    or ""
                )
                is_block = is_content_block_error(err_text)
                should_rollback = (
                    self.cfg.rollback_failed_mode == "all_unanswered_errors"
                    or is_block
                )
                live_messages = getattr(run_context, "messages", None)
                if should_rollback and isinstance(live_messages, list) and live_messages:
                    turn_user_id = event.get_extra("_ltm_turn_user_id")
                    turn_user_fp = str(event.get_extra("_ltm_turn_user_fp") or "")
                    removed = pop_failed_turn_user_messages(
                        live_messages,
                        turn_user_id=turn_user_id if isinstance(turn_user_id, int) else None,
                        turn_user_fingerprint=turn_user_fp,
                    )
                    if removed > 0:
                        umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
                        logger.info(
                            "LongTermMemory rolled back %d failed user message(s): umo=%s reason=%s mode=%s err=%s",
                            removed,
                            umo or "-",
                            "content_block" if is_block else "provider_error",
                            self.cfg.rollback_failed_mode,
                            err_text[:180],
                        )
                        found = extract_compression_summary(live_messages)
                        pre_hash = str(event.get_extra("_ltm_pre_summary_hash") or "")
                        compacted_this_turn = (
                            found is not None and found[1] != pre_hash
                        )
                        if compacted_this_turn:
                            if umo:
                                self._schedule_token_usage_reset(umo)
                            scope, bucket_key = self._resolve_memory_scope(event)
                            if (
                                scope in ("private", "group")
                                and bucket_key
                                and umo
                                and self.cfg.auto_extract_on_compress
                                and bucket_key not in self._inflight_users
                                and not self.store.has_processed_summary(
                                    bucket_key, found[1]
                                )
                            ):
                                summary_text, summary_hash = found
                                if scope == "private":
                                    self._spawn_bg_distill(
                                        user_key=bucket_key,
                                        umo=umo,
                                        source_text=f"【自动压缩摘要】\n{summary_text}",
                                        reason="compression",
                                        summary_hash=summary_hash,
                                    )
                                else:
                                    gid = self._extract_group_id(event)
                                    if gid:
                                        self._spawn_bg_group_distill(
                                            group_id=gid,
                                            umo=umo,
                                            extra_source_text=f"【自动压缩摘要】\n{summary_text}",
                                            reason="compression",
                                            summary_hash=summary_hash,
                                        )
            return

        # Phase 2: Completed-turn long-term memory distillation (private OR whitelisted group).
        scope, bucket_key = self._resolve_memory_scope(event)
        if scope == "disabled" or not bucket_key:
            return
        if end_reason not in (None, "completed") or resp_role == "err":
            return

        umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
        if not umo or bucket_key in self._inflight_users:
            return

        messages = list(getattr(run_context, "messages", []) or [])
        if not messages:
            return

        # Trigger A: Fresh automatic compression summary detected -> distill in background!
        if self.cfg.auto_extract_on_compress:
            found = extract_compression_summary(messages)
            if found is not None:
                summary_text, summary_hash = found
                if not self.store.has_processed_summary(bucket_key, summary_hash):
                    recent_excerpt = extract_dialogue_excerpt(messages[-10:], max_chars=4000)
                    source_text = f"【自动压缩摘要】\n{summary_text}"
                    if recent_excerpt:
                        source_text = f"{source_text}\n\n【近期原文】\n{recent_excerpt}"
                    if scope == "private":
                        self._spawn_bg_distill(
                            user_key=bucket_key,
                            umo=umo,
                            source_text=source_text,
                            reason="compression",
                            summary_hash=summary_hash,
                        )
                    else:
                        gid = self._extract_group_id(event)
                        if gid:
                            self._spawn_bg_group_distill(
                                group_id=gid,
                                umo=umo,
                                extra_source_text=source_text,
                                reason="compression",
                                summary_hash=summary_hash,
                            )
                    return

        # Trigger B: Periodic silent incremental distillation every N active turns
        if self.cfg.auto_extract_every_turns > 0:
            async with self._lock:
                turns = self.store.bump_turn_counter(bucket_key)
            if turns >= self.cfg.auto_extract_every_turns:
                window = max(8, self.cfg.auto_extract_every_turns * 2 + 2)
                excerpt = extract_dialogue_excerpt(messages[-window:], max_chars=5500)
                if len(excerpt) >= 40:
                    if scope == "private":
                        self._spawn_bg_distill(
                            user_key=bucket_key,
                            umo=umo,
                            source_text=excerpt,
                            reason="periodic",
                        )
                    else:
                        gid = self._extract_group_id(event)
                        if gid:
                            self._spawn_bg_group_distill(
                                group_id=gid,
                                umo=umo,
                                extra_source_text=f"【机器人群聊对话】\n{excerpt}",
                                reason="periodic",
                            )
                else:
                    async with self._lock:
                        self.store.reset_turn_counter(bucket_key)

    @filter.llm_tool(name=SAVE_TOOL_NAME)
    async def save_memory_tool(
        self,
        event: AstrMessageEvent,
        content: str,
        category: str = "一般",
        replace_id: str = "",
    ) -> str:
        """仅在用户明确要求立刻记住某件事时调用，用于即时保存或更新跨对话长期记忆（私聊写入个人记忆，白名单群聊写入群共享记忆，两者严格隔离）。平时聊天无需主动调用。

        Args:
            content(string): 一句话精炼记忆内容，不超过120字（群聊中涉及具体群友时须写明昵称）。
            category(string): 记忆分类。私聊可选：基本情况、偏好、近期状态、重要约定、习惯、一般；群聊可选：群友画像、群内共识、群梗文化、近期动态、重要约定、一般。
            replace_id(string): 可选，若要替换更新某条过时的旧记忆，传入其 id（例如 m_ab12cd），留空则新增。
        """
        scope, bucket_key = self._resolve_memory_scope(event)
        if scope == "disabled" or not bucket_key:
            return PRIVATE_ONLY_NOTICE
        if scope == "private" and not self.cfg.enable_llm_tools:
            return "当前已关闭私聊即时记忆工具。"
        if scope == "group" and not self.cfg.group_enable_llm_tools:
            return "当前已关闭群聊即时记忆工具。"

        is_group = scope == "group"
        max_items = (
            self.cfg.max_memories_per_group if is_group else self.cfg.max_memories_per_user
        )
        async with self._lock:
            status, item, msg = self.store.upsert_memory(
                bucket_key,
                content,
                category=category,
                source="auto",
                replace_id=replace_id,
                max_items=max_items,
                now_str=self.cfg.now_str(),
                is_group=is_group,
            )
        logger.info(
            "LongTermMemory tool save: scope=%s key=%s status=%s id=%s",
            scope,
            bucket_key,
            status,
            item.id if item else "-",
        )
        return msg

    @filter.llm_tool(name=DELETE_TOOL_NAME)
    async def delete_memory_tool(
        self,
        event: AstrMessageEvent,
        keyword_or_id: str,
    ) -> str:
        """仅在用户明确要求忘掉某条信息时调用，删除对应的长期记忆（私聊仅删个人记忆，白名单群仅删群记忆）。

        Args:
            keyword_or_id(string): 要删除的记忆 id（例如 m_ab12cd）、编号或唯一关键词。
        """
        scope, bucket_key = self._resolve_memory_scope(event)
        if scope == "disabled" or not bucket_key:
            return PRIVATE_ONLY_NOTICE
        if scope == "private" and not self.cfg.enable_llm_tools:
            return "当前已关闭私聊即时记忆工具。"
        if scope == "group" and not self.cfg.group_enable_llm_tools:
            return "当前已关闭群聊即时记忆工具。"

        async with self._lock:
            status, _, msg = self.store.delete_memory(bucket_key, keyword_or_id)
        logger.info(
            "LongTermMemory tool delete: scope=%s key=%s status=%s",
            scope,
            bucket_key,
            status,
        )
        return msg

    def _private_cmd_rejection(self, event: AstrMessageEvent) -> str:
        if self._is_group_memory_enabled(event):
            return GROUP_USE_GROUP_CMD_NOTICE
        return PRIVATE_ONLY_NOTICE

    @filter.command("记住", alias={"remember"})
    async def cmd_remember(
        self, event: AstrMessageEvent, content: GreedyStr
    ):
        """手动新增一条跨对话长期记忆（仅私聊）。

        Note: ``content`` intentionally has no default value because AstrBot's
        ``CommandFilter.init_handler_md`` stores the default value instead of
        the ``GreedyStr`` annotation when a default is provided, which would
        silently truncate multi-token arguments at the first space.
        """
        event.should_call_llm(False)
        if not self._event_allowed(event):
            yield event.plain_result(self._private_cmd_rejection(event)).stop_event()
            return
        user_key = self._resolve_event_user_key(event)
        if not user_key:
            yield event.plain_result("未能识别当前用户身份，无法保存记忆。").stop_event()
            return

        text = str(content or "").strip()
        if not text:
            text = extract_command_arg(
                getattr(event, "message_str", ""), ("记住", "remember")
            )
        if not text:
            yield event.plain_result(
                "用法：/记住 要长期记住的内容\n示例：/记住 平时喜欢喝冰美式，不太吃辣"
            ).stop_event()
            return

        async with self._lock:
            _, _, msg = self.store.upsert_memory(
                user_key,
                text,
                category="一般",
                source="manual",
                max_items=self.cfg.max_memories_per_user,
                now_str=self.cfg.now_str(),
            )
        yield event.plain_result(msg).stop_event()

    @filter.command("记忆", alias={"memories", "memory"})
    async def cmd_list_memories(self, event: AstrMessageEvent):
        """查看当前用户的全部跨对话长期记忆（仅私聊）。"""
        event.should_call_llm(False)
        if not self._event_allowed(event):
            yield event.plain_result(self._private_cmd_rejection(event)).stop_event()
            return
        user_key = self._resolve_event_user_key(event)
        if not user_key:
            yield event.plain_result("未能识别当前用户身份，无法读取记忆。").stop_event()
            return

        items = self.store.list_memories(user_key)
        yield event.plain_result(
            format_memory_list(items, max_cap=self.cfg.max_memories_per_user)
        ).stop_event()

    @filter.command("忘掉", alias={"forget"})
    async def cmd_forget(
        self, event: AstrMessageEvent, selector: GreedyStr
    ):
        """按编号、ID 或关键词删除一条长期记忆（仅私聊）。

        Note: ``selector`` intentionally has no default value because AstrBot's
        ``CommandFilter.init_handler_md`` drops ``GreedyStr`` when a default is
        provided.
        """
        event.should_call_llm(False)
        if not self._event_allowed(event):
            yield event.plain_result(self._private_cmd_rejection(event)).stop_event()
            return
        user_key = self._resolve_event_user_key(event)
        if not user_key:
            yield event.plain_result("未能识别当前用户身份，无法操作记忆。").stop_event()
            return

        sel = str(selector or "").strip()
        if not sel:
            sel = extract_command_arg(
                getattr(event, "message_str", ""), ("忘掉", "forget")
            )
        if not sel:
            yield event.plain_result(
                "用法：/忘掉 编号或关键词（先发 /记忆 查看编号；发 /忘掉 全部 可清空）"
            ).stop_event()
            return

        if sel.lower() in ("全部", "清空", "all", "clear"):
            async with self._lock:
                removed = self.store.clear_user_memories(user_key)
            if removed == 0:
                yield event.plain_result("当前本来就没有保存长期记忆。").stop_event()
            else:
                yield event.plain_result(f"已清空全部 {removed} 条长期记忆。").stop_event()
            return

        async with self._lock:
            _, _, msg = self.store.delete_memory(user_key, sel)
        yield event.plain_result(msg).stop_event()

    @filter.command("记忆整理", alias={"memory-sync"})
    async def cmd_sync_memory(self, event: AstrMessageEvent):
        """手动立即从当前私聊对话历史中提炼并更新长期记忆（平时会自动后台整理）。"""
        event.should_call_llm(False)
        if not self._event_allowed(event):
            yield event.plain_result(self._private_cmd_rejection(event)).stop_event()
            return
        user_key = self._resolve_event_user_key(event)
        umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
        if not user_key or not umo:
            yield event.plain_result("未能识别当前私聊会话，无法整理记忆。").stop_event()
            return

        conv_mgr = getattr(self.context, "conversation_manager", None)
        if conv_mgr is None:
            yield event.plain_result("当前会话管理器不可用，稍后再试。").stop_event()
            return

        try:
            cid = await conv_mgr.get_curr_conversation_id(umo)
            if not cid:
                yield event.plain_result("当前没有可整理的对话记录。").stop_event()
                return
            conv = await conv_mgr.get_conversation(umo, cid)
            history = getattr(conv, "history", None) if conv is not None else None
        except Exception as exc:
            logger.warning("LongTermMemory failed to load conversation: %s", exc)
            yield event.plain_result("读取当前对话历史失败，稍后再试。").stop_event()
            return

        excerpt = extract_dialogue_excerpt(history, max_chars=12000)
        if len(excerpt) < 20:
            yield event.plain_result("当前对话内容还太少，暂时没有可提炼的长期记忆。").stop_event()
            return

        existing_items = self.store.list_memories(user_key)
        prompt = build_auto_distill_prompt(excerpt, existing_items, reason="manual_sync")

        try:
            provider_id = await self._resolve_private_distill_provider_id(umo)
            if not provider_id:
                yield event.plain_result("当前没有可用的对话模型，无法整理记忆。").stop_event()
                return
            resp = await asyncio.wait_for(
                self.context.llm_generate(
                    chat_provider_id=provider_id,
                    system_prompt="你是一个严谨的个人长期记忆提炼器，只输出合法 JSON 数组。",
                    prompt=prompt,
                    contexts=[],
                ),
                timeout=45.0,
            )
            raw_text = (
                getattr(resp, "completion_text", None)
                or getattr(resp, "text", None)
                or ""
            )
        except Exception as exc:
            logger.warning(
                "LongTermMemory extraction failed (%s: %s)",
                type(exc).__name__,
                exc,
            )
            yield event.plain_result("提炼长期记忆超时或失败，稍后再试。").stop_event()
            return

        ops = parse_distill_operations(str(raw_text))
        if not ops:
            yield event.plain_result(
                "整理完成：当前对话里没有发现需要新增或更新的长期记忆。"
            ).stop_event()
            return

        async with self._lock:
            stats = self.store.apply_distill_operations(
                user_key,
                ops,
                max_items=self.cfg.max_memories_per_user,
                now_str=self.cfg.now_str(),
            )

        total = len(self.store.list_memories(user_key))
        yield event.plain_result(
            f"记忆整理完成：新增 {stats['added']} 条、更新 {stats['updated']} 条、删除 {stats['deleted']} 条"
            f"（当前共 {total}/{self.cfg.max_memories_per_user} 条，发 /记忆 查看）。"
        ).stop_event()

    @staticmethod
    def _format_group_memory_usage() -> str:
        return (
            "群聊自动记忆用法（原生群聊感知/历史 + 群独立长期记忆 + 定期自动压缩）：\n"
            "• /群记忆 [查看] [群号] — 查看当前群或指定群的压缩摘要与长期记忆\n"
            "• /群记忆 开启 [群号] — 为当前群或指定群开启自动记忆（仅管理员）\n"
            "• /群记忆 关闭 [群号] — 为当前群或指定群关闭自动记忆（仅管理员）\n"
            "• /群记忆 整理 [群号] — 立即压缩并提炼当前群/指定群记忆（仅管理员）\n"
            "• /群记忆 记住 [群号] <内容> — 手动添加群长期记忆（仅管理员）\n"
            "• /群记忆 忘掉 [群号] <编号/词> — 删除群长期记忆（仅管理员）\n"
            "• /群记忆 清空 [群号] — 清空该群全部记忆与摘要（仅管理员）\n"
            "• /群记忆 列表 — 查看全部已开启群聊与状态（仅管理员）"
        )

    def _format_group_overview(self) -> str:
        wl = list(self.cfg.group_memory_whitelist)
        lines = [
            "群聊自动记忆总览",
            f"• 总开关：{'开启' if (self.cfg.enabled and self.cfg.group_memory_enabled) else '关闭'}",
            f"• 原生配置：上下文感知 {self.cfg.group_icl_max_messages} 条 | 历史持久化 {self.cfg.group_history_max_messages} 条",
            f"• 自动压缩策略：满 {self.cfg.group_auto_distill_every_messages} 条普通群聊触发 | 每 {self.cfg.group_auto_distill_interval_minutes} 分钟定时触发（至少 {self.cfg.group_periodic_min_messages} 条新消息）",
        ]
        if wl:
            lines.append("• 已开启群记忆的白名单群聊：")
            for entry in wl:
                gid = extract_group_id_from_target(entry)
                gkey = resolve_group_key(gid, entry if ":GroupMessage:" in entry else "")
                cnt = len(self.store.list_memories(gkey))
                pending = self.group_buffers.get_pending_count(gid)
                meta = self.store.get_distill_meta(gkey)
                last_at = str(meta.get("last_distill_at") or "尚未整理")
                lines.append(
                    f"  - 群 {gid}：记忆 {cnt}/{self.cfg.max_memories_per_group} 条 | 待整理 {pending} 条 | 上次压缩：{last_at}"
                )
        else:
            lines.append("• 已开启群记忆的白名单群聊：无（可用 /群记忆 开启 [群号] 启用）")

        # Also show archived groups with stored memories not currently enabled
        wl_gids = {extract_group_id_from_target(e) for e in wl}
        archived: list[str] = []
        for gkey in self.store.list_group_keys():
            if gkey.startswith("group:"):
                gid = gkey.split(":", 1)[1]
                if gid not in wl_gids:
                    cnt = len(self.store.list_memories(gkey))
                    if cnt > 0:
                        archived.append(f"群 {gid}（{cnt}条）")
        if archived:
            lines.append(f"• 已关闭但留有历史记忆：{'、'.join(archived)}")
        return "\n".join(lines)

    async def _set_group_whitelist_membership(
        self, target_entry: str, *, enable: bool
    ) -> tuple[bool, dict[str, Any]]:
        norm = normalize_group_target(target_entry)
        gid = extract_group_id_from_target(norm)
        if not norm or not gid:
            raise ValueError("无效群号")

        async with self._lock:
            current = [
                normalize_group_target(x)
                for x in (self.raw_config.get("group_memory_whitelist") or [])
                if normalize_group_target(x)
            ]
            # Normalize to pure group_id when numeric so in-group & private commands share the same entry
            canonical_entry = gid if gid.isdigit() else norm
            matched = [
                x for x in current if x == norm or extract_group_id_from_target(x) == gid
            ]
            changed = False
            if enable:
                if not matched:
                    current.append(canonical_entry)
                    changed = True
                self.raw_config["group_memory_enabled"] = True
            else:
                if matched:
                    current = [x for x in current if x not in matched]
                    changed = True
                self.group_buffers.clear_group(gid)

            self.raw_config["group_memory_whitelist"] = current
            self._save_plugin_config()
            self._reload_cfg_from_raw()

        sync_info = await self._sync_native_routes()
        self._ensure_periodic_loop()
        return changed, sync_info

    @filter.command(
        "群记忆",
        alias={"group-memory", "group-memories", "群长期记忆"},
    )
    async def cmd_group_memory(
        self, event: AstrMessageEvent, args: GreedyStr
    ):
        """查看或管理指定群聊的原生感知 + 独立长期记忆 + 定期自动压缩。

        Note: ``args`` intentionally has no default value because AstrBot's
        ``CommandFilter.init_handler_md`` stores the default value instead of
        the ``GreedyStr`` annotation when a default is provided, which would
        silently truncate multi-token subcommands (e.g. ``忘掉 11``).
        """
        event.should_call_llm(False)
        is_admin = bool(getattr(event, "is_admin", lambda: False)())
        current_gid = self._extract_group_id(event)
        current_umo = str(getattr(event, "unified_msg_origin", "") or "").strip()

        raw_args = str(args or "").strip()
        if not raw_args:
            raw_args = extract_command_arg(
                getattr(event, "message_str", ""),
                ("群记忆", "group-memory", "group-memories", "群长期记忆"),
            )

        tokens = raw_args.split() if raw_args else []

        # 1. No args: in group -> show current group view; in private -> show overview + usage
        if not tokens:
            if current_gid:
                gkey = resolve_group_key(current_gid, current_umo)
                enabled = self.cfg.is_group_whitelisted(group_id=current_gid, umo=current_umo)
                items = self.store.list_memories(gkey)
                rolling, rolling_at = self.store.get_rolling_summary(gkey)
                meta = self.store.get_distill_meta(gkey)
                pending = self.group_buffers.get_pending_count(current_gid)
                yield event.plain_result(
                    format_group_memory_view(
                        current_gid,
                        items,
                        enabled=enabled,
                        rolling_summary=rolling,
                        summary_updated_at=rolling_at,
                        pending_count=pending,
                        last_distill_at=str(meta.get("last_distill_at") or ""),
                        max_cap=self.cfg.max_memories_per_group,
                    )
                ).stop_event()
                return
            if not is_admin:
                yield event.plain_result(
                    "请在已开启群记忆的群聊中使用 /群记忆 查看，或由管理员在私聊管理指定群聊。"
                ).stop_event()
                return
            yield event.plain_result(
                f"{self._format_group_overview()}\n\n{self._format_group_memory_usage()}"
            ).stop_event()
            return

        list_actions = ("列表", "list", "ls", "状态", "status", "总览")
        view_actions = ("查看", "view", "show")
        enable_actions = ("开启", "启用", "on", "enable", "open")
        disable_actions = ("关闭", "禁用", "停用", "off", "disable", "close")
        sync_actions = ("整理", "压缩", "sync", "compact", "distill")
        add_actions = ("记住", "添加", "add", "remember")
        delete_actions = ("忘掉", "忘记", "删除", "移除", "forget", "del", "delete", "rm", "remove")
        clear_actions = ("清空", "clear", "reset")
        group_scoped_actions = (
            view_actions
            + enable_actions
            + disable_actions
            + sync_actions
            + add_actions
            + delete_actions
            + clear_actions
        )

        # Support both `/群记忆 <动作> [群号] ...` and `/群记忆 <群号> <动作> ...`
        leading_target = ""
        action = tokens[0].strip().lower()
        rest_tokens = tokens[1:]
        if len(tokens) >= 2:
            maybe_leading = normalize_group_target(tokens[0])
            second_action = tokens[1].strip().lower()
            if maybe_leading and second_action in group_scoped_actions:
                leading_target = maybe_leading
                action = second_action
                rest_tokens = tokens[2:]

        def _cross_group_in_group_notice(other_gid: str) -> str:
            return (
                f"群聊内默认仅操作当前群（{current_gid}），"
                f"如需管理其他群（{other_gid}）请私聊机器人使用 /群记忆。"
            )

        def _resolve_target_for_group_op(
            extra_tokens: list[str],
        ) -> tuple[str, str, str]:
            """Resolve (norm, gid, error_msg) for group-scoped management commands."""
            if current_gid:
                explicit_raw = leading_target or (extra_tokens[0] if extra_tokens else "")
                if explicit_raw:
                    explicit_gid = extract_group_id_from_target(explicit_raw)
                    if explicit_gid and explicit_gid != current_gid:
                        return "", "", _cross_group_in_group_notice(explicit_gid)
                return current_gid, current_gid, ""
            target_raw = leading_target or (extra_tokens[0] if extra_tokens else "")
            norm = normalize_group_target(target_raw)
            return norm, extract_group_id_from_target(norm), ""

        # 2. List all groups (admin only)
        if action in list_actions:
            if not is_admin:
                yield event.plain_result(ADMIN_ONLY_NOTICE).stop_event()
                return
            yield event.plain_result(self._format_group_overview()).stop_event()
            return

        # 3. View specific group (or `/群记忆 <群号>`)
        if action in view_actions or (
            not leading_target and len(tokens) == 1 and normalize_group_target(tokens[0])
        ):
            if current_gid:
                explicit_raw = leading_target or (
                    tokens[0]
                    if len(tokens) == 1 and normalize_group_target(tokens[0])
                    else (rest_tokens[0] if rest_tokens else "")
                )
                if explicit_raw:
                    explicit_gid = extract_group_id_from_target(explicit_raw)
                    if explicit_gid and explicit_gid != current_gid:
                        if not is_admin:
                            yield event.plain_result("仅管理员可跨群查看其他群聊记忆。").stop_event()
                            return
                        yield event.plain_result(_cross_group_in_group_notice(explicit_gid)).stop_event()
                        return
                target_gid = current_gid
            else:
                target_token = leading_target or (
                    tokens[0]
                    if len(tokens) == 1 and normalize_group_target(tokens[0])
                    else (rest_tokens[0] if rest_tokens else "")
                )
                if not target_token:
                    yield event.plain_result("私聊中请指定群号，例如：/群记忆 查看 100000001").stop_event()
                    return
                norm = normalize_group_target(target_token)
                target_gid = extract_group_id_from_target(norm)
                if not target_gid:
                    yield event.plain_result(f"无效的群号：{target_token}").stop_event()
                    return
                if not is_admin:
                    yield event.plain_result("仅管理员可跨群查看其他群聊记忆。").stop_event()
                    return

            gkey = resolve_group_key(target_gid)
            enabled = self.cfg.is_group_whitelisted(group_id=target_gid)
            items = self.store.list_memories(gkey)
            rolling, rolling_at = self.store.get_rolling_summary(gkey)
            meta = self.store.get_distill_meta(gkey)
            pending = self.group_buffers.get_pending_count(target_gid)
            yield event.plain_result(
                format_group_memory_view(
                    target_gid,
                    items,
                    enabled=enabled,
                    rolling_summary=rolling,
                    summary_updated_at=rolling_at,
                    pending_count=pending,
                    last_distill_at=str(meta.get("last_distill_at") or ""),
                    max_cap=self.cfg.max_memories_per_group,
                )
            ).stop_event()
            return

        # All mutating commands below require admin permission
        if not is_admin:
            yield event.plain_result(ADMIN_ONLY_NOTICE).stop_event()
            return

        # 4. Enable / Disable group memory
        if action in enable_actions:
            norm, target_gid, err = _resolve_target_for_group_op(rest_tokens)
            if err:
                yield event.plain_result(err).stop_event()
                return
            if not target_gid:
                yield event.plain_result(
                    "请指定要开启自动记忆的群号，或在目标群内直接发送：/群记忆 开启"
                ).stop_event()
                return
            changed, sync_info = await self._set_group_whitelist_membership(
                norm, enable=True
            )
            native_status = (
                "已同步开启原生群聊感知/历史"
                if sync_info.get("synced")
                else "已写入白名单（原生路由将在下次重载后同步）"
            )
            prefix = "已为" if changed else "该群本就已开启，"
            yield event.plain_result(
                f"{prefix}群 {target_gid} 开启群聊自动记忆：\n"
                f"• {native_status}（近期上下文 {self.cfg.group_icl_max_messages} 条 + 历史检索 {self.cfg.group_history_max_messages} 条）\n"
                f"• 独立群长期记忆桶（group:{target_gid}，与私聊个人记忆 100% 隔离）\n"
                f"• 定期自动压缩并记忆：满 {self.cfg.group_auto_distill_every_messages} 条普通群聊或每 {self.cfg.group_auto_distill_interval_minutes} 分钟（≥{self.cfg.group_periodic_min_messages} 条新消息）后台自动执行"
            ).stop_event()
            return

        if action in disable_actions:
            norm, target_gid, err = _resolve_target_for_group_op(rest_tokens)
            if err:
                yield event.plain_result(err).stop_event()
                return
            if not target_gid:
                yield event.plain_result(
                    "请指定要关闭自动记忆的群号，或在目标群内直接发送：/群记忆 关闭"
                ).stop_event()
                return
            changed, sync_info = await self._set_group_whitelist_membership(
                norm, enable=False
            )
            native_note = (
                "已解除原生群聊感知/历史路由"
                if sync_info.get("synced")
                else "已移出白名单"
            )
            prefix = f"已关闭群 {target_gid} 的自动记忆" if changed else f"群 {target_gid} 本就未开启自动记忆"
            yield event.plain_result(
                f"{prefix}（{native_note}；已保存的历史长期记忆条目仍保留，如需删除请发 /群记忆 清空 {target_gid}）。"
            ).stop_event()
            return

        # 5. Manual group compress & distill (`/群记忆 整理 [群号]`)
        if action in sync_actions:
            norm, target_gid, err = _resolve_target_for_group_op(rest_tokens)
            if err:
                yield event.plain_result(err).stop_event()
                return
            if not target_gid:
                yield event.plain_result(
                    "请指定要整理的群号，或在目标群内直接发送：/群记忆 整理"
                ).stop_event()
                return
            gkey = resolve_group_key(target_gid)
            if gkey in self._inflight_users:
                yield event.plain_result(
                    f"群 {target_gid} 正在后台压缩整理记忆中，请稍后再试。"
                ).stop_event()
                return

            target_umo = (
                current_umo
                if current_gid == target_gid and current_umo
                else (norm if ":GroupMessage:" in norm else self._infer_group_umo(target_gid))
            )

            extra_parts: list[str] = []
            conv_mgr = getattr(self.context, "conversation_manager", None)
            if conv_mgr is not None and target_umo:
                try:
                    cid = await conv_mgr.get_curr_conversation_id(target_umo)
                    if cid:
                        conv = await conv_mgr.get_conversation(target_umo, cid)
                        history = getattr(conv, "history", None) if conv is not None else None
                        excerpt = extract_dialogue_excerpt(history, max_chars=5000)
                        if len(excerpt) >= 20:
                            extra_parts.append(f"【机器人群聊活跃对话】\n{excerpt}")
                except Exception:
                    pass

            self._inflight_users.add(gkey)
            try:
                res = await self._run_group_distill(
                    group_id=target_gid,
                    group_key=gkey,
                    umo=target_umo,
                    reason="manual_sync",
                    extra_source_text="\n\n".join(extra_parts),
                    force_compact=True,
                    include_native_fallback=True,
                )
            except Exception as exc:
                logger.warning("LongTermMemory manual group sync failed: %s", exc)
                yield event.plain_result(f"群 {target_gid} 压缩整理失败，请稍后再试。").stop_event()
                return
            finally:
                self._inflight_users.discard(gkey)

            if not res.get("ok"):
                err = res.get("error")
                if err == "insufficient_content":
                    yield event.plain_result(
                        f"群 {target_gid} 当前可整理的聊天内容太少，暂未触发压缩。"
                    ).stop_event()
                elif err == "no_provider":
                    yield event.plain_result("当前没有可用的对话模型，无法整理群记忆。").stop_event()
                else:
                    yield event.plain_result(f"群 {target_gid} 整理未完成：{err}").stop_event()
                return

            stats = res["stats"]
            summary_note = "已更新近期群聊压缩摘要" if res.get("summary_updated") else "近期摘要保持不变"
            yield event.plain_result(
                f"群 {target_gid} 记忆压缩整理完成（消费待整理消息 {res['consumed']} 条，{summary_note}）：\n"
                f"新增 {stats['added']} 条、更新 {stats['updated']} 条、删除 {stats['deleted']} 条"
                f"（当前共 {res['total']}/{self.cfg.max_memories_per_group} 条，发 /群记忆 查看）。"
            ).stop_event()
            return

        # 6. Manual add group memory (`/群记忆 记住 [群号] <内容>` or `/群记忆 <群号> 记住 <内容>`)
        if action in add_actions:
            content_tokens = list(rest_tokens)
            if current_gid:
                if leading_target:
                    leading_gid = extract_group_id_from_target(leading_target)
                    if leading_gid and leading_gid != current_gid:
                        yield event.plain_result(_cross_group_in_group_notice(leading_gid)).stop_event()
                        return
                target_gid = current_gid
                if (
                    not leading_target
                    and len(content_tokens) >= 2
                    and extract_group_id_from_target(content_tokens[0]) == current_gid
                ):
                    content_tokens = content_tokens[1:]
            elif leading_target:
                target_gid = extract_group_id_from_target(leading_target)
            elif content_tokens and normalize_group_target(content_tokens[0]):
                target_gid = extract_group_id_from_target(content_tokens[0])
                content_tokens = content_tokens[1:]
            else:
                target_gid = ""

            content_text = " ".join(content_tokens).strip()
            if not target_gid:
                yield event.plain_result(
                    "私聊中请指定群号，例如：/群记忆 记住 100000001 每周五晚八点固定开黑"
                ).stop_event()
                return
            if not content_text:
                yield event.plain_result(
                    "用法：/群记忆 记住 [群号] 要记住的群内事项"
                ).stop_event()
                return
            gkey = resolve_group_key(target_gid)
            async with self._lock:
                _, _, msg = self.store.upsert_memory(
                    gkey,
                    content_text,
                    category="一般",
                    source="manual",
                    max_items=self.cfg.max_memories_per_group,
                    now_str=self.cfg.now_str(),
                    is_group=True,
                )
            yield event.plain_result(f"群 {target_gid}：{msg}").stop_event()
            return

        # 7. Manual delete group memory (`/群记忆 忘掉 [群号] <编号/ID/词>` or `/群记忆 <群号> 忘掉 <编号/ID/词>`)
        if action in delete_actions:
            sel_tokens = list(rest_tokens)
            if current_gid:
                if leading_target:
                    leading_gid = extract_group_id_from_target(leading_target)
                    if leading_gid and leading_gid != current_gid:
                        yield event.plain_result(_cross_group_in_group_notice(leading_gid)).stop_event()
                        return
                target_gid = current_gid
                if (
                    not leading_target
                    and len(sel_tokens) >= 2
                    and extract_group_id_from_target(sel_tokens[0]) == current_gid
                ):
                    sel_tokens = sel_tokens[1:]
            elif leading_target:
                target_gid = extract_group_id_from_target(leading_target)
            elif sel_tokens and normalize_group_target(sel_tokens[0]):
                target_gid = extract_group_id_from_target(sel_tokens[0])
                sel_tokens = sel_tokens[1:]
            else:
                target_gid = ""

            sel = " ".join(sel_tokens).strip()
            if not target_gid:
                yield event.plain_result(
                    "私聊中请指定群号，例如：/群记忆 忘掉 100000001 1"
                ).stop_event()
                return
            if not sel:
                yield event.plain_result(
                    "用法：/群记忆 忘掉 [群号] 编号或关键词（先发 /群记忆 查看编号）"
                ).stop_event()
                return
            gkey = resolve_group_key(target_gid)
            async with self._lock:
                _, _, msg = self.store.delete_memory(gkey, sel)
            yield event.plain_result(f"群 {target_gid}：{msg}").stop_event()
            return

        # 8. Clear all memories & buffer for a group (`/群记忆 清空 [群号]`)
        if action in clear_actions:
            _, target_gid, err = _resolve_target_for_group_op(rest_tokens)
            if err:
                yield event.plain_result(err).stop_event()
                return
            if not target_gid:
                yield event.plain_result(
                    "请指定要清空的群号，或在目标群内直接发送：/群记忆 清空"
                ).stop_event()
                return
            gkey = resolve_group_key(target_gid)
            async with self._lock:
                removed_mem = self.store.clear_user_memories(gkey)
                removed_buf = self.group_buffers.clear_group(target_gid)
            yield event.plain_result(
                f"已清空群 {target_gid} 的长期记忆（{removed_mem} 条）、近期压缩摘要及待整理缓冲（{removed_buf} 条）。"
            ).stop_event()
            return

        yield event.plain_result(
            f"未识别的子命令：{tokens[0]}\n\n{self._format_group_memory_usage()}"
        ).stop_event()

    @filter.on_decorating_result()
    async def append_help_menu(self, event: AstrMessageEvent):
        """Append concise long-term memory commands to the built-in help output."""
        handlers = event.get_extra("activated_handlers", [])
        if not any(
            handler.handler_module_path
            == "astrbot.builtin_stars.builtin_commands.main"
            and handler.handler_name == "help"
            for handler in handlers
        ):
            return
        result = event.get_result()
        if result is None or not result.chain:
            return
        if any(
            isinstance(component, Plain) and HELP_MENU in component.text
            for component in result.chain
        ):
            return
        result.chain.append(Plain(text=HELP_MENU))
