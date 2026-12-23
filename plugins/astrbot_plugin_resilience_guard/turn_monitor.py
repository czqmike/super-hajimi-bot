from __future__ import annotations

import asyncio
import dataclasses
import logging
import time
from typing import Any, Awaitable, Callable

try:
    from .config import GuardConfig
    from .provider_guards import reset_agent_turn_context, set_agent_turn_context
except ImportError:
    from config import GuardConfig
    from provider_guards import reset_agent_turn_context, set_agent_turn_context

_LOGGER = logging.getLogger("astrbot_plugin_resilience_guard")

TURN_STATE_EXTRA_KEY = "_rg_turn_state"


@dataclasses.dataclass
class TurnState:
    started_at: float
    switched_to_provider_id: str | None = None
    slow_notice_sent: bool = False
    sending_notice: bool = False
    has_output_emitted: bool = False
    done: bool = False
    watchdog_task: asyncio.Task[Any] | None = None


def _get_event_extra(event: Any, key: str, default: Any = None) -> Any:
    if event is None or not hasattr(event, "get_extra"):
        return default
    try:
        val = event.get_extra(key)
        return default if val is None else val
    except Exception:
        return default


def _set_event_extra(event: Any, key: str, value: Any) -> None:
    if event is None or not hasattr(event, "set_extra"):
        return
    try:
        event.set_extra(key, value)
    except Exception:
        pass


def response_has_content(response: Any) -> bool:
    """Return True when an LLMResponse has non-empty text or media chain components."""
    if response is None:
        return False
    text = getattr(response, "completion_text", None)
    if isinstance(text, str) and text.strip():
        return True
    result_chain = getattr(response, "result_chain", None)
    chain = getattr(result_chain, "chain", None) if result_chain is not None else None
    if isinstance(chain, list) and chain:
        for comp in chain:
            comp_text = getattr(comp, "text", None)
            if isinstance(comp_text, str):
                if comp_text.strip():
                    return True
            else:
                # Non-text component (Image, Record, Video, File, Forward, etc.)
                return True
    return False


class TurnMonitor:
    """Tracks active agent turns for single-shot slow/fallback notices and terminal backups."""

    def __init__(
        self,
        config: GuardConfig,
        *,
        sleep_fn: Callable[[float], Awaitable[Any]] = asyncio.sleep,
        mono_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self._sleep = sleep_fn
        self._mono = mono_fn
        self._active_tasks: set[asyncio.Task[Any]] = set()

    def is_eligible_event(self, event: Any) -> bool:
        if not self.config.enabled or event is None:
            return False
        platform_name = ""
        if hasattr(event, "get_platform_name"):
            try:
                platform_name = str(event.get_platform_name() or "").strip().lower()
            except Exception:
                platform_name = ""
        if platform_name == "webchat":
            return False
        if _get_event_extra(event, "action_type") == "live":
            return False
        if _get_event_extra(event, "is_wakeup"):
            return False
        return True

    def get_state(self, event: Any) -> TurnState | None:
        state = _get_event_extra(event, TURN_STATE_EXTRA_KEY)
        return state if isinstance(state, TurnState) else None

    def begin_turn(
        self,
        event: Any,
        *,
        send_fn: Callable[[Any, str], Awaitable[Any]],
        set_custom_error_fn: Callable[[Any, str], Any] | None = None,
        has_existing_custom_error: bool = False,
    ) -> TurnState | None:
        if not self.is_eligible_event(event):
            return None

        # Ensure an uncaught agent error also uses a friendly backup message.
        if set_custom_error_fn is not None and not has_existing_custom_error:
            set_custom_error_fn(event, self.config.error_backup_text)

        prev = self.get_state(event)
        if prev is not None and prev.watchdog_task is not None and not prev.watchdog_task.done():
            prev.watchdog_task.cancel()

        state = TurnState(started_at=self._mono())
        _set_event_extra(event, TURN_STATE_EXTRA_KEY, state)

        if self.config.slow_notice_enabled and self.config.slow_notice_delay_sec > 0:
            task = asyncio.create_task(self._watchdog_loop(event, state, send_fn))
            state.watchdog_task = task
            self._active_tasks.add(task)
            task.add_done_callback(self._active_tasks.discard)

        return state

    async def _watchdog_loop(
        self,
        event: Any,
        state: TurnState,
        send_fn: Callable[[Any, str], Awaitable[Any]],
    ) -> None:
        try:
            await self._sleep(self.config.slow_notice_delay_sec)
        except asyncio.CancelledError:
            return
        if state.done or state.slow_notice_sent or state.has_output_emitted:
            return
        state.slow_notice_sent = True
        state.sending_notice = True
        text = (
            self.config.fallback_notice_text
            if state.switched_to_provider_id
            else self.config.slow_notice_text
        )
        try:
            await send_fn(event, text)
            _LOGGER.info(
                "ResilienceGuard sent slow/fallback notice (fallback=%s elapsed=%.1fs)",
                state.switched_to_provider_id or "-",
                max(0.0, self._mono() - state.started_at),
            )
        except Exception as exc:
            _LOGGER.warning("ResilienceGuard failed to send slow/fallback notice: %s", exc)
        finally:
            state.sending_notice = False

    def mark_fallback_switched(self, event: Any, provider_id: str) -> None:
        state = self.get_state(event)
        if state is None or state.done:
            return
        state.switched_to_provider_id = provider_id

    def mark_output_emitted(self, event: Any) -> None:
        state = self.get_state(event)
        if state is None or state.sending_notice:
            return
        state.has_output_emitted = True
        if state.watchdog_task is not None and not state.watchdog_task.done():
            state.watchdog_task.cancel()

    async def finish_turn(
        self,
        event: Any,
        *,
        end_reason: str | None,
        response: Any,
        has_existing_custom_error: bool,
        set_custom_error_fn: Callable[[Any, str], Any],
        send_fn: Callable[[Any, str], Awaitable[Any]],
    ) -> str:
        """Finalize turn, cancel watchdog, and guarantee a non-duplicate backup notice on failure/silence."""
        state = self.get_state(event)
        if state is not None:
            state.done = True
            if state.watchdog_task is not None and not state.watchdog_task.done():
                state.watchdog_task.cancel()

        if not self.is_eligible_event(event):
            return "skipped"

        resp_role = getattr(response, "role", None) if response is not None else None
        has_reply = response_has_content(response)
        already_emitted = bool(state and state.has_output_emitted)

        if end_reason == "cancelled":
            return "cancelled"

        is_failed = (end_reason == "error") or (end_reason is None and resp_role == "err")
        if is_failed:
            # present_turn will send persona_custom_error_message automatically;
            # only populate it when absent so we never send duplicate error replies.
            if not has_existing_custom_error:
                set_custom_error_fn(event, self.config.error_backup_text)
                return "set_error_backup"
            return "existing_error_backup"

        if end_reason == "max_steps":
            if resp_role == "err":
                set_custom_error_fn(event, self.config.max_steps_backup_text)
                return "set_max_steps_error_backup"
            if not has_reply and not already_emitted:
                await self._safe_send_backup(
                    event, state, send_fn, self.config.max_steps_backup_text
                )
                return "sent_max_steps_backup"
            return "ok"

        if not has_reply and not already_emitted:
            await self._safe_send_backup(
                event, state, send_fn, self.config.empty_reply_backup_text
            )
            return "sent_empty_backup"

        return "ok"

    async def _safe_send_backup(
        self,
        event: Any,
        state: TurnState | None,
        send_fn: Callable[[Any, str], Awaitable[Any]],
        text: str,
    ) -> None:
        if state is not None:
            state.sending_notice = True
        try:
            await send_fn(event, text)
            _LOGGER.info("ResilienceGuard sent terminal backup reply: %s", text[:60])
        except Exception as exc:
            _LOGGER.warning("ResilienceGuard failed to send terminal backup reply: %s", exc)
        finally:
            if state is not None:
                state.sending_notice = False

    def cancel_all(self) -> None:
        for task in list(self._active_tasks):
            if not task.done():
                task.cancel()
        self._active_tasks.clear()


def install_runner_fallback_hook(
    runner_cls: Any,
    monitor: TurnMonitor,
    *,
    safety_bypass_checker: Callable[[Any], bool] | None = None,
) -> None:
    """Idempotently wrap ToolLoopAgentRunner._iter_llm_responses for fallback notices and turn context."""
    if getattr(runner_cls, "_rg_fallback_hook_installed", False):
        runner_cls._rg_turn_monitor = monitor
        runner_cls._rg_safety_bypass_checker = safety_bypass_checker
        return

    orig_iter = runner_cls._iter_llm_responses
    runner_cls._rg_orig_iter_llm_responses = orig_iter
    runner_cls._rg_turn_monitor = monitor
    runner_cls._rg_safety_bypass_checker = safety_bypass_checker
    runner_cls._rg_fallback_hook_installed = True

    async def _wrapped_iter_llm_responses(self: Any, include_model: bool = True) -> Any:
        run_ctx = getattr(self, "run_context", None)
        inner_ctx = getattr(run_ctx, "context", None) if run_ctx is not None else None
        event = getattr(inner_ctx, "event", None) if inner_ctx is not None else None

        if not include_model:
            active_monitor: TurnMonitor | None = getattr(runner_cls, "_rg_turn_monitor", None)
            if active_monitor is not None:
                provider = getattr(self, "provider", None)
                prov_cfg = getattr(provider, "provider_config", None) or {}
                prov_id = str(prov_cfg.get("id") or "") if isinstance(prov_cfg, dict) else ""
                if event is not None and prov_id:
                    active_monitor.mark_fallback_switched(event, prov_id)

        bypass_gemini = False
        checker = getattr(runner_cls, "_rg_safety_bypass_checker", None)
        if callable(checker) and event is not None:
            try:
                bypass_gemini = bool(checker(event))
            except Exception:
                bypass_gemini = False

        tokens = set_agent_turn_context(
            in_agent_turn=True,
            gemini_safety_bypass=bypass_gemini,
        )
        try:
            async for item in orig_iter(self, include_model=include_model):
                yield item
        finally:
            reset_agent_turn_context(tokens)

    runner_cls._iter_llm_responses = _wrapped_iter_llm_responses


def uninstall_runner_fallback_hook(runner_cls: Any) -> None:
    if not getattr(runner_cls, "_rg_fallback_hook_installed", False):
        return
    runner_cls._iter_llm_responses = runner_cls._rg_orig_iter_llm_responses
    for attr in (
        "_rg_orig_iter_llm_responses",
        "_rg_turn_monitor",
        "_rg_safety_bypass_checker",
        "_rg_fallback_hook_installed",
    ):
        if hasattr(runner_cls, attr):
            delattr(runner_cls, attr)
