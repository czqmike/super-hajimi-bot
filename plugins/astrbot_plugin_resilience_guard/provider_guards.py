from __future__ import annotations

import base64
import contextvars
import json
import logging
import re
from typing import Any

try:
    from .config import GuardConfig
except ImportError:
    from config import GuardConfig

_LOGGER = logging.getLogger("astrbot_plugin_resilience_guard")

_BASE64_CHARS_RE = re.compile(r"^[A-Za-z0-9+/=_-]+$")

_STRIP_SERVER_PARTS_VAR: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "rg_strip_gemini_server_parts",
    default=False,
)
_IN_AGENT_TURN_VAR: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "rg_in_agent_turn",
    default=False,
)
_GEMINI_SAFETY_BYPASS_VAR: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "rg_gemini_safety_bypass",
    default=False,
)
# Tuple of (enable_web_search, enable_x_search, allow_when_no_tools)
_INJECT_XAI_SEARCH_VAR: contextvars.ContextVar[
    tuple[bool, bool, bool] | None
] = contextvars.ContextVar(
    "rg_inject_xai_search",
    default=None,
)

_SERVER_PART_CALL_KEYS = ("tool_call", "executable_code", "function_call")


def set_agent_turn_context(
    *,
    in_agent_turn: bool = True,
    gemini_safety_bypass: bool = False,
) -> tuple[contextvars.Token[bool], contextvars.Token[bool]]:
    """Enter a per-coroutine agent turn scope for xAI search and Gemini safety bypass."""
    t_turn = _IN_AGENT_TURN_VAR.set(bool(in_agent_turn))
    t_bypass = _GEMINI_SAFETY_BYPASS_VAR.set(bool(gemini_safety_bypass))
    return t_turn, t_bypass


def reset_agent_turn_context(
    tokens: tuple[contextvars.Token[bool], contextvars.Token[bool]],
) -> None:
    """Exit a per-coroutine agent turn scope."""
    t_turn, t_bypass = tokens
    _GEMINI_SAFETY_BYPASS_VAR.reset(t_bypass)
    _IN_AGENT_TURN_VAR.reset(t_turn)


def is_valid_gemini_thought_signature(value: Any) -> bool:
    """Return True only when value looks like a genuine base64 Gemini thought signature.

    Rejects foreign provider serialized states such as OpenAI Responses JSON
    (`{"type": "openai_responses_reasoning", ...}`) which Python's non-validating
    `base64.b64decode` can silently turn into corrupted bytes when ASCII-only.
    """
    if not isinstance(value, str):
        return False
    s = value.strip()
    if len(s) < 12:
        return False
    if s[0] in ("{", "[", '"', "<"):
        return False
    if not _BASE64_CHARS_RE.fullmatch(s):
        return False
    normalized = s.replace("-", "+").replace("_", "/")
    rem = len(normalized) % 4
    if rem == 1:
        return False
    if rem:
        normalized += "=" * (4 - rem)
    try:
        decoded = base64.b64decode(normalized, validate=True)
    except Exception:
        return False
    return len(decoded) >= 8


def _server_parts_are_valid(server_parts: Any) -> bool:
    if not isinstance(server_parts, list) or not server_parts:
        return False
    for item in server_parts:
        if not isinstance(item, dict):
            return False
        ts = item.get("thought_signature")
        if ts is not None and not is_valid_gemini_thought_signature(ts):
            return False
        if any(item.get(k) is not None for k in _SERVER_PART_CALL_KEYS):
            if not is_valid_gemini_thought_signature(ts):
                return False
    return True


def sanitize_gemini_payloads(
    payloads: dict[str, Any],
    *,
    strip_server_parts: bool = False,
) -> tuple[dict[str, Any], dict[str, int]]:
    """Return a non-mutating copy of Gemini payloads with invalid/foreign signatures removed."""
    stats = {
        "stripped_think_sigs": 0,
        "stripped_tool_sigs": 0,
        "stripped_server_parts": 0,
    }
    if not isinstance(payloads, dict):
        return payloads, stats
    messages = payloads.get("messages")
    if not isinstance(messages, list):
        return payloads, stats

    changed_any = False
    new_messages: list[Any] = []

    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            new_messages.append(msg)
            continue

        msg_copy: dict[str, Any] | None = None

        content = msg.get("content")
        if isinstance(content, list):
            content_changed = False
            new_content: list[Any] = []
            for part in content:
                if (
                    isinstance(part, dict)
                    and part.get("type") == "think"
                    and part.get("encrypted") is not None
                ):
                    if not is_valid_gemini_thought_signature(part.get("encrypted")):
                        part_copy = dict(part)
                        part_copy["encrypted"] = None
                        new_content.append(part_copy)
                        content_changed = True
                        stats["stripped_think_sigs"] += 1
                        continue
                new_content.append(part)
            if content_changed:
                msg_copy = dict(msg)
                msg_copy["content"] = new_content

        tool_calls = msg.get("tool_calls")
        if isinstance(tool_calls, list):
            tc_changed = False
            new_tcs: list[Any] = []
            for tc in tool_calls:
                if not isinstance(tc, dict):
                    new_tcs.append(tc)
                    continue
                extra = tc.get("extra_content")
                google_extra = extra.get("google") if isinstance(extra, dict) else None
                if not isinstance(google_extra, dict):
                    new_tcs.append(tc)
                    continue

                g_copy = dict(google_extra)
                g_changed = False

                if "thought_signature" in g_copy and g_copy["thought_signature"] is not None:
                    if not is_valid_gemini_thought_signature(g_copy["thought_signature"]):
                        g_copy.pop("thought_signature", None)
                        g_changed = True
                        stats["stripped_tool_sigs"] += 1

                if "server_parts" in g_copy and g_copy["server_parts"]:
                    if strip_server_parts or not _server_parts_are_valid(g_copy["server_parts"]):
                        g_copy.pop("server_parts", None)
                        g_changed = True
                        stats["stripped_server_parts"] += 1

                if g_changed:
                    tc_copy = dict(tc)
                    extra_copy = dict(extra)
                    extra_copy["google"] = g_copy
                    tc_copy["extra_content"] = extra_copy
                    new_tcs.append(tc_copy)
                    tc_changed = True
                else:
                    new_tcs.append(tc)

            if tc_changed:
                if msg_copy is None:
                    msg_copy = dict(msg)
                msg_copy["tool_calls"] = new_tcs

        if msg_copy is not None:
            changed_any = True
            new_messages.append(msg_copy)
        else:
            new_messages.append(msg)

    if not changed_any:
        return payloads, stats

    new_payloads = dict(payloads)
    new_payloads["messages"] = new_messages
    return new_payloads, stats


def is_gemini_signature_400_error(exc: BaseException) -> bool:
    """Detect Gemini 400 thought_signature errors eligible for one-shot stripped retry."""
    text = str(exc)
    lower = text.lower()
    if "400" not in lower and "invalid_argument" not in lower:
        return False
    return (
        "missing a thought_signature" in lower
        or "corrupted thought signature" in lower
        or "invalid_thought_signature" in lower
    )


def build_relaxed_gemini_safety_settings(provider: Any) -> list[Any] | None:
    """Build a per-request BLOCK_NONE safety_settings list matching provider categories."""
    cat_map = getattr(provider, "CATEGORY_MAPPING", None)
    thr_map = getattr(provider, "THRESHOLD_MAPPING", None)
    if not isinstance(cat_map, dict) or not isinstance(thr_map, dict):
        return None
    block_none = thr_map.get("BLOCK_NONE")
    if block_none is None:
        return None

    setting_cls = None
    existing = getattr(provider, "safety_settings", None)
    if isinstance(existing, list) and existing:
        setting_cls = type(existing[0])
    if setting_cls is None:
        try:
            from google.genai import types as genai_types

            setting_cls = genai_types.SafetySetting
        except Exception:
            return None

    relaxed: list[Any] = []
    for harm_category in cat_map.values():
        relaxed.append(setting_cls(category=harm_category, threshold=block_none))
    return relaxed


def apply_relaxed_gemini_safety_config(provider: Any, gen_cfg: Any) -> Any:
    """Return a copy of GenerateContentConfig with BLOCK_NONE safety settings when possible."""
    if gen_cfg is None:
        return gen_cfg
    relaxed = build_relaxed_gemini_safety_settings(provider)
    if not relaxed:
        return gen_cfg
    model_copy = getattr(gen_cfg, "model_copy", None)
    if callable(model_copy):
        try:
            return model_copy(update={"safety_settings": relaxed})
        except Exception:
            pass
    if isinstance(gen_cfg, dict):
        copied = dict(gen_cfg)
        copied["safety_settings"] = relaxed
        return copied
    try:
        gen_cfg.safety_settings = relaxed
    except Exception:
        pass
    return gen_cfg


def install_gemini_guards(gemini_cls: Any, cfg: GuardConfig) -> None:
    """Idempotently wrap ProviderGoogleGenAI conversation, query, and safety config methods."""
    if getattr(gemini_cls, "_rg_gemini_installed", False):
        gemini_cls._rg_gemini_cfg = cfg
        return

    orig_prepare = gemini_cls._prepare_conversation
    orig_query = gemini_cls._query
    orig_query_stream = getattr(gemini_cls, "_query_stream", None)
    orig_prepare_query_config = getattr(gemini_cls, "_prepare_query_config", None)

    gemini_cls._rg_orig_prepare_conversation = orig_prepare
    gemini_cls._rg_orig_query = orig_query
    gemini_cls._rg_orig_query_stream = orig_query_stream
    gemini_cls._rg_orig_prepare_query_config = orig_prepare_query_config
    gemini_cls._rg_gemini_cfg = cfg
    gemini_cls._rg_gemini_installed = True

    async def _wrapped_prepare_conversation(self: Any, payloads: dict[str, Any]) -> Any:
        active_cfg: GuardConfig = getattr(gemini_cls, "_rg_gemini_cfg", cfg)
        if active_cfg.enabled and active_cfg.gemini_signature_guard:
            strip_sp = _STRIP_SERVER_PARTS_VAR.get()
            sanitized, stats = sanitize_gemini_payloads(
                payloads, strip_server_parts=strip_sp
            )
            if any(stats.values()):
                _LOGGER.info(
                    "ResilienceGuard sanitized Gemini payloads: think_sigs=%d tool_sigs=%d server_parts=%d retry_strip=%s",
                    stats["stripped_think_sigs"],
                    stats["stripped_tool_sigs"],
                    stats["stripped_server_parts"],
                    strip_sp,
                )
            payloads = sanitized
        return await orig_prepare(self, payloads)

    async def _wrapped_query(
        self: Any, payloads: dict[str, Any], tools: Any, *args: Any, **kwargs: Any
    ) -> Any:
        active_cfg: GuardConfig = getattr(gemini_cls, "_rg_gemini_cfg", cfg)
        try:
            return await orig_query(self, payloads, tools, *args, **kwargs)
        except Exception as exc:
            if (
                active_cfg.enabled
                and active_cfg.gemini_server_parts_retry
                and not _STRIP_SERVER_PARTS_VAR.get()
                and is_gemini_signature_400_error(exc)
            ):
                _LOGGER.warning(
                    "ResilienceGuard caught Gemini thought_signature 400; retrying once with server_parts stripped: %s",
                    str(exc)[:220],
                )
                token = _STRIP_SERVER_PARTS_VAR.set(True)
                try:
                    return await orig_query(self, payloads, tools, *args, **kwargs)
                finally:
                    _STRIP_SERVER_PARTS_VAR.reset(token)
            raise

    gemini_cls._prepare_conversation = _wrapped_prepare_conversation
    gemini_cls._query = _wrapped_query

    if orig_prepare_query_config is not None:

        async def _wrapped_prepare_query_config(
            self: Any, *args: Any, **kwargs: Any
        ) -> Any:
            gen_cfg = await orig_prepare_query_config(self, *args, **kwargs)
            active_cfg: GuardConfig = getattr(gemini_cls, "_rg_gemini_cfg", cfg)
            if (
                active_cfg.enabled
                and active_cfg.admin_bypass_gemini_safety
                and _GEMINI_SAFETY_BYPASS_VAR.get()
            ):
                gen_cfg = apply_relaxed_gemini_safety_config(self, gen_cfg)
                _LOGGER.debug(
                    "ResilienceGuard applied BLOCK_NONE Gemini safety_settings for whitelisted user"
                )
            return gen_cfg

        gemini_cls._prepare_query_config = _wrapped_prepare_query_config

    if orig_query_stream is not None:

        async def _wrapped_query_stream(
            self: Any, payloads: dict[str, Any], tools: Any, *args: Any, **kwargs: Any
        ) -> Any:
            active_cfg: GuardConfig = getattr(gemini_cls, "_rg_gemini_cfg", cfg)
            yielded_any = False
            try:
                async for item in orig_query_stream(self, payloads, tools, *args, **kwargs):
                    yielded_any = True
                    yield item
                return
            except Exception as exc:
                if (
                    not yielded_any
                    and active_cfg.enabled
                    and active_cfg.gemini_server_parts_retry
                    and not _STRIP_SERVER_PARTS_VAR.get()
                    and is_gemini_signature_400_error(exc)
                ):
                    _LOGGER.warning(
                        "ResilienceGuard caught Gemini stream thought_signature 400; retrying once with server_parts stripped: %s",
                        str(exc)[:220],
                    )
                    token = _STRIP_SERVER_PARTS_VAR.set(True)
                    try:
                        async for item in orig_query_stream(
                            self, payloads, tools, *args, **kwargs
                        ):
                            yield item
                        return
                    finally:
                        _STRIP_SERVER_PARTS_VAR.reset(token)
                raise

        gemini_cls._query_stream = _wrapped_query_stream


def uninstall_gemini_guards(gemini_cls: Any) -> None:
    if not getattr(gemini_cls, "_rg_gemini_installed", False):
        return
    gemini_cls._prepare_conversation = gemini_cls._rg_orig_prepare_conversation
    gemini_cls._query = gemini_cls._rg_orig_query
    if getattr(gemini_cls, "_rg_orig_query_stream", None) is not None:
        gemini_cls._query_stream = gemini_cls._rg_orig_query_stream
    if getattr(gemini_cls, "_rg_orig_prepare_query_config", None) is not None:
        gemini_cls._prepare_query_config = gemini_cls._rg_orig_prepare_query_config
    for attr in (
        "_rg_orig_prepare_conversation",
        "_rg_orig_query",
        "_rg_orig_query_stream",
        "_rg_orig_prepare_query_config",
        "_rg_gemini_cfg",
        "_rg_gemini_installed",
    ):
        if hasattr(gemini_cls, attr):
            delattr(gemini_cls, attr)


def is_xai_responses_provider(provider: Any) -> bool:
    """Return True if this ProviderOpenAIResponses instance targets xAI."""
    cfg = getattr(provider, "provider_config", None) or {}
    if not isinstance(cfg, dict):
        return False
    if str(cfg.get("provider") or "").strip().lower() == "xai":
        return True
    if str(cfg.get("provider_source_id") or "").strip().lower() == "xai":
        return True
    pid = str(cfg.get("id") or "").strip().lower()
    if pid == "xai" or pid.startswith("xai/"):
        return True
    api_base = str(cfg.get("api_base") or "").strip().lower()
    if "api.x.ai" in api_base:
        return True
    return False


def inject_xai_search_tools(
    tools_list: list[Any] | None,
    *,
    enable_web_search: bool = True,
    enable_x_search: bool = True,
) -> list[Any]:
    """Return a new tools list with xAI native search tools appended without duplicates."""
    result = list(tools_list) if isinstance(tools_list, list) else []
    existing_types = {
        item.get("type") for item in result if isinstance(item, dict) and item.get("type")
    }
    if enable_web_search and not ({"web_search", "web_search_preview"} & existing_types):
        result.append({"type": "web_search"})
    if enable_x_search and "x_search" not in existing_types:
        result.append({"type": "x_search"})
    return result


def inject_web_search_tool(tools_list: list[Any]) -> list[Any]:
    """Backward-compatible helper returning a tools list with `{"type": "web_search"}` once."""
    return inject_xai_search_tools(
        tools_list,
        enable_web_search=True,
        enable_x_search=False,
    )


def sanitize_xai_responses_input(
    payloads: dict[str, Any],
    *,
    strip_history_reasoning: bool = True,
    max_reasoning_chars: int = 8000,
) -> tuple[dict[str, Any], dict[str, int]]:
    """Return a non-mutating copy of xAI Responses payloads with bloated reasoning stripped.

    Strips serialized `type=="reasoning"` items belonging to completed historical turns
    (before the latest user message), and also drops any oversized reasoning item in the
    active turn exceeding `max_reasoning_chars`, preventing encrypted search reasoning
    blobs from compounding input token usage across fallback turns.
    """
    stats = {
        "dropped_history_reasoning": 0,
        "dropped_oversized_reasoning": 0,
        "dropped_chars": 0,
    }
    if not isinstance(payloads, dict):
        return payloads, stats
    items = payloads.get("input")
    if not isinstance(items, list) or not items:
        return payloads, stats
    if not strip_history_reasoning and max_reasoning_chars <= 0:
        return payloads, stats

    last_user_idx = -1
    for idx, item in enumerate(items):
        if (
            isinstance(item, dict)
            and item.get("type") == "message"
            and item.get("role") == "user"
        ):
            last_user_idx = idx

    new_items: list[Any] = []
    changed = False
    for idx, item in enumerate(items):
        if isinstance(item, dict) and item.get("type") == "reasoning":
            try:
                item_chars = len(json.dumps(item, ensure_ascii=False, default=str))
            except Exception:
                item_chars = len(repr(item))
            is_historical = last_user_idx == -1 or idx < last_user_idx
            if strip_history_reasoning and is_historical:
                changed = True
                stats["dropped_history_reasoning"] += 1
                stats["dropped_chars"] += item_chars
                continue
            if max_reasoning_chars > 0 and item_chars > max_reasoning_chars:
                changed = True
                stats["dropped_oversized_reasoning"] += 1
                stats["dropped_chars"] += item_chars
                continue
        new_items.append(item)

    if not changed:
        return payloads, stats
    new_payloads = dict(payloads)
    new_payloads["input"] = new_items
    return new_payloads, stats


def _has_callable_tools(tools: Any) -> bool:
    if tools is None:
        return False
    if isinstance(tools, (list, tuple, set)):
        return len(tools) > 0
    schema_fn = getattr(tools, "openai_schema", None)
    if callable(schema_fn):
        try:
            return bool(schema_fn())
        except Exception:
            return True
    return bool(tools)


def _log_xai_server_tool_usage(response: Any) -> None:
    usage = getattr(response, "usage", None)
    if usage is None:
        return
    details = getattr(usage, "server_side_tool_usage_details", None)
    if not isinstance(details, dict):
        return
    web_calls = int(details.get("web_search_calls") or 0)
    x_calls = int(details.get("x_search_calls") or 0)
    if web_calls > 0 or x_calls > 0:
        _LOGGER.info(
            "ResilienceGuard xAI native search executed: web_search=%d x_search=%d",
            web_calls,
            x_calls,
        )


def _ensure_responses_create_wrapped(responses_resource: Any) -> None:
    if responses_resource is None or getattr(responses_resource, "_rg_create_wrapped", False):
        return
    orig_create = responses_resource.create

    async def _wrapped_create(*args: Any, **kwargs: Any) -> Any:
        flags = _INJECT_XAI_SEARCH_VAR.get()
        injected = False
        if flags is not None:
            enable_web, enable_x, allow_when_no_tools = flags
            req_tools = kwargs.get("tools")
            should_modify = (isinstance(req_tools, list) and bool(req_tools)) or (
                allow_when_no_tools and (req_tools is None or isinstance(req_tools, list))
            )
            if should_modify:
                base_tools = req_tools if isinstance(req_tools, list) else []
                new_tools = inject_xai_search_tools(
                    base_tools,
                    enable_web_search=enable_web,
                    enable_x_search=enable_x,
                )
                if new_tools:
                    kwargs = dict(kwargs)
                    kwargs["tools"] = new_tools
                    injected = True
        response = await orig_create(*args, **kwargs)
        if injected:
            _log_xai_server_tool_usage(response)
        return response

    responses_resource._rg_orig_create = orig_create
    responses_resource._rg_create_wrapped = True
    responses_resource.create = _wrapped_create


def install_xai_web_search_guard(responses_cls: Any, cfg: GuardConfig) -> None:
    """Idempotently wrap ProviderOpenAIResponses._query and _query_stream to add xAI native search."""
    if getattr(responses_cls, "_rg_xai_installed", False):
        responses_cls._rg_xai_cfg = cfg
        return

    orig_query = responses_cls._query
    orig_query_stream = getattr(responses_cls, "_query_stream", None)

    responses_cls._rg_orig_query = orig_query
    responses_cls._rg_orig_query_stream = orig_query_stream
    responses_cls._rg_xai_cfg = cfg
    responses_cls._rg_xai_installed = True

    def _resolve_flags(provider: Any, tools: Any) -> tuple[bool, bool, bool] | None:
        active_cfg: GuardConfig = getattr(responses_cls, "_rg_xai_cfg", cfg)
        if not active_cfg.enabled:
            return None
        enable_web = bool(active_cfg.xai_native_web_search)
        enable_x = bool(active_cfg.xai_native_x_search)
        if not (enable_web or enable_x):
            return None
        if not is_xai_responses_provider(provider):
            return None
        in_agent = _IN_AGENT_TURN_VAR.get() and bool(active_cfg.xai_search_in_agent_turns)
        has_tools = _has_callable_tools(tools)
        if not (in_agent or has_tools):
            return None
        return (enable_web, enable_x, in_agent)

    def _maybe_sanitize_xai_payloads(
        provider: Any, payloads: dict[str, Any]
    ) -> dict[str, Any]:
        active_cfg: GuardConfig = getattr(responses_cls, "_rg_xai_cfg", cfg)
        if not active_cfg.enabled or not is_xai_responses_provider(provider):
            return payloads
        sanitized, stats = sanitize_xai_responses_input(
            payloads,
            strip_history_reasoning=active_cfg.xai_strip_history_reasoning,
            max_reasoning_chars=active_cfg.xai_max_reasoning_chars,
        )
        if stats["dropped_history_reasoning"] or stats["dropped_oversized_reasoning"]:
            _LOGGER.info(
                "ResilienceGuard sanitized xAI input reasoning: history=%d oversized=%d chars=%d",
                stats["dropped_history_reasoning"],
                stats["dropped_oversized_reasoning"],
                stats["dropped_chars"],
            )
        return sanitized

    async def _wrapped_query(
        self: Any, payloads: dict[str, Any], tools: Any, *args: Any, **kwargs: Any
    ) -> Any:
        payloads = _maybe_sanitize_xai_payloads(self, payloads)
        flags = _resolve_flags(self, tools)
        if flags is not None:
            client = getattr(self, "client", None)
            responses_res = getattr(client, "responses", None)
            _ensure_responses_create_wrapped(responses_res)
            token = _INJECT_XAI_SEARCH_VAR.set(flags)
            try:
                return await orig_query(self, payloads, tools, *args, **kwargs)
            finally:
                _INJECT_XAI_SEARCH_VAR.reset(token)
        return await orig_query(self, payloads, tools, *args, **kwargs)

    responses_cls._query = _wrapped_query

    if orig_query_stream is not None:

        async def _wrapped_query_stream(
            self: Any, payloads: dict[str, Any], tools: Any, *args: Any, **kwargs: Any
        ) -> Any:
            payloads = _maybe_sanitize_xai_payloads(self, payloads)
            flags = _resolve_flags(self, tools)
            if flags is not None:
                client = getattr(self, "client", None)
                responses_res = getattr(client, "responses", None)
                _ensure_responses_create_wrapped(responses_res)
                token = _INJECT_XAI_SEARCH_VAR.set(flags)
                try:
                    async for item in orig_query_stream(
                        self, payloads, tools, *args, **kwargs
                    ):
                        yield item
                    return
                finally:
                    _INJECT_XAI_SEARCH_VAR.reset(token)
            async for item in orig_query_stream(self, payloads, tools, *args, **kwargs):
                yield item

        responses_cls._query_stream = _wrapped_query_stream


def uninstall_xai_web_search_guard(responses_cls: Any) -> None:
    if not getattr(responses_cls, "_rg_xai_installed", False):
        return
    responses_cls._query = responses_cls._rg_orig_query
    if getattr(responses_cls, "_rg_orig_query_stream", None) is not None:
        responses_cls._query_stream = responses_cls._rg_orig_query_stream
    for attr in (
        "_rg_orig_query",
        "_rg_orig_query_stream",
        "_rg_xai_cfg",
        "_rg_xai_installed",
    ):
        if hasattr(responses_cls, attr):
            delattr(responses_cls, attr)


def _message_role(msg: Any) -> str:
    if isinstance(msg, dict):
        return str(msg.get("role") or "")
    return str(getattr(msg, "role", "") or "")


def _message_encrypted_chars(msg: Any) -> int:
    content = msg.get("content") if isinstance(msg, dict) else getattr(msg, "content", None)
    if not isinstance(content, list):
        return 0
    total = 0
    for part in content:
        enc = part.get("encrypted") if isinstance(part, dict) else getattr(part, "encrypted", None)
        if isinstance(enc, str):
            total += len(enc)
    return total


def _fallback_split_rounds(messages: list[Any]) -> list[list[Any]]:
    rounds: list[list[Any]] = []
    current: list[Any] = []
    for msg in messages:
        if _message_role(msg) == "user" and current:
            rounds.append(current)
            current = [msg]
        else:
            current.append(msg)
    if current:
        rounds.append(current)
    return rounds


def truncate_rounds_for_failed_compression(
    messages: list[Any],
    *,
    prev_tokens: int,
    max_context_tokens: int,
    split_rounds_fn: Any = None,
    token_counter: Any = None,
    target_ratio: float = 0.72,
) -> tuple[list[Any], int]:
    """Drop oldest non-system round(s) when LLM compression failed and built-in counter underestimated.

    Always preserves leading system messages and the latest active round.
    """
    if not messages or prev_tokens <= 0 or max_context_tokens <= 0:
        return messages, 0

    first_non_system = next(
        (i for i, msg in enumerate(messages) if _message_role(msg) != "system"),
        len(messages),
    )
    system_messages = list(messages[:first_non_system])
    non_system = list(messages[first_non_system:])
    if not non_system:
        return messages, 0

    splitter = split_rounds_fn or _fallback_split_rounds
    raw_rounds = splitter(non_system)
    rounds: list[list[Any]] = []
    for rnd in raw_rounds:
        segs = [seg for seg in rnd if _message_role(seg)]
        if segs:
            rounds.append(segs)

    if len(rounds) <= 1:
        return messages, 0

    weights: list[int] = []
    for rnd in rounds:
        base_est = 0
        if token_counter is not None:
            try:
                base_est = int(token_counter.count_tokens(rnd))
            except Exception:
                base_est = 0
        enc_est = sum(_message_encrypted_chars(m) for m in rnd) // 4
        weights.append(max(1, base_est + enc_est))

    total_weight = sum(weights)
    if total_weight <= 0:
        return messages, 0

    target_tokens = max(1, int(max_context_tokens * target_ratio))
    remaining_weight = total_weight
    dropped = 0
    while len(rounds) - dropped > 1:
        projected = int(prev_tokens * (remaining_weight / total_weight))
        if dropped > 0 and projected <= target_tokens:
            break
        remaining_weight -= weights[dropped]
        dropped += 1

    if dropped <= 0:
        return messages, 0

    kept = system_messages + [msg for rnd in rounds[dropped:] for msg in rnd]
    return kept, dropped


def install_context_compression_guard(context_manager_cls: Any, cfg: GuardConfig) -> None:
    """Idempotently wrap ContextManager._run_compression to prevent silent no-op compression loops."""
    if getattr(context_manager_cls, "_rg_ctx_comp_installed", False):
        context_manager_cls._rg_ctx_comp_cfg = cfg
        return

    orig_run = context_manager_cls._run_compression
    context_manager_cls._rg_orig_run_compression = orig_run
    context_manager_cls._rg_ctx_comp_cfg = cfg
    context_manager_cls._rg_ctx_comp_installed = True

    async def _wrapped_run_compression(
        self: Any, messages: list[Any], prev_tokens: int
    ) -> list[Any]:
        before_ids = [id(m) for m in messages]
        result = await orig_run(self, messages, prev_tokens)
        active_cfg: GuardConfig = getattr(context_manager_cls, "_rg_ctx_comp_cfg", cfg)
        if not (active_cfg.enabled and active_cfg.context_compression_fallback_truncate):
            return result
        if not isinstance(result, list) or [id(m) for m in result] != before_ids:
            return result

        max_tokens = int(getattr(getattr(self, "config", None), "max_context_tokens", 0) or 0)
        compressor = getattr(self, "compressor", None)
        should_fn = getattr(compressor, "should_compress", None)
        if prev_tokens <= 0 or max_tokens <= 0:
            return result
        if callable(should_fn) and not should_fn(result, prev_tokens, max_tokens):
            return result

        split_fn = None
        try:
            from astrbot.core.agent.context.round_utils import split_into_rounds

            split_fn = split_into_rounds
        except Exception:
            split_fn = None

        truncated, dropped = truncate_rounds_for_failed_compression(
            result,
            prev_tokens=prev_tokens,
            max_context_tokens=max_tokens,
            split_rounds_fn=split_fn,
            token_counter=getattr(self, "token_counter", None),
        )
        if dropped > 0:
            _LOGGER.warning(
                "ResilienceGuard forced fallback round truncation after unchanged compression: "
                "prev_tokens=%d max_tokens=%d dropped_rounds=%d msgs=%d->%d",
                prev_tokens,
                max_tokens,
                dropped,
                len(result),
                len(truncated),
            )
            return truncated
        return result

    context_manager_cls._run_compression = _wrapped_run_compression


def uninstall_context_compression_guard(context_manager_cls: Any) -> None:
    if not getattr(context_manager_cls, "_rg_ctx_comp_installed", False):
        return
    context_manager_cls._run_compression = context_manager_cls._rg_orig_run_compression
    for attr in (
        "_rg_orig_run_compression",
        "_rg_ctx_comp_cfg",
        "_rg_ctx_comp_installed",
    ):
        if hasattr(context_manager_cls, attr):
            delattr(context_manager_cls, attr)
