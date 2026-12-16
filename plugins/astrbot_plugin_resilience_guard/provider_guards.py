from __future__ import annotations

import base64
import contextvars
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
_INJECT_XAI_WEB_SEARCH_VAR: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "rg_inject_xai_web_search",
    default=False,
)

_SERVER_PART_CALL_KEYS = ("tool_call", "executable_code", "function_call")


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


def install_gemini_guards(gemini_cls: Any, cfg: GuardConfig) -> None:
    """Idempotently wrap ProviderGoogleGenAI._prepare_conversation, _query, and _query_stream."""
    if getattr(gemini_cls, "_rg_gemini_installed", False):
        gemini_cls._rg_gemini_cfg = cfg
        return

    orig_prepare = gemini_cls._prepare_conversation
    orig_query = gemini_cls._query
    orig_query_stream = getattr(gemini_cls, "_query_stream", None)

    gemini_cls._rg_orig_prepare_conversation = orig_prepare
    gemini_cls._rg_orig_query = orig_query
    gemini_cls._rg_orig_query_stream = orig_query_stream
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
    for attr in (
        "_rg_orig_prepare_conversation",
        "_rg_orig_query",
        "_rg_orig_query_stream",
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


def inject_web_search_tool(tools_list: list[Any]) -> list[Any]:
    """Return a new tools list containing native `{\"type\": \"web_search\"}` once."""
    for item in tools_list:
        if isinstance(item, dict) and item.get("type") in ("web_search", "web_search_preview"):
            return list(tools_list)
    return [*tools_list, {"type": "web_search"}]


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


def _ensure_responses_create_wrapped(responses_resource: Any) -> None:
    if responses_resource is None or getattr(responses_resource, "_rg_create_wrapped", False):
        return
    orig_create = responses_resource.create

    async def _wrapped_create(*args: Any, **kwargs: Any) -> Any:
        if _INJECT_XAI_WEB_SEARCH_VAR.get():
            req_tools = kwargs.get("tools")
            if isinstance(req_tools, list) and req_tools:
                kwargs = dict(kwargs)
                kwargs["tools"] = inject_web_search_tool(req_tools)
        return await orig_create(*args, **kwargs)

    responses_resource._rg_orig_create = orig_create
    responses_resource._rg_create_wrapped = True
    responses_resource.create = _wrapped_create


def install_xai_web_search_guard(responses_cls: Any, cfg: GuardConfig) -> None:
    """Idempotently wrap ProviderOpenAIResponses._query and _query_stream to add xAI web_search."""
    if getattr(responses_cls, "_rg_xai_installed", False):
        responses_cls._rg_xai_cfg = cfg
        return

    orig_query = responses_cls._query
    orig_query_stream = getattr(responses_cls, "_query_stream", None)

    responses_cls._rg_orig_query = orig_query
    responses_cls._rg_orig_query_stream = orig_query_stream
    responses_cls._rg_xai_cfg = cfg
    responses_cls._rg_xai_installed = True

    def _should_inject(provider: Any, tools: Any) -> bool:
        active_cfg: GuardConfig = getattr(responses_cls, "_rg_xai_cfg", cfg)
        return (
            active_cfg.enabled
            and active_cfg.xai_native_web_search
            and _has_callable_tools(tools)
            and is_xai_responses_provider(provider)
        )

    async def _wrapped_query(
        self: Any, payloads: dict[str, Any], tools: Any, *args: Any, **kwargs: Any
    ) -> Any:
        if _should_inject(self, tools):
            client = getattr(self, "client", None)
            responses_res = getattr(client, "responses", None)
            _ensure_responses_create_wrapped(responses_res)
            token = _INJECT_XAI_WEB_SEARCH_VAR.set(True)
            try:
                return await orig_query(self, payloads, tools, *args, **kwargs)
            finally:
                _INJECT_XAI_WEB_SEARCH_VAR.reset(token)
        return await orig_query(self, payloads, tools, *args, **kwargs)

    responses_cls._query = _wrapped_query

    if orig_query_stream is not None:

        async def _wrapped_query_stream(
            self: Any, payloads: dict[str, Any], tools: Any, *args: Any, **kwargs: Any
        ) -> Any:
            if _should_inject(self, tools):
                client = getattr(self, "client", None)
                responses_res = getattr(client, "responses", None)
                _ensure_responses_create_wrapped(responses_res)
                token = _INJECT_XAI_WEB_SEARCH_VAR.set(True)
                try:
                    async for item in orig_query_stream(
                        self, payloads, tools, *args, **kwargs
                    ):
                        yield item
                    return
                finally:
                    _INJECT_XAI_WEB_SEARCH_VAR.reset(token)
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
